"""Match library credits and editions against Apple Music CN public metadata."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
import re
from urllib.parse import urlsplit

from PIL import Image
import requests

from .album_discovery_candidates import _recording_ids
from .album_discovery_catalog import CatalogAlbum, CatalogError, CatalogTrack
from .album_discovery_public_catalog import (
    PublicAppleMusicCatalog, _artists, _descriptor, _identity, _object, _text,
)
from .artist_charts import normalized
from .db import Album, Artist, Track

NameCheck = Callable[[dict], bool]
_MAX_IMAGE = 8 * 1024 * 1024
_EDITION = re.compile(
    r"\b(?:live|remix|remaster(?:ed)?|deluxe|acoustic|demo|karaoke|cover|unplugged)\b"
    r"|演唱会|现场|翻唱|重制|混音版"
)


@dataclass(frozen=True)
class Match:
    url: str
    artwork: str
    released: str = ""
    assisted: bool = False


def _name(value: str) -> str:
    return re.sub(r"\s*-\s*(?:single|ep)$", "", normalized(value)).strip()


def _artwork(row: dict, field: str = "artwork") -> str:
    return _text(_object(_object(row.get(field)).get("dictionary")).get("url"))


def download_artwork(template: str) -> Image.Image:
    """Allow near-square covers, but not social banners or remote redirects."""
    url = (template.replace("{w}", "1200").replace("{h}", "1200")
           .replace("{c}", "bb").replace("{f}", "jpg"))
    parts = urlsplit(url)
    if (parts.scheme != "https" or not re.fullmatch(r"is\d+-ssl\.mzstatic\.com", parts.netloc)
            or not parts.path.startswith("/image/thumb/") or parts.query or parts.fragment
            or "{" in url or "}" in url):
        raise CatalogError("Invalid Apple artwork URL")
    data = BytesIO()
    with requests.get(url, stream=True, timeout=(5, 12), allow_redirects=False) as response:
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("image/"):
            raise CatalogError("Apple artwork unavailable")
        for chunk in response.iter_content(65536):
            if data.tell() + len(chunk) > _MAX_IMAGE:
                raise CatalogError("Apple artwork too large")
            data.write(chunk)
    data.seek(0)
    with Image.open(data, formats=("JPEG", "PNG", "WEBP")) as image:
        short, long = sorted(image.size)
        if short < 240 or long > 2400 or short < long * 0.9:
            raise CatalogError("Unexpected Apple artwork dimensions")
        return image.convert("RGB")


def _song_id(track: Track) -> str | None:
    return _recording_ids(track.path)[0] if track.path and Path(track.path).is_file() else None


def _same_length(track: Track, other: CatalogTrack) -> bool:
    return bool(track.duration and abs(track.duration * 1000 - other.duration_ms) <= 3000)


def _edition(value: str) -> set[str]:
    return set(_EDITION.findall(normalized(value)))


def _aligned(tracks: Sequence[Track], release: CatalogAlbum) -> list[tuple[Track, CatalogTrack]]:
    """A name check cannot override conflicting positions, durations or versions."""
    if not tracks or len(tracks) > len(release.tracks):
        return []
    index = {(t.disc_number, t.track_number): t for t in release.tracks}
    positions = [(t.disc or 1, t.number) for t in tracks]
    if len(set(positions)) != len(tracks):
        return []
    pairs = []
    for track, pos in zip(tracks, positions):
        other = index.get(pos)
        if (not other or not _same_length(track, other)
                or _edition(track.title) != _edition(other.title)):
            return []
        pairs.append((track, other))
    return pairs


def _album_rows(catalog: PublicAppleMusicCatalog, artist: str, title: str) -> list[dict]:
    page = catalog._page("search", f"{artist} {title}")
    return page.rows("square-section - album") if page else []


def match_album(catalog: PublicAppleMusicCatalog, album: Album, tracks: Sequence[Track],
                check: NameCheck | None = None) -> Match | None:
    """Require a unique, credited edition. Ask only about naming differences."""
    if not tracks:
        return None
    artist = album.artist.get_artist_name()
    rows = _album_rows(catalog, artist, album.name)
    if not rows and normalized(album.name).endswith(normalized(artist)):
        # Some imported album titles concatenate the artist without a separator.
        shortened = album.name[:-len(artist)].strip()
        if shortened:
            rows = _album_rows(catalog, artist, shortened)
    song_id = _song_id(tracks[0])
    candidates = {}
    seen = set()
    for row in rows:
        identifier = _descriptor(row, "album")
        if (not identifier or identifier in seen or not any(
            normalized(credit.name) == normalized(artist) for credit in _artists(row.get("subtitleLinks"))
        )):
            continue
        if len(seen) >= 4:
            break
        seen.add(identifier)
        release = catalog.get_release(identifier)
        if not release or _edition(album.name) != _edition(release.title):
            continue
        local_year = str(album.year or album.release_date or "")[:4]
        if local_year and release.release_date and not release.release_date.startswith(local_year):
            continue
        pairs = _aligned(tracks, release)
        if not pairs or (song_id and song_id != pairs[0][1].song_id):
            continue
        different = [(a.title, b.title) for a, b in pairs if normalized(a.title) != normalized(b.title)]
        same_title = _name(album.name) == _name(release.title)
        assisted = not same_title or bool(different)
        if len(pairs) != len(release.tracks) and not song_id:
            continue
        if assisted and (not check or len(pairs) != len(release.tracks) or len(different) > 8
                         or (len(pairs) < 2 and not song_id)):
            continue
        candidates[identifier] = (release, row, pairs, different, assisted)
    if len(candidates) != 1:
        return None
    release, row, pairs, different, assisted = next(iter(candidates.values()))
    if any((identifier := _song_id(t)) and identifier != other.song_id
           for t, other in pairs[1:]):
        return None
    if assisted and not check({
        "kind": "album", "artist": artist, "names": [album.name, release.title],
        "tracks": len(tracks), "title_pairs": different,
    }):
        return None
    released = release.release_date
    if not re.fullmatch(r"\d{4}", released):
        try:
            released = date.fromisoformat(released).isoformat()
        except ValueError:
            released = ""
    return Match(release.url, _artwork(row), released, assisted)


def _credit_rows(catalog: PublicAppleMusicCatalog, track: Track, name: str,
                 song_id: str | None) -> list[tuple[str, str, tuple]]:
    if song_id:
        page, row = catalog._song_detail(song_id)
        audio = _object(page.schema.get("audio")) if page else {}
        album_id = _identity(_object(audio.get("inAlbum")).get("url"), "album")
        if album_id and _identity(audio.get("url"), "song") == song_id:
            return [(album_id, song_id, _artists(row.get("artistLinks")))]
        return []
    page = catalog._page("search", f"{track.title} {name}")
    results = []
    for row in page.rows("track-section - song") if page else ():
        if normalized(_text(row.get("title"))) != normalized(track.title):
            continue
        identifier = _descriptor(row, "song")
        album_id = _identity(_object(row.get("contentDescriptor")).get("url"), "album")
        if identifier and album_id:
            results.append((album_id, identifier, _artists(row.get("subtitleLinks"))))
    return results[:3]


def _artist_image(catalog: PublicAppleMusicCatalog, artist_id: str, name: str,
                  assisted: bool) -> Match | None:
    page = catalog._page("artist", artist_id)
    for section in page.sections if page else ():
        if ".ArtistDetailHeader-" not in section:
            continue
        for row in page.rows(section):
            if (_descriptor(row, "artist") != artist_id
                    or normalized(_text(row.get("title"))) != normalized(name)):
                continue
            # og:image and fallbackArtwork can be the first album cover.
            artwork = _artwork(row, "circleArtwork") or _artwork(row)
            if artwork and artwork != _artwork(row, "fallbackArtwork"):
                return Match(page.canonical, artwork, assisted=assisted)
    return None


def match_artist(catalog: PublicAppleMusicCatalog, artist: Artist, tracks: Sequence[Track],
                 check: NameCheck | None = None) -> Match | None:
    """Use a verified recording credit, including guests, never a name-only hit."""
    name = artist.get_artist_name()
    if normalized(name) in {"", "unknown", "unknown artist", "群星", "various artists", "未知艺术家"}:
        return None
    for track in tracks[:2]:
        song_id = _song_id(track)
        exact, alternatives = {}, {}
        for album_id, identifier, credits in _credit_rows(catalog, track, name, song_id):
            if not credits:
                continue
            release = catalog.get_release(album_id)
            if not release or (not song_id and _name(track.album.name) != _name(release.title)):
                continue
            other = next((t for t in release.tracks if t.song_id == identifier), None)
            if (not other or normalized(track.title) != normalized(other.title)
                    or not _same_length(track, other)):
                continue
            for credit in credits:
                if normalized(name) == normalized(credit.name):
                    exact[credit.artist_id] = credit.name
                elif len(credits) == 1 and track.artist_id == artist.id:
                    alternatives[credit.artist_id] = credit.name
        if len(exact) > 1:
            return None
        if exact:
            key, label = next(iter(exact.items()))
            return _artist_image(catalog, key, label, False)
        if check and len(alternatives) == 1:
            key, label = next(iter(alternatives.items()))
            if check({"kind": "artist", "names": [name, label],
                      "recording": track.title, "album": track.album.name}):
                return _artist_image(catalog, key, label, True)
            return None
    # For translated track titles, the complete verified release can still
    # identify its own album artist. Never use this for an incidental guest.
    if tracks and tracks[0].album.artist_id == artist.id:
        album = tracks[0].album
        local = sorted((t for t in tracks if t.album_id == album.id), key=lambda t: (t.disc, t.number))
        result = match_album(catalog, album, local, check)
        if result:
            page = catalog._page("album", _identity(result.url, "album"))
            credits = {key for credit in (page.schema.get("byArtist") or []) if isinstance(credit, dict)
                       and normalized(_text(credit.get("name"))) == normalized(name)
                       and (key := _identity(credit.get("url"), "artist"))} if page else set()
            if len(credits) == 1:
                return _artist_image(catalog, credits.pop(), name, result.assisted)
    return None
