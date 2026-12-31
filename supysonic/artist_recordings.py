"""Recover artist identities from a verified track on a compilation or artist page."""

from __future__ import annotations

from functools import lru_cache
import re
from threading import Lock
import time
from urllib.parse import parse_qs, urlsplit

from .album_discovery_catalog import CatalogAlbum, CatalogArtist, catalog_identifier
from .album_discovery_public_catalog import (
    PublicAppleMusicCatalog, _artists, _descriptor, _identity, _items, _object, _text,
)
from .apple_metadata import (
    Match, NameCheck, _aligned, _artist_image, _artwork, _edition, _name, _song_id, _track_name,
)
from .artist_charts import _link_title, normalized
from .db import Artist, Track
from .regional_catalog import _Lookup, _manifest, _song


_LOOKUP = _Lookup("us")
_LOOKUP_LOCK = Lock()
_SOUNDTRACK = re.compile(r"\b(?:soundtrack|music from the original tv series)\b", re.I)
_FEATURE = re.compile(r"\s*[\[(](?:feat\.?|ft\.?|featuring|with)\s+([^()\[\]]+)[\])]$", re.I)
_SOURCE = re.compile(r'\s*\(from (?:the (?:series|film|movie) |["“])[^()]*\)$', re.I)


def _title(value: str) -> str:
    # Keep version labels such as Live, Remix and Acoustic in the comparison.
    value = _track_name(value).replace("’", "'").replace("′", "'")
    return _FEATURE.sub("", _SOURCE.sub("", value)).strip()


def _same_title(local: str, remote: str) -> bool:
    if not _title(local) or _title(local) != _title(remote) or _edition(local) != _edition(remote):
        return False
    a, b = _FEATURE.search(normalized(local)), _FEATURE.search(normalized(remote))
    return not (a and b and a[1] != b[1])


def _recording(row: dict) -> tuple[str, str] | None:
    song = _descriptor(row, "song")
    album = _identity(_object(row.get("contentDescriptor")).get("url"), "album")
    play = _object(row.get("playAction"))
    if (not song or not album or row.get("isDisabled") or row.get("isPrerelease")
            or play.get("$kind") != "playAction"
            or [_descriptor(item, "song") for item in _items(play.get("items"))] != [song]):
        return None
    return song, album


def _duration(track: Track, row: dict, tolerance: int = 2000) -> bool:
    length = row.get("duration")
    return bool(track.duration and type(length) is int and length > 0
                and abs(track.duration * 1000 - length) <= tolerance)


def _detail_credits(catalog: PublicAppleMusicCatalog, song: str, album: str, title: str) -> tuple:
    page, detail = catalog._song_detail(song)
    audio = _object(page.schema.get("audio")) if page else {}
    if (_identity(audio.get("url"), "song") != song
            or _identity(_object(audio.get("inAlbum")).get("url"), "album") != album
            or _track_name(_text(detail.get("title"))) != _track_name(title)):
        return ()
    return _artists(detail.get("artistLinks"))


def _top_rows(catalog: PublicAppleMusicCatalog, identifier: str):
    page = catalog._page("artist", identifier)
    for key in page.sections if page else ():
        if ".TopSongs-" in key:
            for item in page.rows(key):
                row = _object(item)
                yield from (_object(x) for x in _items(row.get("tracks"))) if "tracks" in row else (row,)


def _on_profile(catalog: PublicAppleMusicCatalog, artist: Artist, candidate: CatalogArtist,
                samples: list[Track], check: NameCheck | None = None) -> Track | None:
    for row in _top_rows(catalog, candidate.artist_id):
        title = _text(row.get("title"))
        for track in samples:
            if not _duration(track, row) or not _same_title(track.title, title):
                continue
            ids = _recording(row)
            if not ids or (expected := _song_id(track)) and expected != ids[0]:
                continue
            credits = _detail_credits(catalog, *ids, title)
            linked = any(c.artist_id == candidate.artist_id and normalized(c.name) == normalized(candidate.name)
                         for c in credits)
            if track.artist_id == artist.id:
                if linked:
                    return track
                continue
            # The primary artist may be the only link on a featured recording.
            # Require their credit, the guest's own chart and an explicit guest credit.
            feature = _FEATURE.search(normalized(title))
            featured = feature and normalized(candidate.name) in re.split(r"\s*(?:,|&|、)\s*", feature[1])
            if not linked and not featured:
                continue
            if (check and not credits and featured and catalog._page("song", ids[0]) is None
                    and _regional_feature(track, candidate, ids, title)):
                return track
            hosts = [c for c in credits if c.artist_id != candidate.artist_id]
            if any(normalized(c.name) == normalized(track.artist.name) for c in hosts):
                return track
            # Only ask about a translation of the sole other credited performer.
            # The guest is already identified by this profile and recording.
            if (check and len(hosts) == 1 and normalized(artist.name) == normalized(candidate.name)
                    and normalized(track.artist.name) != normalized(candidate.name)
                    and (normalized(track.artist.name) in _host_names(hosts[0].artist_id, int(time.time() // 86400))
                         or check({"kind": "artist", "names": [track.artist.name, hosts[0].name],
                                   "recording": track.title, "guest": candidate.name}))):
                return track
    return None


def _candidates(catalog: PublicAppleMusicCatalog, artist: Artist, aliases: list[str]) -> dict[str, CatalogArtist]:
    names = {normalized(n) for n in [artist.name, *aliases]}
    candidates = {}
    for term in [artist.name, *aliases[:1]]:
        page = catalog._page("search", term)
        for row in page.rows("bubble-section - artist") if page else ():
            identifier = _descriptor(row, "artist")
            label = _text(row.get("title"))
            if identifier and normalized(label) in names:
                candidates[identifier] = CatalogArtist(identifier, label)
        if candidates:
            break
    return candidates


def _profiles(catalog: PublicAppleMusicCatalog, artist: Artist, samples: list[Track],
              aliases: list[str], check: NameCheck | None = None) -> dict[str, tuple[CatalogArtist, Track]]:
    candidates = _candidates(catalog, artist, aliases)
    if not candidates or len(candidates) > 4:
        return {}
    hits = {}
    for identifier, candidate in candidates.items():
        if track := _on_profile(catalog, artist, candidate, samples, check):
            hits[identifier] = candidate, track
    return hits


def _vocal_credit(catalog: PublicAppleMusicCatalog, artist: Artist, song: str, album: str,
                  title: str, aliases: list[str]) -> CatalogArtist | None:
    """Artist links stop at ten on some ensemble recordings. Check the vocal credits."""
    page, detail = catalog._song_detail(song)
    audio = _object(page.schema.get("audio")) if page else {}
    if (_identity(audio.get("url"), "song") != song
            or _identity(_object(audio.get("inAlbum")).get("url"), "album") != album
            or _track_name(_text(detail.get("title"))) != _track_name(title)):
        return None
    names = {normalized(n) for n in [artist.name, *aliases]}
    vocalists = [r for r in page.rows("performer") if isinstance(r, dict)
                 and normalized(_text(r.get("name"))) in names
                 and {"声乐", "主唱", "Vocals", "Lead Vocals"}.intersection(_items(r.get("roleNames")))]
    if len(vocalists) != 1:
        return None
    vocalist = vocalists[0]
    path = urlsplit(_artwork(vocalist)).path.rsplit("/", 1)[0]
    if not re.match(r"^/image/thumb/(?:AMCArtistImages|Features)\d*/v4/", path):
        return None
    matches = []
    for candidate in list(_candidates(catalog, artist, aliases).values())[:4]:
        if normalized(candidate.name) != normalized(vocalist["name"]):
            continue
        image = _artist_image(catalog, candidate.artist_id, candidate.name, True)
        if image and urlsplit(image.artwork).path.rsplit("/", 1)[0] == path:
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def _release_ids(catalog: PublicAppleMusicCatalog, track: Track, track_count: int):
    # Search the soundtrack itself, then its recording. Some localized album
    # names only appear when searching for a song.
    page = catalog._page("search", track.album.name)
    translated = None
    for row in page.rows("square-section - album") if page else ():
        identifier = _descriptor(row, "album")
        if not identifier:
            continue
        title = _link_title(row, "titleLinks") or _text(row.get("title"))
        if title and _name(title) == _name(track.album.name):
            yield identifier
        elif track_count >= 3 and row.get("trackCount") == track_count and not translated:
            translated = identifier
    if translated:
        yield translated
    # A drama subtitle or broadcaster suffix can hide the entire soundtrack.
    if track_count >= 8:
        term = re.split(r":\s+|\s+\([^()]+\)\s+OST$|\s+OST$", track.album.name, maxsplit=1, flags=re.I)[0].strip()
        if term and term != track.album.name:
            page = catalog._page("search", term)
            for row in page.rows("square-section - album") if page else ():
                title = _link_title(row, "titleLinks") or _text(row.get("title"))
                if (row.get("trackCount") == track_count and _SOUNDTRACK.search(title)
                        and (identifier := _descriptor(row, "album"))):
                    yield identifier
    page = catalog._page("search", f"{_title(track.title)} {track.artist.name}")
    for row in page.rows("track-section - song") if page else ():
        if _descriptor(row, "song") and _same_title(track.title, _text(row.get("title"))):
            if identifier := _identity(_object(row.get("contentDescriptor")).get("url"), "album"):
                yield identifier


def _aligned_soundtrack(title: str, local: list[Track], slots: dict) -> bool:
    """Require the entire sequence and most titles before accepting translated song names."""
    positions = {(t.disc or 1, t.number) for t in local}
    if (not _SOUNDTRACK.search(title) or len(local) < 8 or len(positions) != len(local)
            or positions != slots.keys()):
        return False
    matches = 0
    for track in local:
        row = slots[track.disc or 1, track.number]
        other = _text(row.get("title"))
        if (not other or not track.title or not _duration(track, row)
                or _edition(track.title) != _edition(other)):
            return False
        if _same_title(track.title, other):
            matches += 1
    return matches * 4 >= len(local) * 3


def _release_credit(catalog: PublicAppleMusicCatalog, identifier: str, artist: Artist,
                    track: Track, local: list[Track], aliases: list[str]) -> CatalogArtist | None:
    page = catalog._page("album", identifier)
    if (not page or page.schema.get("@type") != "MusicAlbum"
            or _identity(page.schema.get("url"), "album") != identifier):
        return None
    # A compilation can lack an album-wide artist, or contain unavailable
    # tracks. Validate the specific slot, without approving the whole release.
    slots = {}
    base = "track-list - " + identifier
    for key in page.sections:
        if key != base and not key.startswith(base + " - "):
            continue
        for row in page.rows(key):
            if not isinstance(row, dict) or row.get("isDisabled"):
                continue
            pos = row.get("discNumber"), row.get("trackNumber")
            if not all(type(n) is int and n > 0 for n in pos):
                continue
            if pos in slots:
                return None
            slots[pos] = row
    row = slots.get((track.disc or 1, track.number), {})
    ids = _recording(row)
    if not ids or ids[1] != identifier or not _duration(track, row, 3000):
        return None
    title = _text(row.get("title"))
    if (expected := _song_id(track)) and expected != ids[0]:
        return None
    album_title = _text(page.schema.get("name"))
    soundtrack = _aligned_soundtrack(album_title, local, slots)
    if not _same_title(track.title, title) and (not soundtrack or _title(track.title) == _title(title)):
        return None
    if not soundtrack and _name(track.album.name) != _name(album_title):
        # For localized releases require multiple corroborating track timings.
        aligned = {(t.disc or 1, t.number) for t in local
                   if _duration(t, slots.get((t.disc or 1, t.number), {}))}
        if len(aligned) < 3 or len(aligned) * 5 < len(local) * 4:
            return None
    credits = _artists(row.get("subtitleLinks")) or _detail_credits(catalog, *ids, title)
    day = int(time.time() // 86400)
    duet = len(credits) == 2 and credits[0].artist_id != credits[1].artist_id
    if track.artist_id != artist.id:
        host = normalized(track.artist.name)
        hosts = [c for c in credits if normalized(c.name) == host]
        if not hosts and soundtrack and duet:
            hosts = [c for c in credits if host in _host_names(c.artist_id, day)]
        if len(hosts) != 1:
            return None
        credits = tuple(c for c in credits if c.artist_id != hosts[0].artist_id)
    names = {normalized(n) for n in [artist.name, *aliases]}
    possible = [c for c in credits if normalized(c.name) in names]
    if len(possible) == 1:
        return possible[0]
    if not possible and soundtrack and duet and track.artist_id == artist.id:
        possible = [c for c in credits if normalized(artist.name) in _host_names(c.artist_id, day)]
        return possible[0] if len(possible) == 1 else None
    if not possible and len(credits) == 1 and track.artist_id == artist.id:
        return credits[0]  # A different spelling still needs an affirmative name check.
    if (not possible and duet and len(credits) == 1 and len(local) >= 8
            and len(slots) == len(local)
            and all(_duration(t, slots.get((t.disc or 1, t.number), {})) for t in local)
            and normalized(artist.name) in _host_names(credits[0].artist_id, day)):
        return credits[0]
    if not possible and track.artist_id != artist.id:
        return _vocal_credit(catalog, artist, ids[0], identifier, title, aliases)
    return None


@lru_cache(maxsize=32)
def _itunes_release(title: str, count: int, day: int) -> tuple[CatalogAlbum, dict[str, str]] | None:
    """Cache only verified credits and track metadata, never preview or artwork URLs."""
    ids = {identifier for r in _LOOKUP.search_albums(title)
           if r.get("trackCount") == count and normalized(_text(r.get("collectionName"))) == normalized(title)
           and (identifier := catalog_identifier(str(r.get("collectionId"))))}
    if len(ids) != 1:
        return None
    identifier = ids.pop()
    rows = _LOOKUP.request((identifier,)).get(identifier, [])
    release, _ = _manifest(rows, identifier, _LOOKUP.storefront)
    if (not release or len(release.tracks) != count
            or normalized(release.title) != normalized(title)):
        return None
    credits = {str(row["trackId"]): artist_id for row in rows if row.get("kind") == "song"
               and (artist_id := catalog_identifier(str(row.get("artistId"))))}
    return release, credits


def _itunes_credit(catalog: PublicAppleMusicCatalog, artist: Artist, track: Track,
                   local: list[Track], aliases: list[str]) -> CatalogArtist | None:
    # An iTunes artistId on a duet may identify only the lead singer.
    if track.artist_id != artist.id or not 3 <= len(local) <= 199:
        return None
    with _LOOKUP_LOCK:
        result = _itunes_release(track.album.name, len(local), int(time.time() // 86400))
    if not result:
        return None
    release, credits = result
    pairs = _aligned(local, release)
    other = next((b for a, b in pairs if a.id == track.id), None)
    if (not other or not _same_title(track.title, other.title)
            or normalized(other.artist) not in {normalized(n) for n in [artist.name, *aliases]}
            or ((expected := _song_id(track)) and expected != other.song_id)):
        return None
    identifier = credits.get(other.song_id)
    if not identifier:
        return None
    page = catalog._page("artist", identifier)
    labels = {_text(row.get("title")) for key in (page.sections if page else ())
              if ".ArtistDetailHeader-" in key for row in page.rows(key)
              if _descriptor(row, "artist") == identifier}
    if len(labels) == 1 and "" not in labels:
        return CatalogArtist(identifier, labels.pop())
    return None


def _indexed_recordings(identifier: str) -> tuple[str, list[dict]]:
    """The artist lookup includes guest performances outside the short CN chart."""
    with _LOOKUP_LOCK:
        rows = _LOOKUP._results("https://itunes.apple.com/lookup",
                                {"id": identifier, "entity": "song", "limit": 200})
    headers = [r for r in rows if r.get("wrapperType") == "artist"]
    if len(headers) != 1 or str(headers[0].get("artistId")) != identifier:
        return "", []
    label = _text(headers[0].get("artistName"))
    if not label:
        return "", []
    tracks = []
    for row in rows:
        song = _song(row, _LOOKUP.storefront)
        if not song or type(row.get("discNumber")) is not int or type(row.get("trackNumber")) is not int:
            continue
        if parse_qs(urlsplit(row["collectionViewUrl"]).query).get("i") != [song["track_id"]]:
            continue
        tracks.append(dict(song, disc=row["discNumber"], number=row["trackNumber"]))
    return label, tracks


@lru_cache(maxsize=32)
def _host_names(identifier: str, day: int) -> frozenset[str]:
    """Verify a localized host name from repeated solo credits on the same Apple ID."""
    _, rows = _indexed_recordings(identifier)
    releases = {}
    for row in rows:
        if row["artist_id"] != identifier:
            continue
        name = normalized(row["artist"])
        if not name or re.search(r"[,、&]", name):
            continue
        releases.setdefault(name, {})[row["track_id"]] = row["album_id"]
    return frozenset(name for name, tracks in releases.items()
                     if len(tracks) >= 3 and len(set(tracks.values())) >= 2)


def _regional_feature(track: Track, guest: CatalogArtist, ids: tuple[str, str], title: str) -> bool:
    """The guest's CN chart names them explicitly but the song page is unavailable."""
    with _LOOKUP_LOCK:
        rows = _LOOKUP._results("https://itunes.apple.com/lookup", {"id": ids[0], "entity": "song"})
    songs = [s for r in rows if (s := _song(r, _LOOKUP.storefront))]
    if len(songs) != 1:
        return False
    song = songs[0]
    return bool((song["track_id"], song["album_id"]) == ids
                and song["artist_id"] and song["artist_id"] != guest.artist_id
                and normalized(song["artist"]) == normalized(track.artist.name)
                and _track_name(song["title"]) == _track_name(title)
                and abs(song["duration"] - track.duration) <= 2)


def _indexed_credit(artist: Artist, samples: list[Track], candidate: CatalogArtist,
                    check: NameCheck) -> Track | None:
    label, rows = _indexed_recordings(candidate.artist_id)
    names = {normalized(candidate.name), normalized(label)}
    for track in samples[:4]:
        guest = track.artist_id != artist.id
        for row in rows:
            if (not track.duration or abs(track.duration - row["duration"]) > 2
                    or (track.disc or 1, track.number) != (row["disc"], row["number"])
                    or _edition(track.title) != _edition(row["title"])
                    or (expected := _song_id(track)) and expected != row["track_id"]):
                continue
            if guest:
                # The iTunes artistId often belongs to the host. Both names must be
                # credited, and this song must occur on the guest's own artist list.
                credits = set(re.split(r"\s*(?:,|&|、)\s*", normalized(row["artist"])))
                host = normalized(track.artist.name)
                if host not in credits or host in names:
                    continue
                feature = _FEATURE.search(normalized(row["title"]))
                if feature:
                    credits.update(re.split(r"\s*(?:,|&|、)\s*", feature[1]))
                if not names.intersection(credits):
                    continue
            elif row["artist_id"] != candidate.artist_id or normalized(row["artist"]) not in names:
                continue
            if _same_title(track.title, row["title"]) and _name(track.album.name) == _name(row["album"]):
                return track
            if not (guest or _name(track.album.name) == _name(row["album"])):
                continue
            if check({"kind": "artist", "names": [artist.name, candidate.name],
                      "title_pairs": [(track.title, row["title"]), (track.album.name, row["album"])],
                      "credited_as": row["artist"]}):
                return track
    return None


def match_artist_recordings(catalog: PublicAppleMusicCatalog, artist: Artist, samples: list[Track],
                            hints: dict, check: NameCheck, *, allow_unpictured: bool = False,
                            extended: bool = False) -> Match | None:
    """Use actual library tracks even if the model returned no representative works."""
    if not samples:
        return None
    aliases = hints.get("aliases", [])
    hits = _profiles(catalog, artist, samples, aliases, check if extended else None)
    if not hits or (extended and len(hits) > 1):
        profile_ids = set(hits)
        hits = {}
        track = samples[0]
        if not track.number:
            return None
        local = list(track.album.tracks.select(Track.id, Track.title, Track.disc, Track.number, Track.duration))
        seen = set()
        for identifier in _release_ids(catalog, track, len(local)):
            if identifier in seen:
                continue
            if len(seen) >= 3:
                break
            seen.add(identifier)
            credit = _release_credit(catalog, identifier, artist, track, local, aliases)
            if credit:
                hits[credit.artist_id] = credit, track
        if not hits and (credit := _itunes_credit(catalog, artist, track, local, aliases)):
            hits[credit.artist_id] = credit, track
        # Multiple editions can put the same hit on two namesake profiles.
        # An exact local release slot must select one of the original IDs.
        if profile_ids and (len(hits) != 1 or not profile_ids.issuperset(hits)):
            return None
    if not hits and extended:
        candidates = _candidates(catalog, artist, aliases)
        if len(candidates) > 4:
            result = catalog._page("search", f"{artist.name} {_title(samples[0].title)}")
            focused = {_descriptor(row, "artist") for row in result.rows("bubble-section - artist")} if result else set()
            candidates = {key: value for key, value in candidates.items() if key in focused}
        if len(candidates) <= 4:
            for key, candidate in candidates.items():
                if track := _indexed_credit(artist, samples, candidate, check):
                    hits[key] = candidate, track
    if len(hits) != 1:
        return None
    candidate, track = next(iter(hits.values()))
    if normalized(artist.name) != normalized(candidate.name) and not check({
        "kind": "artist", "names": [artist.name, candidate.name],
        "recording": track.title, "album": track.album.name,
    }):
        return None
    return _artist_image(catalog, candidate.artist_id, candidate.name, True,
                         allow_unpictured=allow_unpictured)
