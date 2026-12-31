"""Match library credits and editions against Apple Music CN public metadata."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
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


def _metadata_release(catalog: PublicAppleMusicCatalog, identifier: str) -> CatalogAlbum | None:
    """Apple also publishes one track list per disc. Keep discovery orders unchanged."""
    release = catalog.get_release(identifier)
    if release:
        return release
    page = catalog._page("album", identifier)
    base = "track-list - " + identifier
    if not page or base in page.sections:
        return None
    sections = [key for key in page.sections if key.startswith(base + " - ")]
    if len(sections) < 2:
        return None
    tracks = []
    for disc in range(1, len(sections) + 1):
        rows = page.rows(f"{base} - {disc}")
        if not rows or any(_object(row).get("discNumber") != disc for row in rows):
            return None
        tracks.extend(rows)
    combined = replace(page, sections={**page.sections, base: {"items": tracks}})
    return catalog._release(combined, identifier)


def _track_name(value: str) -> str:
    return normalized(value).replace("(instrumental)", "(纯音乐)")


def match_album(catalog: PublicAppleMusicCatalog, album: Album, tracks: Sequence[Track],
                check: NameCheck | None = None) -> Match | None:
    """Require a unique, credited edition. Ask only about naming differences."""
    if not tracks:
        return None
    artist = album.artist.get_artist_name()
    rows = _album_rows(catalog, artist, album.name)
    if normalized(artist) and normalized(album.name).endswith(normalized(artist)):
        # Some imported album titles concatenate the artist without a separator.
        shortened = album.name[:-len(artist)].strip()
        if shortened and not any(_descriptor(row, "album") for row in rows):
            rows = _album_rows(catalog, artist, shortened)
    song_id = _song_id(tracks[0])
    candidates = {}
    seen = set()
    for row in rows:
        identifier = _descriptor(row, "album")
        credits = _artists(row.get("subtitleLinks"))
        if not identifier or identifier in seen or not credits:
            continue
        same_artist = any(normalized(c.name) == normalized(artist) for c in credits)
        if not same_artist and (not check or len(credits) != 1 or len(tracks) < 3):
            continue
        if len(seen) >= 4:
            break
        seen.add(identifier)
        release = _metadata_release(catalog, identifier)
        if not release or _edition(album.name) != _edition(release.title):
            continue
        if not same_artist and normalized(release.artist) != normalized(credits[0].name):
            continue
        local_year = str(album.year or album.release_date or "")[:4]
        if local_year and release.release_date and not release.release_date.startswith(local_year):
            continue
        pairs = _aligned(tracks, release)
        if not pairs or (song_id and song_id != pairs[0][1].song_id):
            continue
        different = [(a.title, b.title) for a, b in pairs if _track_name(a.title) != _track_name(b.title)]
        same_title = _name(album.name) == _name(release.title)
        if not same_artist and (len(different) > len(tracks) // 3 or not (
            same_title or _name(album.name.removesuffix(artist).strip()) == _name(release.title)
        )):
            continue
        assisted = not same_artist or not same_title or bool(different)
        if len(pairs) != len(release.tracks) and not song_id:
            continue
        if assisted and (not check or len(pairs) != len(release.tracks) or len(different) > 8
                         or (len(pairs) < 2 and not song_id)):
            continue
        candidates[identifier] = (release, row, pairs, different, assisted, same_artist)
    if len(candidates) != 1:
        return None
    release, row, pairs, different, assisted, same_artist = next(iter(candidates.values()))
    if any((identifier := _song_id(t)) and identifier != other.song_id
           for t, other in pairs[1:]):
        return None
    if assisted and not check({
        "kind": "album", "artist": artist, "names": [album.name, release.title],
        **({"catalog_artist": release.artist} if not same_artist else {}),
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
                  assisted: bool, *, allow_unpictured: bool = False) -> Match | None:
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
            if allow_unpictured:
                return Match(page.canonical, "", assisted=assisted)
    return None


def representative_tracks(artist: Artist, tracks: Sequence[Track]) -> list[Track]:
    """Offer the model original recordings from different albums, never play history."""
    ordered = sorted(
        (t for t in tracks if t.title and t.duration and t.album.name),
        key=lambda t: (bool(_edition(t.title) or re.search(r"\bDJ\b|DJ版", t.title, re.I)),
                       t.artist_id != artist.id, t.album.artist_id != artist.id,
                       t.number or 9999, str(t.id)),
    )
    unique = {}
    for track in ordered:
        unique.setdefault(normalized(track.title), track)
    albums = {}
    for track in unique.values():
        albums.setdefault(track.album_id, track)
    selected = list(albums.values())[:8]
    for track in unique.values():
        if len(selected) == 12:
            break
        if track not in selected:
            selected.append(track)
    return selected


def _guest_recording(catalog: PublicAppleMusicCatalog, track: Track):
    """Some guests appear only on the host's album, outside the song search results."""
    host = track.artist.name
    expected_id = _song_id(track)
    for row in _album_rows(catalog, host, track.album.name)[:3]:
        album_id = _descriptor(row, "album")
        if not album_id or not any(normalized(a.name) == normalized(host)
                                   for a in _artists(row.get("subtitleLinks"))):
            continue
        release = _metadata_release(catalog, album_id)
        if not release or _name(track.album.name) != _name(release.title):
            continue
        other = next((t for t in release.tracks if (t.disc_number, t.track_number)
                      == (track.disc or 1, track.number)), None)
        if not other or not _same_length(track, other) or (expected_id and expected_id != other.song_id):
            continue
        # Brackets around a duet credit may differ between the tag and the catalog.
        if re.sub(r"[\[\]()]", "", _track_name(track.title)) != re.sub(r"[\[\]()]", "", _track_name(other.title)):
            continue
        page, detail = catalog._song_detail(other.song_id)
        audio = _object(page.schema.get("audio")) if page else {}
        if (_identity(_object(audio.get("inAlbum")).get("url"), "album") != album_id
                or _identity(audio.get("url"), "song") != other.song_id):
            continue
        credits = _artists(detail.get("artistLinks"))
        if any(normalized(c.name) == normalized(host) for c in credits):
            yield track, other, True, credits


def _search_recordings(catalog: PublicAppleMusicCatalog, queries: list[tuple[Track, str, str]]):
    """Limit release fetches across all three searches, including ambiguous hits."""
    fetched = set()
    for track, title, name in queries:
        expected_id = _song_id(track)
        page = catalog._page("search", f"{title} {name}")
        for row in page.rows("track-section - song")[:6] if page else ():
            song_id = _descriptor(row, "song")
            album_id = _identity(_object(row.get("contentDescriptor")).get("url"), "album")
            if (not song_id or not album_id or (expected_id and expected_id != song_id)
                    or _track_name(_text(row.get("title"))) != _track_name(title)):
                continue
            if album_id not in fetched and len(fetched) >= 5:
                continue
            fetched.add(album_id)
            release = _metadata_release(catalog, album_id)
            if not release:
                continue
            other = next((t for t in release.tracks if t.song_id == song_id), None)
            if (not other or not _same_length(track, other) or _edition(track.title) != _edition(other.title)
                    or _track_name(other.title) != _track_name(title)):
                continue
            anchored = bool(expected_id) or _name(track.album.name) == _name(release.title)
            yield track, other, anchored, _artists(row.get("subtitleLinks"))


def match_artist_again(catalog: PublicAppleMusicCatalog, artist: Artist, samples: list[Track],
                       hints: dict, check: NameCheck, *, allow_unpictured: bool = False) -> Match | None:
    """Model suggestions are search keys. Only Apple credits supply artist IDs."""
    original = artist.get_artist_name()
    aliases = {normalized(n): n for n in hints["aliases"] if normalized(n) != normalized(original)}
    names = list(aliases.values()) + [original]
    queries = []
    for index, title in hints["works"]:
        if 0 <= index < len(samples):
            track = samples[index]
            if len(title) == 32 and len(track.title) > 32:
                title = ""
            queries.append((track, title or track.title, names[len(queries) % len(names)]))
    if not hints["works"] and aliases and len(samples) == 1:
        queries.append((samples[0], samples[0].title, names[0]))
    if not queries:
        return None
    if len(queries) < 3 and aliases:
        track = queries[0][0]
        queries.append((track, track.title, original))

    guest = next((t for t, _, _ in queries if t.artist_id != artist.id), None)
    matches = {}

    def recordings():
        yield from _search_recordings(catalog, queries[:3])
        if guest and not any(hit[2] for group in matches.values() for hit in group.values()):
            yield from _guest_recording(catalog, guest)

    for track, other, anchored, credits in recordings():
        exact = [c for c in credits if normalized(c.name) == normalized(original)]
        possible = exact or [c for c in credits if normalized(c.name) in aliases]
        if len({c.artist_id for c in possible}) > 1:
            return None
        if not possible:
            continue
        credit = possible[0]
        # A featured artist's suggested spelling must never select the host.
        if (not exact and track.artist_id != artist.id
                and (len(credits) == 1 or normalized(credit.name) == normalized(track.artist.name))):
            continue
        if (track.artist_id != artist.id and normalized(credit.name) != normalized(track.artist.name)
                and any(normalized(c.name) == normalized(track.artist.name) for c in credits)):
            anchored = True
        hits = matches.setdefault(credit.artist_id, {})
        title = normalized(track.title)
        if anchored or title not in hits:
            hits[title] = (track, other, anchored, credit.name)
    if len(matches) != 1:
        return None
    identifier, hits = next(iter(matches.items()))
    if not any(hit[2] for hit in hits.values()) and len({hit[1].song_id for hit in hits.values()}) < 2:
        return None
    label = next(iter(hits.values()))[3]
    if any(normalized(hit[3]) != normalized(label) for hit in hits.values()):
        return None
    pairs = [(t.title, other.title) for t, other, _, _ in hits.values()]
    if (normalized(original) != normalized(label) or any(_track_name(a) != _track_name(b) for a, b in pairs)):
        if not check({"kind": "artist", "names": [original, label], "title_pairs": pairs}):
            return None
    return _artist_image(catalog, identifier, label, True, allow_unpictured=allow_unpictured)


def match_artist(catalog: PublicAppleMusicCatalog, artist: Artist, tracks: Sequence[Track],
                 check: NameCheck | None = None, *, allow_unpictured: bool = False) -> Match | None:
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
            return _artist_image(catalog, key, label, False, allow_unpictured=allow_unpictured)
        if check and len(alternatives) == 1:
            key, label = next(iter(alternatives.items()))
            if check({"kind": "artist", "names": [name, label],
                      "recording": track.title, "album": track.album.name}):
                return _artist_image(catalog, key, label, True, allow_unpictured=allow_unpictured)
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
                return _artist_image(catalog, credits.pop(), name, result.assisted,
                                     allow_unpictured=allow_unpictured)
    return None
