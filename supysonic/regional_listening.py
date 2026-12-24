"""Collect read-only, account-scoped inputs for regional album recommendations."""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from typing import Dict, List, Tuple
from uuid import UUID

from peewee import JOIN, fn

from .album_discovery_catalog import normalize_discovery_style, normalize_music_name
from .album_discovery_candidates import _DiscoveryPreferences, _select_seeds, _shanghai_now
from .album_discovery_context import _indexed_tracks, _local_naive
from .album_discovery_quota import ASSOCIATED, RESERVED, SHANGHAI, SUBMITTED
from .album_discovery_storefront import album_url_identity, validate_storefront
from .album_discovery_settings import AlbumDiscoverySettings
from .regional_preview import SEEDS
from .db import (
    Album, AlbumDiscoveryOrder, AlbumDiscoveryRelease, Artist, Track, User,
    User_Play_Activity, connection_scope,
)


_UNKNOWN_ARTISTS = {"", "unknown", "unknown artist", "various artists", "群星", "未知艺术家"}


def _library_index() -> List[dict]:
    canonical = Artist.alias()
    rows = (
        Track.select(Track.title, fn.COALESCE(canonical.name, Artist.name).alias("artist"),
                     Album.name.alias("album"), Track.duration)
        .join(Artist)
        .join(canonical, JOIN.LEFT_OUTER, on=(Artist.real_artist == canonical.id))
        .switch(Track).join(Album)
    )
    return list(rows.dicts().iterator())


def _prior_releases(library_key: str, storefront: str) -> List[dict]:
    # Only confirmed work or a ready release excludes a future candidate.
    # A release skipped in an earlier preview can compete for today's quota.
    albums = {}
    releases = AlbumDiscoveryRelease.select().where(
        (AlbumDiscoveryRelease.library_key == library_key)
        & (AlbumDiscoveryRelease.storefront == storefront)
        & AlbumDiscoveryRelease.ready_at.is_null(False)
    )
    for release in releases.iterator():
        if album_url_identity(release.album_url) == (storefront, release.album_id):
            albums[release.album_id] = {
                "album_id": release.album_id, "title": release.title,
                "artist": release.artist, "storefront": storefront,
            }
    orders = AlbumDiscoveryOrder.select(AlbumDiscoveryOrder.album_id).where(
        (AlbumDiscoveryOrder.library_key == library_key)
        & (AlbumDiscoveryOrder.storefront == storefront)
        & AlbumDiscoveryOrder.status.in_((RESERVED, SUBMITTED, ASSOCIATED))
    )
    for order in orders.iterator():
        albums.setdefault(order.album_id, {"album_id": order.album_id, "storefront": storefront,
                                          "title": "", "artist": ""})
    return list(albums.values())


def _score_interest(tracks, today, settings=AlbumDiscoverySettings()):
    weights = settings.interest_weights
    behavior = settings.behavior_weights
    breadth = Counter(normalize_music_name(t["artist"]) for t in tracks.values() if t["plays_today"])
    for row in tracks.values():
        plays = row["plays_today"]
        width = breadth[normalize_music_name(row["artist"])] if plays else 0
        row["artist_tracks_today"] = width
        exploration = (behavior.artistDeepExploration if width >= 8 else
                       behavior.artistExploration if width >= 5 else 0)
        immediate = min(40, behavior.play * min(plays, 3) + behavior.revisit * min(row["returns_today"], 2)
                        + behavior.starredToday * row["starred_today"] + exploration)
        # Normalize each overlapping window independently, then apply relative weights.
        score = (weights.today * immediate / 40 + weights.last7Days * min(row["days7"], 5) / 5
                 + weights.last30Days * min(row["days"], 10) / 10
                 + weights.last90Days * (min(row["days90"], 12) + 3 * row["starred"]) / 15)
        row["interest"] = round(100 * score / sum(weights), 6)
        strong = ((behavior.play and plays >= 2) or (behavior.revisit and row["returns_today"])
                  or exploration or (behavior.starredToday and row["starred_today"]))
        if weights.today and strong:
            row["interest_day"] = today.isoformat()


def _rank_seeds(tracks: Dict[UUID, dict], legacy: List[UUID]) -> List[dict]:
    ranked = sorted(tracks, key=lambda key: (
        -tracks[key].get("interest", 0), not tracks[key]["starred"], -tracks[key]["days"], -tracks[key]["days14"],
        -tracks[key]["days90"], -tracks[key]["plays"], -tracks[key]["last_day"], str(key),
    ))
    selected = {}
    styles = set()

    def take(key: UUID) -> None:
        if len(selected) >= SEEDS:
            return
        row = tracks[key]
        artist = normalize_music_name(row["artist"])
        if artist not in selected:
            selected[artist] = row
            styles.add(normalize_discovery_style(row["genre"]))

    # Leave half the pool for established interests and genre diversity.
    for key in ranked:
        if len(selected) >= SEEDS // 2 or not tracks[key].get("interest"):
            break
        take(key)
    for key in legacy:
        take(key)
    for key in ranked:
        style = normalize_discovery_style(tracks[key]["genre"])
        if style and style not in styles and tracks[key]["days"] >= 2:
            take(key)
    for key in ranked:
        if tracks[key]["days"] >= 2 or tracks[key]["starred"]:
            take(key)
    for key in ranked:
        if tracks[key]["days90"] >= 3:
            take(key)
    for key in ranked:
        take(key)
    return sorted(selected.values(), key=lambda row: -row.get("interest", 0))


def _listening_windows(user: User, reference: datetime, settings=AlbumDiscoverySettings()) -> Tuple[dict, dict]:
    # Windows include the partial current day. SQL timestamps are server-local.
    today = reference.date()
    first7 = today - timedelta(days=6)
    first14 = today - timedelta(days=13)
    first30 = today - timedelta(days=29)
    first90 = datetime.combine(today - timedelta(days=89), time.min, SHANGHAI)
    events = (
        User_Play_Activity.select(User_Play_Activity.track, User_Play_Activity.time)
        .where((User_Play_Activity.user == user)
               & User_Play_Activity.time.between(_local_naive(first90), _local_naive(reference)))
        .order_by(User_Play_Activity.time, User_Play_Activity.id)
    )
    counts = defaultdict(Counter)
    today_events = []
    for key, stamp in events.tuples().iterator():
        day = stamp.astimezone(SHANGHAI).date()
        counts[key][day] += 1
        if day == today:
            today_events.append((key, stamp))
    recent = {key: days for key, days in counts.items() if max(days) >= first30}
    all_days = sum(counts.values(), Counter())
    stats = {
        "start": datetime.combine(first30, time.min, SHANGHAI).isoformat(),
        "end": reference.isoformat(), "unique_tracks": len(recent),
        "plays14": sum(n for day, n in all_days.items() if day >= first14),
        "plays": sum(n for day, n in all_days.items() if day >= first30),
        "plays90": sum(all_days.values()), "distinct_days": sum(day >= first30 for day in all_days),
    }
    tracks = {}
    for key, track in _indexed_tracks(user, recent).items():
        artist = track.artist.get_artist_name()
        if (normalize_music_name(artist) in _UNKNOWN_ARTISTS
                or not track.title or track.duration <= 0):
            continue
        days = recent[key]
        star = getattr(track, "current_star", None)
        tracks[key] = {
            "track_id": str(key),
            "title": track.title, "artist": artist, "album": track.album.name,
            "play_dates": tuple(day.isoformat() for day in sorted(days) if day >= first30),
            "genre": track.genre or "", "duration": track.duration,
            "plays": sum(n for day, n in days.items() if day >= first30),
            "days": sum(day >= first30 for day in days),
            "plays14": sum(n for day, n in days.items() if day >= first14),
            "days14": sum(day >= first14 for day in days),
            "plays90": sum(days.values()), "days90": len(days),
            "starred": bool(star),
            "starred_today": bool(star and star.date.astimezone(SHANGHAI).date() == today
                                  and star.date <= _local_naive(reference)),
            "plays_today": days[today], "returns_today": 0,
            "plays7": sum(n for day, n in days.items() if day >= first7),
            "days7": sum(day >= first7 for day in days),
            "last_day": max(days).toordinal(),
        }
    # Tied timestamps cannot establish an intervening play.
    last = {}
    previous = None
    for key, stamp in today_events:
        if key not in tracks:
            continue
        if key in last and last[key] < previous < stamp:
            tracks[key]["returns_today"] += 1
        last[key] = previous = stamp
    _score_interest(tracks, today, settings)
    return tracks, stats


def collect_listening(
    user: User, reference: datetime, *, library_key: str = "main", storefront: str = "tr",
    settings: AlbumDiscoverySettings = AlbumDiscoverySettings(),
) -> dict:
    """Build private matching indices. Only aggregate selected seeds for model input."""
    storefront = validate_storefront(storefront)
    end = _shanghai_now(reference)
    with connection_scope():
        tracks, stats = _listening_windows(user, end, settings)
        legacy = [row.track.id for row in _select_seeds(user, end) if row.track.id in tracks]
        seeds = _rank_seeds(tracks, legacy)
        for track in tracks.values():
            track.pop("last_day")
        prefs = _DiscoveryPreferences(user)
        stats.update(seed_count=len(seeds), legacy_count=len(legacy))
        return {
            "stats": stats, "seeds": seeds, "legacy_seeds": [tracks[key] for key in legacy],
            "library": _library_index(),
            "historical": _prior_releases(library_key, storefront),
            "hidden_artists": sorted(prefs.hidden_artist_names),
            "hidden_genres": sorted(prefs.feedback["hidden_genres"]),
            "hidden_songs": [{"title": t, "artist": a} for t, a in sorted(prefs.hidden_songs)],
            "hidden_albums": [{"title": t, "artist": a} for t, a in sorted(prefs.hidden_albums)],
        }
