"""Manual, metadata-only previews. The web request queues work for the existing daemon."""
from datetime import datetime
import json
import logging

from .album_discovery_quota import SHANGHAI
from .album_discovery_settings import (
    album_discovery_library_key, album_discovery_target_user, load_album_discovery_settings,
)
from .bilibili_discovery.history import HistoryError
from .db import User, connection_scope
from .openai_recommendations import (
    OpenAIRecommendationError, discovery_request_model, recommendation_lease,
    recommendation_settings, request_recommendation_json,
)
from .recommendation_agent_cache import (
    build_recommendation_agent_context_hash, get_cached_recommendation_agent_payload,
    save_recommendation_agent_cache_payload,
)
from .regional_catalog import collect_catalog, verify_releases
from .regional_history import collect_bilibili
from .regional_listening import collect_listening
from .regional_preview import build_pool, checked_selection, ranking_inputs
from .style_search import style_queries

logger = logging.getLogger(__name__)
_KIND = "__regional_preview_tr_v1__"


def _cache_key(config: object) -> str:
    return build_recommendation_agent_context_hash({
        "type": _KIND, "library": album_discovery_library_key(config),
    })


def _save(config: object, user: User, result: dict) -> None:
    model = discovery_request_model(recommendation_settings(config))
    if result.get("albums"):
        fields = ("album", "album_artist", "artist", "album_id", "track_count", "title",
                  "reason", "evidence", "status", "video_count")
        rows = [{key: row[key] for key in fields if key in row} for row in result["albums"]]
        result = {**result, "albums": rows}
        # The shared cache is a MySQL TEXT field. Keep the ranked prefix when full.
        if len(json.dumps(result, ensure_ascii=False).encode()) > 65000:
            result["total_ranked"] = len(rows)
            size = len(json.dumps({**result, "albums": []}, ensure_ascii=False).encode())
            for i, row in enumerate(rows):
                size += len(json.dumps(row, ensure_ascii=False).encode()) + 2
                if size > 65000:
                    del rows[i:]
                    break
    save_recommendation_agent_cache_payload(
        user, _cache_key(config), _KIND, "zh", model, result,
        ttl_seconds=30 * 86400 if result["status"] == "ready" else 3600,
    )


def preview_status(config: object, user: User, *, request_preview: bool = False) -> dict:
    if user.name != album_discovery_target_user(config) or load_album_discovery_settings(config).storefront != "tr":
        raise ValueError("Invalid regional preview scope")
    key = _cache_key(config)
    with connection_scope():
        if not request_preview:
            return get_cached_recommendation_agent_payload(user, key) or {}
        with recommendation_lease(f"tr-preview/{user.id}/{key}", ttl_seconds=3600) as acquired:
            current = get_cached_recommendation_agent_payload(user, key) or {}
            if not acquired or current.get("status") in ("pending", "running"):
                return current
            queued = {"status": "pending"}
            _save(config, user, queued)
            return queued


def generate_preview(config: object, user: User, reference: datetime) -> dict:
    listens = collect_listening(user, reference, library_key=album_discovery_library_key(config))
    bili = collect_bilibili(config, reference)
    listens["style_queries"] = style_queries(config, listens)
    catalog = collect_catalog(listens, bili)
    if not catalog["tr"] and catalog["stats"].get("tr_errors"):
        raise ValueError("Catalog unavailable")
    pool, counts = build_pool(listens, bili, catalog)
    selected = []
    if pool:
        messages, schema = ranking_inputs(listens["seeds"], pool, "tr")
        result = request_recommendation_json(
            config, messages, schema, workload="album_discovery",
            reasoning_effort="medium", max_output_tokens=4608,
        )
        selected = checked_selection(pool, result["ranking"])
        verify_releases(selected, catalog["tr"])
    return {
        "status": "ready", "as_of": reference.isoformat(timespec="seconds"),
        "plays": listens["stats"]["plays"], "events": bili["stats"]["events"],
        "seed_count": len(listens["seeds"]), "pool_size": len(pool),
        "style_count": len(counts["eligible_styles"]), "partial": bool(catalog["stats"].get("tr_errors")),
        "albums": selected,
    }


def run_requested_preview(config: object) -> dict:
    if load_album_discovery_settings(config).storefront != "tr":
        return {"status": "paused"}
    with connection_scope():
        target = album_discovery_target_user(config)
        user = User.get_or_none(User.name == target) if target else None
        if not user or preview_status(config, user).get("status") != "pending":
            return {"status": "paused"}
        key = _cache_key(config)
        with recommendation_lease(f"tr-preview/{user.id}/{key}", ttl_seconds=3600) as acquired:
            if not acquired or preview_status(config, user).get("status") != "pending":
                return {"status": "busy"}
            _save(config, user, {"status": "running"})
            try:
                result = generate_preview(config, user, datetime.now(SHANGHAI))
            except (HistoryError, OpenAIRecommendationError, ValueError) as exc:
                logger.warning("Regional preview failed: %s", type(exc).__name__)
                result = {"status": "unavailable"}
            _save(config, user, result)
            return {"status": result["status"], "albums": len(result.get("albums", []))}
