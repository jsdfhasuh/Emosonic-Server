"""Rank verified regional releases and queue manual previews for the daemon."""

from datetime import datetime
import logging

from .album_discovery_candidates import (
    AlbumDiscoveryCandidate, AlbumDiscoveryCandidates, AlbumDiscoveryEvidence, AlbumDiscoverySeed,
    _shanghai_now,
)
from .album_discovery_catalog import CatalogError
from .album_discovery_quota import SHANGHAI
from .album_discovery_settings import (
    AlbumAllocation, AlbumDiscoverySettingsError, album_discovery_library_key, album_discovery_target_user,
    load_album_discovery_settings,
)
from .album_discovery_storefront import validate_storefront
from .bilibili_discovery.history import HistoryError
from .db import User, connection_scope
from .openai_recommendations import (
    OpenAIRecommendationError, recommendation_lease, request_recommendation_json,
)
from .recommendation_agent_cache import (
    build_recommendation_agent_context_hash, get_cached_recommendation_agent_payload,
    save_recommendation_agent_cache_payload,
)
from .regional_catalog import collect_catalog, lookup_releases
from .regional_history import collect_bilibili
from .regional_listening import collect_listening
from .regional_preview import build_pool, checked_selection, ranking_inputs
from .style_search import style_queries

logger = logging.getLogger(__name__)
# Retain the message value so profile cache invalidation does not delete jobs.
_QUEUE_MESSAGE = "__regional_preview_tr_v1__"
_QUEUE_LEASE_SECONDS = 3600
_CLAIMABLE_STATUSES = ("pending", "busy", "running")
_MAX_RELEASE_LOOKUPS = 32


def _bucket(row):
    if row["reason"].startswith("bilibili_"):
        return "bilibili"
    if row["reason"] == "style":
        return "exploration"
    seed = row["sources"][0]
    if seed.get("interest_day"):
        return "today"
    if seed.get("days7", 0) >= 2:
        return "last7Days"
    if "days7" in seed and seed.get("days90", 0) < 2 and not seed.get("starred"):
        return "fallback"
    return "longTerm"


def _enabled(row, allocation):
    bucket = _bucket(row)
    if bucket == "fallback":
        # Weak one-day listening can only backfill an enabled listening source.
        seed = row["sources"][0]
        if seed.get("plays_today"):
            return bool(allocation.today)
        return bool(allocation.last7Days if seed.get("days7") else allocation.longTerm)
    return bool(getattr(allocation, bucket))


def _mix(ranked, allocation=AlbumAllocation()):
    # Smooth weighted round robin: every prefix follows the configured ratio,
    # even when manual orders reduce the available slots. Never loop up to the cap.
    weights = allocation._asdict()
    groups = {key: [] for key, weight in weights.items() if weight}
    fallback = []
    for row in ranked:
        bucket = _bucket(row)
        if bucket in groups:
            groups[bucket].append(row)
        elif bucket == "fallback" and _enabled(row, allocation):
            fallback.append(row)
    if "today" in groups:
        groups["today"].sort(key=lambda row: -row["sources"][0]["interest"])
    credit = dict.fromkeys(groups, 0)
    result = []
    used = set()
    while any(groups.values()):
        active = [key for key, rows in groups.items() if rows]
        for key in active:
            credit[key] += weights[key]
        bucket = max(active, key=credit.get)
        credit[bucket] -= sum(weights[key] for key in active)
        choices = groups[bucket]
        index = next((i for i, row in enumerate(choices) if row["artist"].casefold() not in used), 0)
        pick = choices.pop(index)
        used.add(pick["artist"].casefold())
        result.append(pick)
    return result + fallback


def _evidence(row: dict, song_title: str) -> AlbumDiscoveryEvidence:
    relation = row["reason"]
    source = row["sources"][0]
    fields = {}
    if relation == "listening" and source.get("interest_day"):
        fields["listening"] = {k: source[k] for k in (
            "interest_day", "plays_today", "artist_tracks_today", "returns_today", "starred_today", "interest",
        )}
    if relation.startswith("bilibili_"):
        fields.update(source_song_title=source.get("title", ""), source_url=source.get("source_url", ""))
        relation = "bilibili"
    if relation == "style":
        supporter = row["sources"][1]
        fields.update(style=row.get("fine_style") or row["genre"], supporting_seed_track_id=supporter["track_id"],
                      supporting_seed_title=supporter["title"], supporting_seed_artist=supporter["artist"])
    from_listening = relation in ("listening", "style")
    return AlbumDiscoveryEvidence(
        seed_track_id=source["track_id"] if from_listening else "",
        seed_title=source["title"] if from_listening else "",
        seed_artist=source["artist"] if from_listening else "",
        seed_catalog_artist_id=None,
        related_artist_id=row.get("artist_id", ""), related_artist=row["artist"],
        song_id=row["track_id"], song_title=song_title,
        selected=True, relation=relation, **fields,
    )


def discover_regional_candidates(
    config: object, user: User, storefront: str, *, now: datetime,
) -> AlbumDiscoveryCandidates:
    storefront = validate_storefront(storefront)
    current = _shanghai_now(now)
    settings = load_album_discovery_settings(config)
    allocation = settings.album_allocation
    listens = collect_listening(user, current, library_key=album_discovery_library_key(config),
                               storefront=storefront, settings=settings)
    seeds = tuple(AlbumDiscoverySeed(
        row["track_id"], row["title"], row["artist"], row["album"],
        row["play_dates"], row["starred"], row["genre"],
    ) for row in listens["seeds"])
    try:
        bili = collect_bilibili(config, current, user=user)
    except (HistoryError, OpenAIRecommendationError) as exc:
        logger.warning("Regional Bilibili evidence unavailable: %s", type(exc).__name__)
        bili = {"songs": [], "artists": [], "stats": {"unavailable": True}}
    if allocation.exploration:
        listens["style_queries"] = style_queries(config, listens)
    try:
        catalog = collect_catalog(listens, bili, storefront)
    except CatalogError:
        return AlbumDiscoveryCandidates(seeds, reason="catalog_unavailable", diagnostics={
            "listening": listens["stats"], "bilibili": bili["stats"],
        })
    pool, counts = build_pool(listens, bili, catalog, storefront=storefront)
    pool = [row for row in pool if _enabled(row, allocation)]
    diagnostics = {
        "listening": listens["stats"], "bilibili": bili["stats"], "catalog": catalog["stats"],
        "pool_size": len(pool), **counts,
    }
    if not pool:
        reason = "catalog_unavailable" if catalog["stats"].get(storefront + "_errors") else "no_candidates"
        return AlbumDiscoveryCandidates(seeds, reason=reason, diagnostics=diagnostics)
    messages, schema = ranking_inputs(listens["seeds"], pool, storefront, settings)
    try:
        result = request_recommendation_json(
            config, messages, schema, workload="album_discovery",
            reasoning_effort="medium", max_output_tokens=4608,
        )
        ranked = checked_selection(pool, result["ranking"])
    except (OpenAIRecommendationError, KeyError, TypeError, ValueError):
        return AlbumDiscoveryCandidates(seeds, reason="ranking_unavailable", diagnostics=diagnostics)
    if not ranked:
        return AlbumDiscoveryCandidates(seeds, reason="no_selection", diagnostics=diagnostics)
    attempted = _mix(ranked, allocation)[:_MAX_RELEASE_LOOKUPS]
    try:
        releases = lookup_releases((row["album_id"] for row in attempted), storefront)
    except CatalogError:
        return AlbumDiscoveryCandidates(seeds, reason="catalog_unavailable", diagnostics=diagnostics)
    verified = {}
    for row in attempted:
        release = releases.get(row["album_id"])
        if release is None or release.storefront != storefront:
            continue
        representative = next((track for track in release.tracks if track.song_id == row["track_id"]), None)
        if representative is None:
            continue
        verified[row["album_id"]] = AlbumDiscoveryCandidate(
            release, representative.song_id, (_evidence(row, representative.title),),
            (row["genre"],) if row.get("genre") else (),
        )
    valid = [row for row in ranked if row["album_id"] in verified]
    candidates = [verified[row["album_id"]] for row in _mix(valid, allocation)]
    diagnostics.update(ranked=len(ranked), verified=len(candidates), lookup_attempted=len(attempted))
    return AlbumDiscoveryCandidates(tuple(seeds), tuple(candidates),
                                    None if candidates else "catalog_unavailable", diagnostics)


def _cache_key(config: object, storefront: str, current: datetime) -> str:
    return build_recommendation_agent_context_hash({
        "type": "regional-preview-queue-v2", "library": album_discovery_library_key(config),
        "storefront": storefront, "day": current.date().isoformat(),
    })


def _save(user: User, key: str, result: dict) -> None:
    # Queue records are not model responses. Keep them readable after a lease expires.
    save_recommendation_agent_cache_payload(user, key, _QUEUE_MESSAGE, "zh", "", result, ttl_seconds=86400)


def preview_status(
    config: object, user: User, *, request_preview: bool = False, storefront: str,
) -> dict:
    storefront = validate_storefront(storefront)
    if (user.name != album_discovery_target_user(config) or storefront == "cn"
            or storefront != load_album_discovery_settings(config).storefront):
        raise ValueError("Invalid regional preview scope")
    current = datetime.now(SHANGHAI)
    key = _cache_key(config, storefront, current)
    with connection_scope():
        if not request_preview:
            return get_cached_recommendation_agent_payload(user, key) or {}
        with recommendation_lease(f"regional-preview-queue/{user.id}/{key}") as acquired:
            previous = get_cached_recommendation_agent_payload(user, key) or {}
            if not acquired:
                return previous or {"status": "busy"}
            if previous.get("status") in ("pending", "running", "busy", "ready"):
                return previous
            pending = {"status": "pending"}
            _save(user, key, pending)
            return pending


def run_requested_preview(config: object) -> dict:
    from .album_discovery_service import AlbumDiscoveryError, AlbumDiscoveryService

    storefront = load_album_discovery_settings(config).storefront
    if storefront == "cn":
        return {"status": "paused"}
    current = datetime.now(SHANGHAI)
    key = _cache_key(config, storefront, current)
    with connection_scope():
        target = album_discovery_target_user(config)
        user = User.get_or_none(User.name == target) if target else None
        if user is None:
            return {"status": "paused"}
        if (get_cached_recommendation_agent_payload(user, key) or {}).get("status") not in _CLAIMABLE_STATUSES:
            return {"status": "paused"}
        # A running record is reclaimable only when its worker's lease is gone.
        with recommendation_lease(
            f"regional-preview-queue/{user.id}/{key}", ttl_seconds=_QUEUE_LEASE_SECONDS,
        ) as acquired:
            if not acquired:
                return {"status": "busy"}
            if (get_cached_recommendation_agent_payload(user, key) or {}).get("status") not in _CLAIMABLE_STATUSES:
                return {"status": "paused"}
            _save(user, key, {"status": "running"})
            try:
                row, discovery = AlbumDiscoveryService.from_config(config, with_catalog=False)._load_preview(
                    user, current, generate=True, storefront=storefront,
                )
                if row is not None and discovery is not None:
                    result = {"status": "ready", "albums": len(discovery.candidates)}
                elif discovery is not None and discovery.reason in ("busy", "generation_busy", "preview_busy"):
                    result = {"status": "busy"}
                else:
                    result = {"status": "unavailable"}
            except (AlbumDiscoveryError, AlbumDiscoverySettingsError, CatalogError, OpenAIRecommendationError) as exc:
                logger.warning("Regional preview failed: %s", type(exc).__name__)
                result = {"status": "busy" if getattr(exc, "reason", "") == "busy" else "unavailable"}
            _save(user, key, result)
            return result
