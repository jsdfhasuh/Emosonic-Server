"""Read-only recognition against the same shared catalog as search and stream."""
from __future__ import annotations

import os
import re
import stat
from time import perf_counter
from uuid import UUID

from gevent import get_hub, monkey, sleep

from .album_discovery_candidates import _recording_ids
from .album_discovery_catalog import catalog_identifier, normalize_isrc, normalize_music_name
from .album_discovery_credits import _simplified, credits
from .artist_charts import is_live_recording
from .bilibili_discovery.matcher import _title_parts, recording_version
from .db import (
    Album, Artist, ClientPrefs, Track, TrackArtist, User, connection_scope,
    serialize_track_child,
)

MAX_TAG_READS = 24
MAX_FILE_CHECKS = 48
_EXTRA_VERSIONS = {
    "instrumental": re.compile(r"伴奏|纯音乐|\b(?:instrumental|karaoke)\b"),
    "rerecorded": re.compile(r"重录|重新录制|\bre-?record(?:ing|ed)?\b"),
    "demo": re.compile(r"\bdemo\b|样带"),
}
_FEAT = re.compile(r"\s*(?:[(\[]\s*)?\b(?:feat(?:uring)?|ft)\.?\s+", re.I)


def empty_groups() -> dict:
    return {"exactMatches": [], "possibleMatches": [], "alternateMatches": [],
            "artistMatches": None}


def _remaining(deadline: float) -> None:
    if perf_counter() >= deadline:
        raise TimeoutError()


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", "", normalize_music_name(text))


def _title(title: str, album: str) -> tuple[str, str]:
    title = _simplified(normalize_music_name(title))
    album = _simplified(normalize_music_name(album))
    title = _FEAT.split(title)[0].rstrip(" ([")
    base, _ = _title_parts(title)
    for version, pattern in _EXTRA_VERSIONS.items():
        found = pattern.search(title)
        if found and found.start() > 0:
            base = re.split(r"[(\[]|\s[-–—]\s", title[:found.start()])[0].strip()
            return _key(base), version
    version = recording_version(title, album)
    if base == title:
        for kind, pattern in _EXTRA_VERSIONS.items():
            if pattern.search(album):
                return _key(base), kind
        if is_live_recording(title, album):
            version = "live"
        elif version == "live":
            version = "studio"
    return _key(base), version


def _artist_groups(name: str, deadline: float) -> tuple[Artist | None, set[UUID], list[set[UUID]]]:
    from .api.search import _search_terms

    parts = credits(re.sub(r"\s+/\s+", " & ", _FEAT.sub(" & ", name).rstrip(")]"))) or [name]
    # Match literal group names before splitting a duet. Fold indexed aliases
    # once, including names on case-sensitive databases.
    names = [name, *parts]
    wanted = {}
    for i, label in enumerate(names):
        for term in _search_terms(label):
            wanted.setdefault(_key(term), set()).add(i)
    rows = Artist.select(Artist.id, Artist.name, Artist.real_artist)
    aliases = {}
    found = [set() for _ in names]
    for index, (artist_id, artist_name, canonical) in enumerate(rows.tuples().iterator()):
        if index % 256 == 0:
            _remaining(deadline)
            if monkey.is_module_patched("socket"):
                sleep(0)
        primary = canonical or artist_id
        aliases.setdefault(primary, set()).add(artist_id)
        key = _key(artist_name)
        if key:
            for i in wanted.get(key, ()):
                found[i].add(primary)
    if len(found[0]) == 1:
        found = found[:1]
    else:
        found = found[1:]
    if not found or len(found[0]) != 1:
        return None, set(), []
    lead = next(iter(found[0]))
    guests = [aliases[next(iter(group))] if len(group) == 1 else set()
              for group in found[1:]]
    return Artist.get_by_id(lead), aliases[lead], guests


def _file(path: str, tags: bool) -> tuple[int, str | None, str | None] | None:
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            return None
        song_id, isrc = _recording_ids(path) if tags else (None, None)
        return info.st_size, song_id, isrc
    except (FileNotFoundError, NotADirectoryError):
        return None


def _classify(match: dict, version: str, local: str, duration: int,
              apple_id: str | None, isrc: str | None) -> str:
    if version != local and "unknown" not in (version, local):
        return "alternateMatches"
    if "unknown" in (version, local):
        return "possibleMatches"
    expected_isrc = normalize_isrc(match.get("isrc"))
    # ISRC takes priority, including conflicts when Apple uses the same ID.
    if expected_isrc and isrc:
        same = expected_isrc == isrc
    else:
        same = apple_id and apple_id == match.get("appleMusicTrackId")
    total = match.get("trackDurationMs")
    if same and (not total or abs(total - duration * 1000) <= 3000):
        return "exactMatches"
    return "possibleMatches"


def _translation_rank(match: dict, album: str, track: Track) -> tuple | None:
    """Shortlist differently titled releases, never infer identity from a year."""
    total = match.get("trackDurationMs")
    if total and abs(total - track.duration * 1000) > 3000:
        return None
    same_year = track.year is not None and track.year == match.get("releaseYear")
    same_album = bool(album) and _key(_simplified(track.album.name)) == album
    if not (total or same_album or same_year):
        return None
    return not same_album, not same_year, -track.bitrate, str(track.id)


def match_library(match: dict, user: User, client: ClientPrefs, deadline: float) -> dict:
    result = empty_groups()
    title, version = _title(match["title"], match.get("album") or "")
    album = _key(_simplified(match.get("album") or ""))
    _remaining(deadline)
    with connection_scope():
        artist, leads, guests = _artist_groups(match["artist"], deadline)
        if not artist or not title:
            return result
        _remaining(deadline)
        credited = TrackArtist.select(TrackArtist.track_id).where(TrackArtist.artist_id.in_(leads))
        tracks = (Track.select(Track, Artist.id, Artist.name, Artist.real_artist, Album.id, Album.name)
                  .join(Artist).switch(Track).join(Album)
                  .where((Track.artist.in_(leads)) | (Track.id.in_(credited)), Track.duration > 0)
                  .order_by(Track.play_count.desc(), Track.id))
        candidates = []
        others = []
        translations = []
        strong_id = normalize_isrc(match.get("isrc")) or catalog_identifier(match.get("appleMusicTrackId"))
        for index, track in enumerate(tracks.iterator()):
            if index % 64 == 0 and monkey.is_module_patched("socket"):
                sleep(0)
            _remaining(deadline)
            base, local = _title(track.title, track.album.name)
            if base == title:
                candidates.append((track, local))
                translations.clear()
            else:
                if track.artist_id in leads and len(others) < MAX_FILE_CHECKS:
                    others.append((track, None))
                if not candidates and strong_id and version != "unknown" and local == version:
                    rank = _translation_rank(match, album, track)
                    if rank is not None:
                        translations.append((rank, track))

        if translations:
            candidates = [(track, version) for _, track in sorted(translations, key=lambda p: p[0])]
        else:
            candidates.sort(key=lambda row: (
                _key(_simplified(row[0].album.name)) != album,
                -row[0].bitrate, str(row[0].id),
            ))
        artist_songs = []
        identified = set()
        checked = {}
        # A long list of duplicates must not consume the artist group's
        # file budget or turn uninspected copies into speculative matches.
        for track, local in candidates[:MAX_TAG_READS] + others:
            _remaining(deadline)
            if local is None:
                if len(artist_songs) >= 5:
                    break
                if track.id in identified:
                    continue
            elif guests or track.artist_id not in leads:
                ids = {track.artist_id}
                ids.update(row.artist_id_id for row in TrackArtist.select(
                    TrackArtist.artist_id).where(TrackArtist.track_id == track.id))
                if (any(group.isdisjoint(ids) for group in guests)
                        or (track.artist_id not in leads and
                            not any(track.artist_id in group for group in guests))):
                    continue
            tags = bool(local is not None and (match.get("isrc") or match.get("appleMusicTrackId")))
            # Keep pooled MySQL sockets on the request hub. Only regular file
            # operations move to native threads, including the serializer stat.
            if track.id not in checked:
                if len(checked) >= MAX_FILE_CHECKS:
                    break
                if monkey.is_module_patched("socket"):
                    checked[track.id] = get_hub().threadpool.apply(_file, (track.path, tags))
                else:
                    checked[track.id] = _file(track.path, tags)
            file_info = checked[track.id]
            if file_info is None:
                continue
            size, apple_id, isrc = file_info
            if local is None:
                group = artist_songs
            else:
                key = _classify(match, version, local, track.duration, apple_id, isrc)
                if translations and key != "exactMatches":
                    continue
                identified.add(track.id)
                group = result[key]
            if len(group) < 5:
                _remaining(deadline)
                group.append(serialize_track_child(track, user, client, file_size=size))
        if artist_songs:
            result["artistMatches"] = {
                "artistId": str(artist.id), "artistName": artist.name, "songs": artist_songs,
            }
    return result
