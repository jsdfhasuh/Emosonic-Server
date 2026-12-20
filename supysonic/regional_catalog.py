"""Read-only Turkish catalog for regional listening previews."""
import json
import time
from collections import Counter, defaultdict
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import requests

from .album_discovery_catalog import catalog_identifier, normalize_isrc
from .album_discovery_public_catalog import _PageData, _descriptor, _text
from .regional_preview import SEEDS, norm


def _song(row: dict) -> Optional[dict]:
    if row.get("country") != "TUR" or row.get("kind") != "song":
        return None
    album_id = catalog_identifier(str(row.get("collectionId")))
    track_id = catalog_identifier(str(row.get("trackId")))
    url = urlsplit(_text(row.get("collectionViewUrl")))
    if (not album_id or not track_id or url.scheme != "https" or url.netloc != "music.apple.com"
            or not url.path.startswith("/tr/album/") or url.path.rstrip("/").split("/")[-1] != album_id):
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


def collect_catalog(listens: dict, bili: dict) -> dict:
    """Query once per artist, then resolve missing named Bilibili works by title."""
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
        territory = "cn" if names_only else "tr"
        if territory in blocked:
            stats[territory + "_skipped"] += 1
            return []
        endpoint = "https://music.apple.com/cn/search" if names_only else "https://itunes.apple.com/search"
        params = {"term": term}
        if not names_only:
            params.update(country="tr", entity="song", media="music", limit="100")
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
                return [song for row in raw if isinstance(row, dict) and (song := _song(row))]
        except (requests.RequestException, KeyError, AttributeError, ValueError, IndexError, TypeError):
            stats[territory + "_errors"] += 1
            return []

    known_titles = {}
    for name in artists.values():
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
    for term in missing.values():
        for row in search(term):
            songs.setdefault(row["track_id"], row)
    if listens.get("style_queries"):
        from .style_search import match_style_queries
        stats["fine_style_matches"] = match_style_queries(listens["style_queries"], search, songs)
    tr_names = {(row["artist_id"], row["artist"]) for row in songs.values() if row["artist_id"]}
    ids = {key for key, _ in tr_names}
    tr_names.update((key, name) for key, name in aliases if key in ids)
    stats["tr_songs"] = len(songs)
    return {
        "tr": list(songs.values()), "stats": dict(stats),
        "artist_names": [{"artist_id": key, "artist": name} for key, name in sorted(tr_names)],
    }


def verify_releases(selected: List[dict], songs: List[dict]) -> None:
    """Confirm track IDs in TR, allowing localized titles to differ across responses."""
    releases = {item["album_id"]: item for item in selected}
    tracks = defaultdict(set)
    videos = defaultdict(set)
    for song in songs:
        if song["album_id"] in releases:
            tracks[song["album_id"]].add(song["track_id"])
    ids = list(releases)
    for offset in range(0, len(ids), 8):
        batch = ids[offset:offset + 8]
        time.sleep(3.1)
        try:
            with requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": ",".join(batch), "country": "tr", "entity": "song", "limit": 200},
                timeout=(5, 12), allow_redirects=False, auth=lambda request: request,
            ) as response:
                if response.status_code == 429:
                    break
                if response.status_code != 200:
                    continue
                for row in response.json()["results"]:
                    key = str(row.get("collectionId"))
                    if key not in batch or row.get("country") != "TUR":
                        continue
                    if row.get("wrapperType") == "collection":
                        if _text(row.get("artistName")):
                            releases[key]["album_artist"] = _text(row["artistName"])
                        if type(row.get("trackCount")) is int and row["trackCount"] > 0:
                            releases[key]["track_count"] = row["trackCount"]
                    elif row.get("kind") in ("song", "music-video"):
                        track_id = catalog_identifier(str(row.get("trackId")))
                        if track_id:
                            index = tracks if row["kind"] == "song" else videos
                            index[key].add(track_id)
        except (requests.RequestException, KeyError, AttributeError, ValueError, TypeError):
            continue
    for key, item in releases.items():
        complete = len(tracks[key] | videos[key]) == item["track_count"] and item["track_id"] in tracks[key]
        if complete:
            item["track_count"] = len(tracks[key])
            item["video_count"] = len(videos[key])
        item["status"] = "complete" if complete else "partial"
