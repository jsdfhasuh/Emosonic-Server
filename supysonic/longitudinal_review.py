"""Follow retained daily recommendations across completed calendar-day windows."""

import json
import locale
import stat
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, NamedTuple, Optional, Set
from uuid import UUID

from peewee import chunked, fn

from .daily_review import _track_ids
from .db import (
    AlbumDiscoveryPlacement, Artist, Playlist, StarredTrack, Track, User, User_Play_Activity,
)

_LOOKBACK = 42
_MAX_ARCHIVE_BYTES = 2 * 1024 * 1024


class _Listing(NamedTuple):
    begin: datetime
    playlist_id: UUID
    tracks: Set[UUID]
    discoveries: Set[UUID]
    partial: bool = False


def _archived(user: User, root: Path, day: date) -> Optional[_Listing]:
    """Read only the exact daily file written by _archive_recommended_playlist."""
    from .recommend import _safe_archive_segment

    try:
        folder = root / _safe_archive_segment(user.name, user.id)
        path = folder / (day.isoformat() + ".json")
        if (folder.is_symlink() or path.is_symlink() or path.resolve(strict=True) != path
                or not stat.S_ISREG(path.stat().st_mode)):
            return None
        with path.open("rb") as handle:
            raw = handle.read(_MAX_ARCHIVE_BYTES + 1)
        if len(raw) > _MAX_ARCHIVE_BYTES:
            return None
        try:
            row = json.loads(raw)
        except UnicodeDecodeError:
            # The existing archive writer uses the host's default text encoding.
            row = json.loads(raw.decode(locale.getpreferredencoding(False)))
        if row["user"] != user.name or row["recommendation_day"] != day.isoformat():
            return None
        stamp = datetime.fromisoformat(row["created"])
        if stamp.tzinfo is not None or stamp.date() != day:
            return None
        if not isinstance(row["track_ids"], list) or not 1 <= len(row["track_ids"]) <= 1000:
            return None
        return _Listing(stamp, UUID(row["playlist_id"]), {UUID(k) for k in row["track_ids"]}, set())
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _listings(user: User, today: date, config: Optional[object]) -> Dict[date, _Listing]:
    from .recommend import (
        _get_recommend_playlist_archive_root, _get_recommendation_date_for_playlist,
        recommended_playlist_where,
    )

    oldest, newest = today - timedelta(days=_LOOKBACK), today - timedelta(days=7)
    days = {}
    # A retained playlist always wins over an old archive for that day.
    for playlist in Playlist.select().where(
        Playlist.user == user, recommended_playlist_where(),
        Playlist.created >= datetime.combine(oldest, time.min),
        Playlist.created < datetime.combine(newest + timedelta(days=1), time.min),
    ).order_by(Playlist.created.desc(), Playlist.id):
        day = _get_recommendation_date_for_playlist(playlist)
        if day == playlist.created.date() and day not in days:
            days[day] = _Listing(playlist.created, playlist.id, _track_ids(playlist.tracks), set())

    if config is not None:
        try:
            archive = Path(_get_recommend_playlist_archive_root(config))
            root = None if archive.is_symlink() else archive.resolve(strict=True)
        except (OSError, RuntimeError):
            root = None
        if root:
            for age in range(7, _LOOKBACK + 1):
                day = today - timedelta(days=age)
                if day not in days:
                    row = _archived(user, root, day)
                    if row:
                        days[day] = row

    placements = AlbumDiscoveryPlacement.select().where(
        AlbumDiscoveryPlacement.user == user, AlbumDiscoveryPlacement.day.between(oldest, newest),
    ).order_by(AlbumDiscoveryPlacement.created_at.desc(), AlbumDiscoveryPlacement.position)
    for item in placements:
        if item.created_at.date() != item.day:
            continue
        row = days.setdefault(item.day, _Listing(item.created_at, item.playlist_id, set(), set(), True))
        if item.playlist_id == row.playlist_id:
            row.discoveries.add(item.track_id)
            if row.partial:
                row.tracks.add(item.track_id)
    return days


def _evidence(user: User, days: dict, end: datetime) -> tuple:
    start = datetime.combine(min(days), time.min)
    ids = set().union(*(row.tracks for row in days.values()))
    tracks, first = {}, {}
    play = User_Play_Activity
    for batch in chunked(ids, 450):
        tracks.update((t.id, t) for t in Track.select(
            Track.id, Track.title, Track.album, Track.genre, Track.artist, Artist.name,
        ).join(Artist).where(Track.id.in_(batch)))
        first.update(play.select(play.track, fn.MIN(play.time)).where(
            play.user == user, play.track.in_(batch), play.time < end,
        ).group_by(play.track).tuples())
    plays, albums = defaultdict(list), defaultdict(list)
    for key, stamp, album in play.select(play.track, play.time, Track.album).join(Track).where(
        play.user == user, play.time >= start, play.time < end,
    ).order_by(play.time).tuples().iterator():
        plays[key].append(stamp)
        albums[album].append((key, stamp))
    stars = dict(StarredTrack.select(StarredTrack.starred, StarredTrack.date).where(
        StarredTrack.user == user, StarredTrack.date >= start, StarredTrack.date < end,
    ).tuples())
    return tracks, first, plays, albums, stars


def _window(days: dict, today: date, low: int, high: int, evidence: tuple) -> Optional[dict]:
    tracks, first, plays, albums, stars = evidence
    groups, examples, seen = {}, [], set()
    full_days = partial_days = 0
    for day, row in sorted(days.items(), reverse=True):
        if (today - day).days < high:
            continue
        full_days += not row.partial
        partial_days += row.partial
        start = day + timedelta(days=low - 1)
        stop = day + timedelta(days=high)
        for key in sorted((row.tracks & tracks.keys()) - seen):
            seen.add(key)
            track = tracks[key]
            source = "albumDiscovery" if key in row.discoveries else "daily"
            prior = key in first and first[key] < row.begin
            group = groups.setdefault((source, prior), dict(
                source=source, priorPlay=prior, listed=0, observed=0, firstObservedHere=0,
                returnedOnLaterDay=0, newStars=0, followedByOtherAlbumTracks=0,
            ))
            group["listed"] += 1
            stamps = [at for at in plays[key] if row.begin <= at and at.date() < stop]
            observed_days = {at.date() for at in stamps if at.date() >= start}
            star = key in stars and start <= stars[key].date() < stop
            returned = bool(observed_days and stamps[0].date() < max(observed_days))
            others = {other for other, at in albums[track.album_id]
                      if stamps and other != key and at > stamps[0] and start <= at.date() < stop}
            if not observed_days and not star and not others:
                continue
            group["observed"] += bool(observed_days)
            group["firstObservedHere"] += bool(observed_days and first[key].date() >= start)
            group["returnedOnLaterDay"] += returned
            group["newStars"] += star
            group["followedByOtherAlbumTracks"] += bool(others)
            examples.append(((star, returned, len(observed_days), len(others), day), {
                "source": source, "priorPlay": prior, "title": track.title[:100],
                "artist": track.artist.name[:80], "genre": (track.genre or "")[:48],
                "daysSinceListed": (today - day).days, "observedDays": len(observed_days),
                "returnedOnLaterDay": returned, "newStar": star,
                "otherAlbumTracksObservedLater": len(others),
            }))
    if not groups:
        return None
    examples.sort(key=lambda pair: pair[0], reverse=True)
    return {"days": [low, high], "fullPlaylistDays": full_days, "discoveryOnlyDays": partial_days,
            "groups": [groups[key] for key in sorted(groups)], "examples": [e for _, e in examples[:5]]}


def longitudinal_review(user: User, day: str, reference: datetime,
                        config: Optional[object] = None) -> Optional[dict]:
    """Day 1 is the listing date. Count one latest eligible listing per track per window."""
    from .recommend import _parse_recommendation_date

    today = _parse_recommendation_date(day)
    if not today or today > reference.date():
        return None
    days = _listings(user, today, config)
    if not days:
        return None
    evidence = _evidence(user, days, datetime.combine(today, time.min))
    windows = [_window(days, today, low, high, evidence) for low, high in ((2, 7), (8, 30))]
    if not any(windows):
        return None
    return {"playbackSource": "unknown", "listingDay": 1, "lookbackDays": _LOOKBACK,
            "unit": "latestEligibleListingPerTrackPerWindow", "windows": [w for w in windows if w]}
