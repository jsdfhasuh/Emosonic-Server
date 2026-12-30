"""Read-only iTunes storefront metadata and complete regional release manifests."""
import json
import time
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

import requests

from .album_discovery_catalog import (
    CatalogAlbum, CatalogError, CatalogTrack, catalog_identifier, normalize_isrc,
    normalize_music_name, normalize_storefront_album_url,
)
from .album_discovery_public_catalog import _PageData, _descriptor, _text
from .album_discovery_storefront import validate_storefront
from .regional_preview import SEEDS, norm

_LOOKUP_LIMIT = 200
_LOOKUP_BATCH_SIZE = 8
_LOOKUP_FALLBACK_LIMIT = 8
_MAX_ARTIST_SEARCHES = SEEDS + 20
_MAX_EXTRA_SEARCHES = 20
_ITUNES_INTERVAL = 3.1


def _song(row: dict, storefront: str = "tr") -> Optional[dict]:
    if row.get("kind") != "song":
        return None
    album_id = catalog_identifier(str(row.get("collectionId")))
    track_id = catalog_identifier(str(row.get("trackId")))
    if not album_id or not track_id:
        return None
    try:
        normalize_storefront_album_url(row.get("collectionViewUrl"), album_id, storefront)
    except ValueError:
        return None
    artist = _text(row.get("artistName"))
    title = _text(row.get("trackName"))
    album = _text(row.get("collectionName"))
    duration = row.get("trackTimeMillis")
    count = row.get("trackCount")
    if (not artist or not album or not title or type(duration) is not int or duration <= 0
            or type(count) is not int or count < 1):
        return None
    year = _text(row.get("releaseDate"))[:4]
    return {
        "album_id": album_id, "track_id": track_id, "artist": artist,
        "artist_id": catalog_identifier(str(row.get("artistId"))) or "",
        "title": title, "album": album, "album_artist": _text(row.get("collectionArtistName")) or artist,
        "duration": duration / 1000, "track_count": count, "genre": _text(row.get("primaryGenreName")),
        "year": year if year.isascii() and year.isdigit() else "",
        "isrc": normalize_isrc(row.get("isrc")) or "",
    }


def _localized_names(html: str, term: str) -> List[tuple]:
    """Only artist credits cross the storefront boundary, never candidate releases."""
    parser = _PageData()
    parser.feed(html)
    model = json.loads(parser.documents["serialized-server-data"])["data"][0]["data"]
    url = urlsplit(model["canonicalURL"])
    if (url.scheme != "https" or url.netloc != "music.apple.com" or url.path != "/cn/search"
            or parse_qs(url.query).get("term") != [term]):
        raise ValueError("Unexpected artist search territory")
    names = []
    for section in model["sections"]:
        if section.get("id") != "bubble-section - artist":
            continue
        for row in section.get("items", []):
            artist_id = _descriptor(row, "artist")
            name = _text(row.get("title"))
            if artist_id and name:
                names.append((artist_id, name))
    return names


def collect_catalog(listens: dict, bili: dict, storefront: str = "tr") -> dict:
    """Query once per artist, then resolve missing named Bilibili works by title."""
    storefront = validate_storefront(storefront)
    artists = {}
    for row in listens["seeds"][:SEEDS] + bili["songs"] + bili["artists"]:
        for field in ("artist", "performer"):
            name = _text(row.get(field))
            if name and norm(name) not in ("", "unknown"):
                artists.setdefault(name.casefold(), name)

    songs = {}
    aliases = set()
    stats = Counter()
    last_request: Dict[str, float] = {}
    blocked = set()

    def search(term: str, *, names_only: bool = False) -> list:
        territory = "cn_alias" if names_only else storefront
        if territory in blocked:
            stats[territory + "_skipped"] += 1
            return []
        endpoint = "https://music.apple.com/cn/search" if names_only else "https://itunes.apple.com/search"
        params = {"term": term}
        if not names_only:
            params.update(country=storefront, entity="song", media="music", limit="100")
        delay = (0.5 if names_only else 3.1) - (time.monotonic() - last_request.get(territory, 0))
        if delay > 0:
            time.sleep(delay)
        last_request[territory] = time.monotonic()
        stats[territory + "_requests"] += 1
        try:
            with requests.get(endpoint, params=params, timeout=(5, 12), allow_redirects=False,
                              auth=lambda request: request) as response:
                if response.status_code == 429:
                    blocked.add(territory)
                    stats[territory + "_rate_limit"] += 1
                if response.status_code != 200:
                    raise ValueError("Unavailable catalog")
                if names_only:
                    return _localized_names(response.content.decode("utf-8"), term)
                raw = response.json()["results"]
                if not isinstance(raw, list):
                    raise ValueError("Unexpected catalog result")
                return [song for row in raw if isinstance(row, dict) and (song := _song(row, storefront))]
        except (requests.RequestException, KeyError, AttributeError, ValueError, IndexError, TypeError):
            stats[territory + "_errors"] += 1
            return []

    known_titles = {}
    for name in list(artists.values())[:_MAX_ARTIST_SEARCHES]:
        hits = search(name)
        known_titles[name.casefold()] = {norm(row["title"]) for row in hits}
        for row in hits:
            songs.setdefault(row["track_id"], row)
        if hits:
            aliases.update(search(name, names_only=True))
    missing = {}
    for work in bili["songs"]:
        artist = _text(work.get("artist"))
        title = _text(work.get("title"))
        if artist and title and norm(title) not in known_titles.get(artist.casefold(), set()):
            term = f"{artist} {title}"
            missing.setdefault(term.casefold(), term)
    for term in list(missing.values())[:_MAX_EXTRA_SEARCHES]:
        for row in search(term):
            songs.setdefault(row["track_id"], row)
    if listens.get("style_queries"):
        from .style_search import match_style_queries
        stats["fine_style_matches"] = match_style_queries(listens["style_queries"], search, songs)
    names = {(row["artist_id"], row["artist"]) for row in songs.values() if row["artist_id"]}
    ids = {key for key, _ in names}
    names.update((key, name) for key, name in aliases if key in ids)
    stats[storefront + "_songs"] = len(songs)
    return {
        storefront: list(songs.values()), "stats": dict(stats),
        "artist_names": [{"artist_id": key, "artist": name} for key, name in sorted(names)],
    }


class _Lookup:
    def __init__(self, storefront: str) -> None:
        self.storefront = validate_storefront(storefront)
        self.last_request = None

    def _results(self, endpoint: str, params: dict) -> list:
        if self.last_request is not None:
            delay = _ITUNES_INTERVAL - (time.monotonic() - self.last_request)
            if delay > 0:
                time.sleep(delay)
        self.last_request = time.monotonic()
        try:
            with requests.get(
                endpoint, params={**params, "country": self.storefront, "media": "music"},
                timeout=(5, 12), allow_redirects=False, auth=lambda request: request,
            ) as response:
                if response.status_code != 200:
                    raise CatalogError("Regional iTunes lookup unavailable")
                payload = response.json()
                rows = payload.get("results") if isinstance(payload, dict) else None
                if (not isinstance(rows, list) or payload.get("resultCount", len(rows)) != len(rows)
                        or any(not isinstance(row, dict) for row in rows)):
                    raise CatalogError("Invalid regional iTunes lookup response")
        except (requests.RequestException, ValueError):
            raise CatalogError("Regional iTunes lookup unavailable") from None
        return rows

    def search_albums(self, title: str) -> list:
        return self._results("https://itunes.apple.com/search",
                             {"term": title, "entity": "album", "limit": 10})

    def request(self, album_ids: Tuple[str, ...], entity: str = "song") -> Dict[str, list]:
        rows = self._results("https://itunes.apple.com/lookup",
                             {"id": ",".join(album_ids), "entity": entity, "limit": _LOOKUP_LIMIT})
        groups = defaultdict(list)
        for row in rows:
            key = str(row.get("collectionId"))
            if key not in album_ids:
                # A lookup by these collection IDs must not resolve another release.
                return {}
            groups[key].append(row)
        return groups

    def single(self, album_id: str) -> Optional[CatalogAlbum]:
        rows = self.request((album_id,)).get(album_id, [])
        release, may_contain_video = _manifest(rows, album_id, self.storefront)
        if release is not None or not may_contain_video:
            return release
        video_rows = self.request((album_id,), "musicVideo").get(album_id, [])
        headers = [row for row in video_rows if row.get("wrapperType") == "collection"]
        if headers and headers != [row for row in rows if row.get("wrapperType") == "collection"]:
            return None
        by_id = {str(row.get("trackId")): row for row in rows if row.get("wrapperType") == "track"}
        seen = set()
        extras = []
        for row in video_rows:
            if row.get("wrapperType") == "collection":
                continue
            key = str(row.get("trackId"))
            if key in seen:
                return None
            seen.add(key)
            if key in by_id:
                # Apple can repeat song rows in a musicVideo response.
                previous = by_id[key]
                if (row != previous
                        or (row.get("isStreamable") is False) != (previous.get("isStreamable") is False)):
                    return None
            elif row.get("kind") == "music-video":
                extras.append(row)
            else:
                return None
        return _manifest(rows + extras, album_id, self.storefront)[0]


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _video_url_matches(url: object, track_id: str, storefront: str) -> bool:
    if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.netloc.lower() != "music.apple.com":
        return False
    path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    parts = path.split("/")
    if len(parts) != 5 or parts[:3] != ["", storefront, "music-video"] or parts[4] != track_id:
        return False
    slug = unquote(parts[3])
    return (slug not in ("", ".", "..") and "/" not in slug and "\\" not in slug
            and not any(ord(char) < 32 or ord(char) == 127 for char in slug))


def _manifest(rows: list, album_id: str, storefront: str) -> Tuple[Optional[CatalogAlbum], bool]:
    """Interpret a lookup group. Only a coherent short manifest warrants a video lookup."""
    headers = [row for row in rows if row.get("wrapperType") == "collection"]
    if len(headers) != 1:
        return None, False
    header = headers[0]
    count = header.get("trackCount")
    title = _text(header.get("collectionName"))
    artist = _text(header.get("artistName"))
    if (header.get("collectionType", "Album") != "Album" or not _positive(count)
            or not title or not artist):
        return None, False
    try:
        url = normalize_storefront_album_url(header.get("collectionViewUrl"), album_id, storefront)
    except ValueError:
        return None, False
    ids, positions = set(), set()
    countries = {_text(header.get("country")).upper()} - {""}
    audio = []
    audio_album_titles = {}
    for row in rows:
        if row is header:
            continue
        kind = row.get("kind")
        if row.get("wrapperType") != "track" or kind not in ("song", "music-video"):
            return None, False
        track_id = catalog_identifier(str(row.get("trackId")))
        if not track_id:
            return None, False
        track_url = row.get("collectionViewUrl")
        if kind != "music-video" or not _video_url_matches(track_url, track_id, storefront):
            try:
                normalize_storefront_album_url(track_url, album_id, storefront)
            except ValueError:
                return None, False
        disc, number = row.get("discNumber"), row.get("trackNumber")
        # The video entity may omit audio disc/track fields. An audio row may not.
        position = None if kind == "music-video" and disc is None and number is None else (disc, number)
        country = _text(row.get("country")).upper()
        if country:
            countries.add(country)
        # Audio rows may report a disc or audio-only count. Only the header
        # gives the total number of items needed to prove completeness.
        if (track_id in ids or len(countries) > 1
                or (position is not None and (not _positive(disc) or not _positive(number)
                                              or number > count or position in positions))):
            return None, False
        ids.add(track_id)
        if position is not None:
            positions.add(position)
        if kind == "song" and row.get("isStreamable") is not False:
            try:
                audio.append(CatalogTrack.from_payload({
                    "song_id": track_id, "title": _text(row.get("trackName")),
                    "artist": _text(row.get("artistName")), "disc_number": disc,
                    "track_number": number, "duration_ms": row.get("trackTimeMillis"),
                    "isrc": normalize_isrc(row.get("isrc")),
                }))
            except ValueError:
                return None, False
            name = _text(row.get("collectionName"))
            audio_album_titles.setdefault(normalize_music_name(name), name)
    if len(ids) != count:
        return None, len(ids) < count
    if not audio:
        return None, False
    # The collection header and its song rows can use different display languages.
    track_album_title = ""
    if len(audio_album_titles) == 1 and normalize_music_name(title) not in audio_album_titles:
        track_album_title = next(iter(audio_album_titles.values()))
    return CatalogAlbum(
        album_id, title, artist, url,
        tuple(sorted(audio, key=lambda track: (track.disc_number, track.track_number))),
        release_date=_text(header.get("releaseDate"))[:10],
        is_compilation=norm(artist) in {"variousartists", "群星"},
        is_single=count == 1 or title.casefold().endswith(" - single"),
        track_album_title=track_album_title,
    ), False


def lookup_release(album_id: str, storefront: str) -> Optional[CatalogAlbum]:
    """Load the complete audio manifest for one verified storefront release."""
    lookup = _Lookup(storefront)
    if not catalog_identifier(album_id):
        return None
    return lookup.single(album_id)


def lookup_releases(album_ids: Iterable[str], storefront: str) -> Dict[str, CatalogAlbum]:
    """Resolve batched ranked IDs with a bounded single-release fallback."""
    lookup = _Lookup(storefront)
    ids = tuple(dict.fromkeys(key for key in album_ids if catalog_identifier(key)))
    releases = {}
    missing = []
    unavailable = None
    for offset in range(0, len(ids), _LOOKUP_BATCH_SIZE):
        batch = ids[offset:offset + _LOOKUP_BATCH_SIZE]
        try:
            if len(batch) == 1:
                release = lookup.single(batch[0])
                if release is not None:
                    releases[batch[0]] = release
                continue
            groups = lookup.request(batch)
        except CatalogError as exc:
            unavailable = exc
            break
        for key in batch:
            release, partial = _manifest(groups.get(key, []), key, storefront)
            if release is not None:
                releases[key] = release
            elif key not in groups or partial:
                missing.append(key)
    if unavailable is None:
        for key in missing[:_LOOKUP_FALLBACK_LIMIT]:
            try:
                release = lookup.single(key)
            except CatalogError as exc:
                unavailable = exc
                break
            if release is not None:
                releases[key] = release
    if unavailable is not None and not releases:
        raise unavailable
    return releases
