"""Collect read-only, account-scoped inputs for regional album recommendations."""

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
import json
from typing import Dict, List, Tuple
from uuid import UUID

from peewee import JOIN, fn

from .album_discovery_catalog import normalize_discovery_style, normalize_music_name
from .album_discovery_candidates import _DiscoveryPreferences, _select_seeds, _shanghai_now
from .album_discovery_context import _indexed_tracks, _local_naive
from .album_discovery_quota import SHANGHAI
from .regional_preview import SEEDS
from .db import (
    Album, AlbumDiscoveryPreview, Artist, Track, User, User_Play_Activity, connection_scope,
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


def _prior_releases(user: User, library_key: str, start: datetime, end: datetime) -> List[dict]:
    previews = (
        AlbumDiscoveryPreview.select(AlbumDiscoveryPreview.payload)
        .where((AlbumDiscoveryPreview.user == user)
               & (AlbumDiscoveryPreview.library_key == library_key)
               & (AlbumDiscoveryPreview.day.between(start.date(), end.date()))
               & (AlbumDiscoveryPreview.created_at <= _local_naive(end)))
        .order_by(AlbumDiscoveryPreview.day)
    )
    albums = {}
    for preview in previews:
        for candidate in json.loads(preview.payload).get("candidates", []):
            album = candidate["album"]
            albums[album["album_id"]] = {
                key: album[key] for key in ("album_id", "title", "artist")
            }
    return list(albums.values())


def _rank_seeds(tracks: Dict[UUID, dict], legacy: List[UUID]) -> List[dict]:
    # Preserve the previous selector's picks when eligible. Prefer diversity only
    # among repeat listeners' tracks, then fill remaining slots by listening days.
    ranked = sorted(tracks, key=lambda key: (
        not tracks[key]["starred"], -tracks[key]["days"], -tracks[key]["days14"],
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
    return list(selected.values())


def _listening_windows(user: User, reference: datetime) -> Tuple[dict, dict]:
    # Windows include the partial current day. SQL timestamps are server-local.
    today = reference.date()
    first14 = today - timedelta(days=13)
    first30 = today - timedelta(days=29)
    first90 = datetime.combine(today - timedelta(days=89), time.min, SHANGHAI)
    events = (
        User_Play_Activity.select(User_Play_Activity.track, User_Play_Activity.time)
        .where((User_Play_Activity.user == user)
               & User_Play_Activity.time.between(_local_naive(first90), _local_naive(reference)))
    )
    counts = defaultdict(Counter)
    for key, stamp in events.tuples().iterator():
        counts[key][stamp.astimezone(SHANGHAI).date()] += 1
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
        tracks[key] = {
            "track_id": str(key), "title": track.title, "artist": artist, "album": track.album.name,
            "genre": track.genre or "", "duration": track.duration,
            "plays": sum(n for day, n in days.items() if day >= first30),
            "days": sum(day >= first30 for day in days),
            "plays14": sum(n for day, n in days.items() if day >= first14),
            "days14": sum(day >= first14 for day in days),
            "plays90": sum(days.values()), "days90": len(days),
            "starred": bool(getattr(track, "current_star", None)),
            "last_day": max(days).toordinal(),
        }
    return tracks, stats


def collect_listening(user: User, reference: datetime, *, library_key: str = "main") -> dict:
    """Build private matching indices. Only aggregate selected seeds for model input."""
    end = _shanghai_now(reference)
    start = end - timedelta(days=29)
    with connection_scope():
        tracks, stats = _listening_windows(user, end)
        legacy = [row.track.id for row in _select_seeds(user, end) if row.track.id in tracks]
        seeds = _rank_seeds(tracks, legacy)
        for track in tracks.values():
            track.pop("last_day")
        prefs = _DiscoveryPreferences(user)
        stats.update(seed_count=len(seeds), legacy_count=len(legacy))
        return {
            "stats": stats, "seeds": seeds, "legacy_seeds": [tracks[key] for key in legacy],
            "library": _library_index(),
            "historical": _prior_releases(user, library_key, start, end),
            "hidden_artists": sorted(prefs.hidden_artist_names),
            "hidden_genres": sorted(prefs.feedback["hidden_genres"]),
            "hidden_songs": [{"title": t, "artist": a} for t, a in sorted(prefs.hidden_songs)],
            "hidden_albums": [{"title": t, "artist": a} for t, a in sorted(prefs.hidden_albums)],
        }
