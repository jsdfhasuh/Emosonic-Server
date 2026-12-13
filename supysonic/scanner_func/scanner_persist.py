"""Persist scanned track records and resolve track-level artist assignments."""

from __future__ import annotations

from datetime import datetime
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from ..db import Album, Artist, Track
from .scanner_lookup import findArtist, findFolder, findRootFolder

if TYPE_CHECKING:
    from ..scanner import Scanner


def _title(value: object) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def match_nfo_track(entries: list, disc: int, number: int, title: str):
    """Never use the first repeated number or a credit belonging to another title."""
    candidates = []
    for item in entries:
        try:
            if int(item.get("cdnum", 1)) == disc and int(item.get("position", 1)) == number:
                candidates.append(item)
        except (TypeError, ValueError):
            continue
    if len(candidates) == 1 and (not title or not candidates[0].get("title")):
        return candidates[0]
    exact = [t for t in candidates if title and _title(t.get("title")) == _title(title)]
    if len(exact) == 1:
        return exact[0]
    if exact and all(t.get("artist") == exact[0].get("artist") for t in exact):
        return exact[0]
    return None


def tag_credits(names: List[str]) -> List[str]:
    parts = [n.strip() for name in names for n in re.split(
        r"\s+(?:&|with|feat\.?|/)\s+|[;；、]|(?<=[\u3400-\u9fff])/(?=[\u3400-\u9fff])",
        name, flags=re.I,
    ) if n.strip()]
    return list(dict.fromkeys(parts))


def resolveTrackArtists(
    scanner: Scanner,
    nfo_data: Dict[str, Any],
    track_data: Dict[str, Any],
    fallback_artists: List[str],
) -> Tuple[List[str], Artist]:
    item = match_nfo_track(nfo_data.get("album", {}).get("track", []),
                           track_data["disc"], track_data["number"], track_data.get("title", ""))
    track_artists = (item or {}).get("artist") or tag_credits(track_data.get("_tag_artists", []))
    if not track_artists:
        track_artists = fallback_artists

    return track_artists, findArtist(scanner, track_artists[0])


def createOrUpdateTrack(
    scanner: Scanner,
    track: Optional[Track],
    path: str,
    mtime: int,
    track_data: Dict[str, Any],
    album: Album,
    artist: Artist,
) -> Optional[Track]:
    if track is None:
        track_data["root_folder"] = findRootFolder(path)
        track_data["folder"] = findFolder(path)
        track_data["album"] = album
        track_data["artist"] = artist
        track_data["created"] = datetime.fromtimestamp(mtime)
        try:
            track = Track.create(**track_data)
            scanner.stats().added.tracks += 1
        except ValueError:
            scanner.stats().errors.append(path)
            return None
        return track

    if track.album.id != album.id:
        track_data["album"] = album
    if track.artist.id != artist.id:
        track_data["artist"] = artist

    try:
        for attr, value in track_data.items():
            setattr(track, attr, value)
        track.save()
    except ValueError:
        scanner.stats().errors.append(path)
        return None

    return track
