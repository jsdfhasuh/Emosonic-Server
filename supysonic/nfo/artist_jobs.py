"""Batch artist localization after scan commits, including ordinary file imports."""

from collections import defaultdict
import logging
import time
from uuid import UUID
from xml.parsers.expat import ExpatError

import requests

from ..album_discovery_credits import (
    _HAN, _apply, _key, _unique, apple_confirms, credits, propose_names, rejected,
)
from ..album_discovery_settings import AlbumDiscoverySettingsError, load_album_discovery_settings
from ..db import Album, Artist, Folder, Meta, Track, TrackArtist, connection_scope
from ..openai_recommendations import OpenAIRecommendationError, recommendation_lease, validate_recommendation_settings
from . import artist_search
from .artist_credits import allows_localization, artist_aliases, plan_folder, verified_aliases, write_plan

logger = logging.getLogger(__name__)
_PREFIX = "nfo:"
_SETTLE_SECONDS = 90


def queue_album(album_id: UUID, *, discover: bool = False) -> None:
    """Coalesce per-track events. A new scan supersedes a pending write."""
    key = _PREFIX + album_id.hex[:28]
    value = f"{time.time_ns()}:{album_id.hex}:{int(discover)}"
    if discover and Meta.update(value=value).where(Meta.key == key).execute():
        return
    Meta.insert(key=key, value=value).on_conflict_ignore().execute()


def defer_search(album_id: UUID, deadline: float) -> None:
    """Retain unsent jobs through the worker's compare-and-delete step."""
    key = _PREFIX + album_id.hex[:28]
    value = f"{int(deadline * 10**9)}:{album_id.hex}:1"
    Meta.update(value=value).where(
        Meta.key == key, Meta.value.endswith(":" + album_id.hex + ":1"), Meta.value < value,
    ).execute()


def queue_artist(artist: Artist) -> None:
    """Capture all primary and guest references before the alias is moved."""
    albums = {a.id for a in artist.albums}
    albums.update(a.album_id_id for a in artist.artist_albums)
    albums.update(t.album_id for t in artist.tracks)
    albums.update(r[0] for r in Track.select(Track.album).join(TrackArtist)
                  .where(TrackArtist.artist_id == artist).distinct().tuples())
    for album_id in albums:
        queue_album(album_id)


def _recording_artist(name: str, track: Track, country: str):
    """Require one artist ID from an exact recording, never use the top hit alone."""
    try:
        with requests.get(
            "https://itunes.apple.com/search",
            params={"country": country, "entity": "song", "limit": 15,
                    "term": f"{name} {track.title}"},
            timeout=5, allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                return None
            results = response.json()["results"]
        ids = {str(row["artistId"]) for row in results
               if _key(row.get("trackName", "")) == _key(track.title)
               and _key(credits(row.get("artistName", ""))[0]) == _key(name)
               and abs(row.get("trackTimeMillis", 0) - track.duration * 1000) <= 2000
               and str(row.get("artistId", "")).isdecimal()}
        return next(iter(ids)) if len(ids) == 1 else None
    except (requests.RequestException, KeyError, IndexError, AttributeError, ValueError, TypeError):
        return None


def _discover(config, album_ids: set) -> int:
    if not album_ids:
        return 0
    try:
        validate_recommendation_settings(config, workload="album_discovery")
        country = getattr(load_album_discovery_settings(config), "storefront", "cn")
    except AlbumDiscoverySettingsError:
        return 0
    for album_id in list(album_ids):
        if artist_search.enabled(config) and not artist_search.was_imported(album_id):
            album_ids.remove(album_id)
            continue
        folders = Folder.select().where(Folder.id.in_(
            Track.select(Track.folder).where(Track.album == album_id)))
        try:
            if not all(allows_localization(folder) for folder in folders):
                album_ids.remove(album_id)
        except (OSError, ValueError, ExpatError):
            album_ids.remove(album_id)
    samples = defaultdict(dict)
    lead = Artist.alias()
    tracks = (Track.select(Track, Artist, Album, lead).join(Artist, on=Track.artist == Artist.id)
              .switch(Track).join(Album).join(lead, on=Album.artist == lead.id)
              .where(Track.album.in_(album_ids)).order_by(Track.disc, Track.number))
    for track in tracks:
        name = track.artist.name
        if (track.album.artist.name == name and not _HAN.search(name)
                and credits(name) == [name] and name != "unknown"):
            samples[name].setdefault(track.album_id, track)
    # Provide one public recording for disambiguation. Never send paths or account data.
    artists = {}
    for i, name in enumerate(samples, 1):
        artist = _unique(name)
        if artist and not artist.aliases.exists():
            artists[str(i)] = name
    if not artists:
        return 0
    examples = {}
    for key, source in artists.items():
        sample = next(iter(samples[source].values()))
        examples[key] = {"album": sample.album.name[:128], "track": sample.title[:128]}
        if artist_search.enabled(config):
            examples[key]["album_id"] = sample.album_id
    proposed = propose_names(config, artists, examples)
    changed = 0
    for key, name in proposed.items():
        source = artists[key]
        if list(proposed.values()).count(name) != 1:
            rejected(source, "non_unique_proposal")
            continue
        # The alias affects every album. Check a recording on each one for homonyms.
        identifiers = {_recording_artist(source, track, country) for track in samples[source].values()}
        if len(identifiers) != 1 or None in identifiers:
            rejected(source, "recording_id_unconfirmed")
            continue
        identifier = identifiers.pop()
        if not apple_confirms(identifier, source, name):
            rejected(source, "cn_name_or_id_unconfirmed")
        else:
            changed += int(_apply(source, name, set(samples[source]), identifier=identifier, storefront=country))
    return changed


def process_pending(config, watcher=None, *, limit=12) -> dict:
    summary = {"localized": 0, "written": 0, "failed": 0}
    with connection_scope():
        if not Meta.select().where(Meta.key.startswith(_PREFIX)).exists():
            return summary
    with connection_scope(), recommendation_lease("artist-nfo") as acquired:
        if not acquired:
            return summary
        cutoff = time.time_ns() - _SETTLE_SECONDS * 10**9
        pending = (Meta.select().where(Meta.key.startswith(_PREFIX))
                   .order_by(Meta.value).limit(limit))
        jobs = {}
        candidates = set()
        for job in pending:
            stamp, album, discover = job.value.split(":")
            if int(stamp) > cutoff:
                continue
            album_id = UUID(hex=album)
            jobs[album_id] = job
            if discover == "1":
                candidates.add(album_id)
        if not jobs:
            return summary
        try:
            summary["localized"] = _discover(config, candidates)
        except OpenAIRecommendationError as exc:
            logger.info("Artist suggestions unavailable: %s", exc.reason)
        aliases = artist_aliases()
        identities = verified_aliases()
        for album_id, job in jobs.items():
            folders = Folder.select().where(Folder.id.in_(
                Track.select(Track.folder).where(Track.album == album_id)))
            try:
                for folder in folders:
                    plan = plan_folder(folder, aliases, identities)
                    if plan:
                        write_plan(plan, watcher)
                        summary["written"] += 1
            except (OSError, ValueError, ExpatError) as exc:
                logger.warning("Artist NFO skipped album=%s error=%s", album_id, type(exc).__name__)
                summary["failed"] += 1
                # Keep a transient I/O failure for retry without repeating paid work.
                if isinstance(exc, OSError):
                    Meta.update(value=f"{time.time_ns()}:{album_id.hex}:0").where(
                        Meta.key == job.key, Meta.value == job.value).execute()
                    continue
            Meta.delete().where(Meta.key == job.key, Meta.value == job.value).execute()
    logger.info("Artist NFO completed %s", summary)
    return summary
