"""Read CN artist chart metadata in the background. Never fetch media URLs."""

from dataclasses import asdict, dataclass
import hashlib
from itertools import islice
import json
import logging
import re
from threading import Lock
import time
from typing import Dict, Mapping, Optional, Sequence, Tuple, Union

import requests
from peewee import JOIN, fn

from .album_discovery_candidates import _recording_ids
from .album_discovery_catalog import (
    AppleMusicCatalog, CATALOG_PREFIX, CatalogError, catalog_identifier,
    normalize_isrc, normalize_music_name,
)
from .album_discovery_credits import _simplified
from .album_discovery_public_catalog import (
    PublicAppleMusicCatalog, _artists, _descriptor, _identity, _items, _object, _text,
)
from .album_discovery_settings import load_album_discovery_apple_token
from .cache import Cache, CacheMiss
from .db import Artist, ArtistChart, Meta, Track, TrackArtist, connection_scope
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


def _resolve_artist(catalog: Union[AppleMusicCatalog, PublicAppleMusicCatalog], name: str,
                    tracks: Sequence[Track] = ()) -> str:
    if not isinstance(catalog, PublicAppleMusicCatalog):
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
    if len(ids) > 1 and len(tracks) >= 2:
        public = catalog if isinstance(catalog, PublicAppleMusicCatalog) else PublicAppleMusicCatalog()
        verified = _verified_artist(public, name, ids, tracks)
        if verified:
            return verified
    if len(ids) != 1:
        raise CatalogError("Artist was missing or ambiguous")
    return ids.pop()


def _verified_artist(public: PublicAppleMusicCatalog, name: str, ids: set[str],
                     tracks: Sequence[Track]) -> Optional[str]:
    # Search by artist name only. Never send local song titles or play history.
    page = public._page("search", name)
    local = {}
    for track in tracks:
        title = normalized(track.title)
        if title and track.duration and track.album.name:
            local.setdefault(title, []).append(track)
    credits = {}
    for row in page.rows("track-section - song") if page else ():
        title = normalized(_text(row.get("title")))
        if title not in local or not _descriptor(row, "song"):
            continue
        for credit in _artists(row.get("subtitleLinks")):
            if credit.artist_id in ids and normalized(credit.name) == normalized(name):
                credits.setdefault(credit.artist_id, set()).add(title)
    if len(credits) != 1:
        return None
    identifier, titles = next(iter(credits.items()))
    if len(titles) < 2:
        return None
    # Require two different credited songs on this artist's own chart, with
    # stricter evidence than the compilation fallback used for known artists.
    verified = set()
    for hit in _public_hits(public, identifier, name, "apple"):
        title = normalized(hit.title)
        if title in titles and hit.album and hit.duration_ms and any(
            normalized(track.album.name) == normalized(hit.album)
            and abs(track.duration * 1000 - hit.duration_ms) <= 3000
            for track in local[title]
        ):
            verified.add(title)
    return identifier if len(verified) >= 2 else None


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


class _LastFmUnavailable(Exception):
    """The configured account cannot read charts for any artist."""


def _lastfm_hits(client: LastFm, name: str) -> list[Hit]:
    result = client.get_top_tracks(name, limit=50)
    if str(_object(result).get("error")) == "33":
        raise _LastFmUnavailable()
    rows = _items(_object(_object(result).get("toptracks")).get("track"))
    return [Hit(_text(row["name"])) for row in rows[:50] if isinstance(row, dict)
            and _text(row.get("name"))
            and normalized(_text(_object(row.get("artist")).get("name")) or name) == normalized(name)]


# The edition may appear only on the album. "Live for Today" is a studio
# album, so a bare occurrence of the word "live" is not enough.
_LIVE_EDITION = re.compile(
    r"演唱会|现场|演唱會|現場|(?:^|[^a-z0-9])live(?=\s*(?:$|\)|\]|版|(?:at|in|from|version|\d{4})\b))"
    r"|[(\[][^)\]]*\blive\b"
)
_ALTERNATE_EDITION = re.compile(
    r"翻唱|伴奏|混音版|不插电|重制版|"
    r"\b(?:cover|remix|acoustic|unplugged|instrumental|karaoke|demo|remaster(?:ed)?)\b"
)
_ALBUM_FORMATTING = str.maketrans({
    " ": None, "\u200b": None, "’": "'", "‘": "'", "–": "-", "—": "-", "‐": "-",
})


def is_live_recording(title: str, album: str) -> bool:
    return bool(_LIVE_EDITION.search(title) or _LIVE_EDITION.search(album))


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
    return delta <= 1000 and not (is_live_recording(chart, local)
                                 or _ALTERNATE_EDITION.search(chart) or _ALTERNATE_EDITION.search(local))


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


_LASTFM_RETRY = "artist_chart_lastfm_retry"
_LEASE_SECONDS = 900


def _section(config: object, name: str) -> Mapping:
    return config.get(name, {}) if isinstance(config, Mapping) else getattr(config, name, {})


def _library_key(tracks: Sequence[Track]) -> str:
    # artist_tracks orders by stable ID. A tag edit or replacement invalidates
    # only the local matches, never the external catalog's freshness.
    digest = hashlib.sha256()
    for track in tracks:
        digest.update(json.dumps((str(track.id), track.title, track.album.name,
                                  track.duration, track.last_modification)).encode())
    return digest.hexdigest()


def _read_chart(row: Optional[ArtistChart], name: str, cache: Optional[Cache], key: str) -> dict:
    if row and row.artist_name and row.artist_name != name:
        return {}
    try:
        if row and row.artist_name:
            saved = json.loads(row.payload)
        elif cache is not None:
            saved = json.loads(cache.get_value(key))
        else:
            return {}
    except (CacheMiss, OSError, ValueError):
        return {}
    # The old web cache had per-track scores only. Keep those available during
    # the first catalog fetch, including when the upstream service is offline.
    for source, entry in saved.items():
        if entry.get("matcher") != _MATCH_VERSION or (not entry.get("hits") and entry.get("saved")):
            saved[source] = {"scores": entry.get("scores", {})}
    return saved


def _due(entry: dict, source: str) -> int:
    saved = int(entry.get("saved", 0))
    return max(saved + _DAYS[source] * 86400 if saved else 0, entry.get("retry", 0))


def _sources(config: object) -> list[str]:
    sources = ["essentials", "apple"]
    if LastFm(_section(config, "LASTFM"), None).get_enabled():
        sources.append("lastfm")
    return sources


def _needs_refresh(saved: dict, sources: Sequence[str], library: str, stamp: int) -> bool:
    return any(_due(saved.get(s, {}), s) <= stamp or (
        saved.get(s, {}).get("hits") and saved[s].get("library") != library
    ) for s in sources)


def _refresh_sources(config: object, name: str, tracks: Sequence[Track], saved: dict,
                     sources: Sequence[str], library: str, stamp: int) -> None:
    due = [s for s in sources if _due(saved.get(s, {}), s) <= stamp]
    catalog = artist_id = None
    if "essentials" in due or "apple" in due:
        try:
            token = load_album_discovery_apple_token(config)
            catalog = AppleMusicCatalog(token) if token else PublicAppleMusicCatalog()
            artist_id = _resolve_artist(catalog, name, tracks)
        except (CatalogError, requests.RequestException, ValueError) as error:
            logger.info("artist_chart lookup_failed type=%s", type(error).__name__)

    tags = {}
    for source in sources:
        entry = saved.setdefault(source, {})
        if source in due:
            hits = []
            retry = 0
            try:
                if source == "lastfm":
                    # Subscription errors are account-wide. Do not repeat a
                    # denied request once for every artist in the library.
                    with connection_scope():
                        blocked = Meta.get_or_none(Meta.key == _LASTFM_RETRY)
                        retry = int(blocked.value) if blocked else 0
                    if retry <= stamp:
                        client = LastFm(_section(config, "LASTFM"), None)
                        try:
                            hits = _lastfm_hits(client, name)
                        except _LastFmUnavailable:
                            retry = stamp + 86400
                            with connection_scope():
                                flag, _ = Meta.get_or_create(key=_LASTFM_RETRY, defaults={"value": str(retry)})
                                flag.value = str(retry)
                                flag.save()
                elif artist_id:
                    query = _api_hits if isinstance(catalog, AppleMusicCatalog) else _public_hits
                    hits = query(catalog, artist_id, name, source)
                    if not hits:
                        retry = stamp + 86400
            except (CatalogError, requests.RequestException, ValueError, TypeError) as error:
                logger.info("artist_chart source=%s unavailable type=%s", source, type(error).__name__)
            if hits:
                entry = saved[source] = {"hits": [asdict(h) for h in hits], "saved": stamp}
            else:
                failures = min(6, entry.get("failures", 0) + 1)
                entry.update(failures=failures, retry=max(retry, stamp + min(24, 2 ** (failures - 1)) * 3600))
            entry["matcher"] = _MATCH_VERSION

        if entry.get("hits") and entry.get("library") != library:
            hits = [Hit(**h) for h in entry["hits"]]
            entry.update(scores=_match(hits, tracks, tags), library=library)
            logger.info("artist_chart source=%s hits=%d matched=%d", source, len(hits), len(entry["scores"]))


def _refresh(artist: Artist, tracks: Sequence[Track], config: object, previous: dict) -> str:
    stamp = int(time.time())
    lease = stamp + _LEASE_SECONDS
    with connection_scope():
        ArtistChart.get_or_create(artist=artist.id)
        # Claim the artist across both the daemon and all web workers.
        claimed = (ArtistChart.update(lease_until=lease)
                   .where((ArtistChart.artist == artist.id) & (ArtistChart.lease_until <= stamp))
                   .execute())
        if not claimed:
            return "busy"
        row = ArtistChart.get_by_id(artist.id)
    try:
        saved = _read_chart(row, artist.name, None, "") if row.artist_name else previous
        sources = _sources(config)
        library = _library_key(tracks)
        _refresh_sources(config, artist.name, tracks, saved, sources, library, stamp)
        due = min(_due(saved[s], s) for s in sources)
        with connection_scope():
            updated = (ArtistChart.update(artist_name=artist.name, payload=json.dumps(saved, ensure_ascii=False),
                                          track_count=len(tracks), next_refresh=due, lease_until=0)
                       .where((ArtistChart.artist == artist.id) & (ArtistChart.lease_until == lease))
                       .execute())
        return "updated" if updated else "superseded"
    except Exception:
        with connection_scope():
            (ArtistChart.update(lease_until=stamp + 3600)
             .where((ArtistChart.artist == artist.id) & (ArtistChart.lease_until == lease)).execute())
        raise


def artist_charts(cache: Cache, config: Mapping, artist: Artist,
                  tracks: Sequence[Track]) -> Tuple[dict, bool]:
    """Share public evidence across accounts. User scores never enter this cache."""
    key = "artist-charts-cn-" + artist.id.hex
    row = ArtistChart.get_or_none(ArtistChart.artist == artist.id)
    saved = _read_chart(row, artist.name, cache, key)
    stamp = int(time.time())
    sources = _sources(config)
    pending = _needs_refresh(saved, sources, _library_key(tracks), stamp)
    if pending and row and row.lease_until > stamp:
        # A longer delay marks an interrupted refresh with an error cooldown.
        pending = row.lease_until <= stamp + _LEASE_SECONDS
    elif pending:
        with _submit_lock:
            manager = get_task_manager()
            task = manager.get_task_result(key) or {}
            if task.get("status") != "pending":
                manager.submit_task(key, _refresh, artist, tracks, config, saved)
    return {s: saved[s].get("scores", {}) for s in sources if s in saved}, pending


def _next_artist(stamp: int) -> Optional[Artist]:
    # Include credited collaborators and fold aliases into the same canonical
    # artist as the browse API. Only return one row, without loading chart JSON.
    credits = (Track.select(Track.artist.alias("aid"), Track.id.alias("tid")) |
               TrackArtist.select(TrackArtist.artist_id, TrackArtist.track_id)).alias("credits")
    owner = fn.COALESCE(Artist.real_artist, Artist.id)
    usage = (Artist.select(owner.alias("aid"), fn.COUNT(Track.id.distinct()).alias("total"),
                           fn.SUM(Track.play_count).alias("plays"))
             .join(credits, on=(Artist.id == credits.c.aid))
             .join(Track, on=(Track.id == credits.c.tid))
             .group_by(owner).alias("usage"))
    return (Artist.select(Artist.id, Artist.name)
            .join(usage, on=(Artist.id == usage.c.aid))
            .join_from(Artist, ArtistChart, JOIN.LEFT_OUTER, on=(ArtistChart.artist == Artist.id))
            .where(ArtistChart.artist.is_null() | (
                (ArtistChart.lease_until <= stamp) &
                ((ArtistChart.next_refresh <= stamp) | (ArtistChart.track_count != usage.c.total)
                 | (ArtistChart.artist_name != Artist.name))))
            .order_by(fn.COALESCE(ArtistChart.next_refresh, 0), usage.c.plays.desc(),
                      usage.c.total.desc(), Artist.id)
            .first())


def prewarm_artist_chart(config: object) -> dict:
    from .artist_recommendations import artist_tracks

    with connection_scope():
        artist = _next_artist(int(time.time()))
        if artist is None:
            return {"status": "idle"}
        tracks = artist_tracks(artist)
    return {"status": _refresh(artist, tracks, config, {}), "tracks": len(tracks)}
