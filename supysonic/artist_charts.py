"""Read CN artist chart metadata in the background. Never fetch media URLs."""

from dataclasses import dataclass
from itertools import islice
import json
import logging
import re
from threading import Lock
import time
from typing import Dict, Mapping, Optional, Sequence, Tuple

import requests

from .album_discovery_candidates import _recording_ids
from .album_discovery_catalog import (
    AppleMusicCatalog, CATALOG_PREFIX, CatalogError, catalog_identifier,
    normalize_isrc, normalize_music_name,
)
from .album_discovery_credits import _simplified
from .album_discovery_public_catalog import (
    PublicAppleMusicCatalog, _descriptor, _identity, _items, _object, _text,
)
from .album_discovery_settings import load_album_discovery_apple_token
from .cache import Cache, CacheMiss
from .db import Artist, Track
from .lastfm import LastFm
from .TaskManger import get_task_manager

logger = logging.getLogger(__name__)
_DAYS = {"essentials": 30, "apple": 7, "lastfm": 7}
_MATCH_VERSION = 2
_submit_lock = Lock()


def normalized(value: str) -> str:
    return normalize_music_name(_simplified(value))


@dataclass(frozen=True)
class Hit:
    title: str
    duration_ms: int = 0
    album: str = ""
    song_id: Optional[str] = None
    isrc: Optional[str] = None


def _resolve_artist(catalog: Optional[AppleMusicCatalog], name: str) -> str:
    if catalog:
        response = catalog._get(CATALOG_PREFIX + "search", types="artists", term=name, limit=10)
        artists = _object(_object(_object(response).get("results")).get("artists"))
        rows = [(row.get("id"), _object(row.get("attributes")).get("name"))
                for row in _items(artists.get("data")) if isinstance(row, dict)]
    else:
        with requests.get(
            "https://itunes.apple.com/search",
            params={"term": name, "country": "cn", "entity": "musicArtist", "limit": 10},
            timeout=5, allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise CatalogError("Artist lookup unavailable")
            rows = [(str(row.get("artistId")), row.get("artistName"))
                    for row in _items(_object(response.json()).get("results")) if isinstance(row, dict)]
    ids = {identifier for identifier, label in rows
           if catalog_identifier(identifier) and normalized(_text(label)) == normalized(name)}
    if len(ids) != 1:
        raise CatalogError("Artist was missing or ambiguous")
    return ids.pop()


def _is_essentials(title: str, name: str) -> bool:
    title = normalized(title).replace(" ", "")
    artist = normalized(name).replace(" ", "")
    return title in {artist + suffix for suffix in ("代表作", "必听精选", "essentials")}


def _api_hits(catalog: AppleMusicCatalog, artist_id: str, name: str, source: str) -> list[Hit]:
    base = CATALOG_PREFIX + "artists/" + artist_id + "/view/"
    if source == "essentials":
        featured = catalog._get(base + "featured-playlists")
        for item in _items(_object(featured).get("data")):
            attrs = _object(_object(item).get("attributes"))
            identifier = _text(_object(item).get("id"))
            if (attrs.get("playlistType") == "editorial"
                    and re.fullmatch(r"pl\.[a-zA-Z0-9_-]{1,96}", identifier)
                    and _is_essentials(_text(attrs.get("name")), name)):
                path = CATALOG_PREFIX + "playlists/" + identifier + "/tracks"
                break
        else:
            return []
    else:
        path = base + "top-songs"
    payload = catalog._get(path)
    if not payload:
        return []
    hits = []
    for row in islice(catalog._pages(payload, path, max_pages=5), 60):
        attrs = _object(row.get("attributes"))
        identifier = catalog_identifier(row.get("id"))
        title = _text(attrs.get("name"))
        if identifier and title and row.get("type") == "songs":
            hits.append(Hit(title, int(attrs.get("durationInMillis") or 0),
                            _text(attrs.get("albumName")), identifier, normalize_isrc(attrs.get("isrc"))))
    return hits


def _link_title(row: dict, field: str) -> str:
    links = _items(row.get(field))
    return _text(_object(links[0]).get("title")) if links else ""


def _public_hits(catalog: PublicAppleMusicCatalog, artist_id: str, name: str, source: str) -> list[Hit]:
    if source == "essentials":
        page = catalog._page("artist", artist_id)
        cards = (row for section in (page.sections if page else ()) if ".ArtistPlaylists-" in section
                 for row in page.rows(section))
        for card in cards:
            card = _object(card)
            url = _object(card.get("contentDescriptor")).get("url")
            identifier = _identity(url, "playlist")
            if not identifier or not _is_essentials(_link_title(card, "titleLinks"), name):
                continue
            playlist = catalog._page("playlist", identifier, canonical_url=url)
            headers = playlist.rows("playlist-detail-header-section - " + identifier) if playlist else []
            header = _object(headers[0]) if headers else {}
            if (_is_essentials(_text(header.get("title")), name)
                    and _link_title(header, "subtitleLinks").startswith("Apple Music")):
                rows = playlist.rows("track-list - " + identifier)
                break
        else:
            return []
    else:
        rows = catalog._top_rows(artist_id)
    hits = []
    for row in rows[:60]:
        row = _object(row)
        identifier = _descriptor(row, "song")
        title = _text(row.get("title"))
        if identifier and title and not row.get("isDisabled"):
            album = (_link_title(row, "tertiaryLinks") if source == "essentials"
                     else _link_title(row, "subtitleLinks").partition("·")[0].strip())
            hits.append(Hit(title, int(row.get("duration") or 0), album, identifier))
    return hits


def _lastfm_hits(client: LastFm, name: str) -> list[Hit]:
    result = client.get_top_tracks(name, limit=50)
    rows = _items(_object(_object(result).get("toptracks")).get("track"))
    return [Hit(_text(row["name"])) for row in rows[:50] if isinstance(row, dict)
            and _text(row.get("name"))
            and normalized(_text(_object(row.get("artist")).get("name")) or name) == normalized(name)]


# The edition may appear only on the album. "Live for Today" is a studio
# album, so a bare occurrence of the word "live" is not enough.
_ALTERNATE_EDITION = re.compile(
    r"演唱会|现场|翻唱|伴奏|混音版|不插电|重制版|"
    r"\b(?:cover|remix|acoustic|unplugged|instrumental|karaoke|demo|remaster(?:ed)?)\b|"
    r"\blive\b(?=\s*(?:$|\)|\]|(?:at|in|from|version|\d{4})\b))"
)
_ALBUM_FORMATTING = str.maketrans({
    " ": None, "\u200b": None, "’": "'", "‘": "'", "–": "-", "—": "-", "‐": "-",
})


def _matches_release(hit: Hit, track: Track) -> bool:
    delta = abs(hit.duration_ms - track.duration * 1000)
    if hit.duration_ms and delta > 3000:
        return False
    if not hit.album:
        return True
    chart = normalized(hit.album)
    local = normalized(track.album.name)
    if chart == local:
        return True
    if not hit.duration_ms:
        return False
    # Only relax typography on the album, and only with duration evidence.
    if chart.translate(_ALBUM_FORMATTING) == local.translate(_ALBUM_FORMATTING):
        return True
    # Compilations may reuse a recording. A similar length does not prove
    # that a different edition also contains the same performance.
    return delta <= 1000 and not (_ALTERNATE_EDITION.search(chart) or _ALTERNATE_EDITION.search(local))


def _match(hits: Sequence[Hit], tracks: Sequence[Track], tags: dict) -> Dict[str, float]:
    """Match only among credited local tracks. Never override conflicting recording IDs by title."""
    by_id = {hit.song_id: rank for rank, hit in reversed(list(enumerate(hits))) if hit.song_id}
    by_isrc = {hit.isrc: rank for rank, hit in reversed(list(enumerate(hits))) if hit.isrc}
    titles = {}
    for rank, hit in enumerate(hits):
        titles.setdefault(normalized(hit.title), []).append((rank, hit))
    result = {}
    for track in tracks:
        song_id = isrc = None
        if by_id or by_isrc:
            if track.id not in tags:
                tags[track.id] = _recording_ids(track.path)
            song_id, isrc = tags[track.id]
        rank = by_isrc.get(isrc)
        if rank is None and song_id in by_id:
            index = by_id[song_id]
            if not isrc or not hits[index].isrc:
                rank = index
        if rank is None:
            for index, hit in titles.get(normalized(track.title), ()):
                if isrc and hit.isrc and isrc != hit.isrc:
                    continue
                if _matches_release(hit, track):
                    rank = index
                    break
        if rank is not None:
            result[str(track.id)] = 1 / (1 + rank / 10)
    return result


def _refresh(cache: Cache, key: str, saved: dict, sources: Sequence[str], name: str,
             tracks: Sequence[Track], config: Mapping, lastfm: LastFm) -> None:
    catalog = None
    artist_id = None
    tags = {}
    if any(source != "lastfm" for source in sources):
        try:
            token = load_album_discovery_apple_token(config)
            catalog = AppleMusicCatalog(token) if token else None
            artist_id = _resolve_artist(catalog, name)
            catalog = catalog or PublicAppleMusicCatalog()
        except (CatalogError, requests.RequestException, ValueError) as error:
            logger.info("artist_chart lookup_failed type=%s", type(error).__name__)
    updated = dict(saved)
    for source in sources:
        entry = dict(saved.get(source, {}))
        try:
            if source == "lastfm":
                hits = _lastfm_hits(lastfm, name)
            elif not artist_id:
                hits = []
            elif isinstance(catalog, AppleMusicCatalog):
                hits = _api_hits(catalog, artist_id, name, source)
            else:
                hits = _public_hits(catalog, artist_id, name, source)
            if hits:
                entry = {"scores": _match(hits, tracks, tags), "saved": time.time()}
                logger.info("artist_chart source=%s hits=%d matched=%d",
                            source, len(hits), len(entry["scores"]))
        except (CatalogError, requests.RequestException, ValueError, TypeError) as error:
            logger.info("artist_chart source=%s unavailable type=%s", source, type(error).__name__)
        entry["matcher"] = _MATCH_VERSION
        entry["attempt"] = time.time()
        updated[source] = entry
    cache.set(key, json.dumps(updated).encode())


def artist_charts(cache: Cache, config: Mapping, artist: Artist,
                  tracks: Sequence[Track]) -> Tuple[dict, bool]:
    """Share public evidence across accounts. User scores never enter this cache."""
    key = "artist-charts-cn-" + artist.id.hex
    lastfm = LastFm(config["LASTFM"], None)
    with _submit_lock:
        try:
            saved = json.loads(cache.get_value(key))
        except (CacheMiss, OSError, ValueError):
            saved = {}
        # Old entries contain only scores, not the original chart. Serve them
        # until refresh succeeds, without waiting for their old 7/30-day TTL.
        for entry in saved.values():
            if entry.get("matcher") != _MATCH_VERSION:
                entry.pop("saved", None)
                entry.pop("attempt", None)
        now = time.time()
        pending = [source for source, days in _DAYS.items()
                   if (source != "lastfm" or lastfm.get_enabled())
                   and now - saved.get(source, {}).get("saved", 0) >= days * 86400
                   and now - saved.get(source, {}).get("attempt", 0) >= 3600]
        if pending:
            manager = get_task_manager()
            task = manager.get_task_result(key) or {}
            if task.get("status") != "pending":
                manager.submit_task(key, _refresh, cache, key, saved, pending,
                                    artist.name, tracks, config, lastfm)
    return {source: data.get("scores", {}) for source, data in saved.items()}, bool(pending)
