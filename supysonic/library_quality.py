"""Read-only name collision and credit diagnostics. A repeated name is not a duplicate."""

from collections import Counter
from datetime import date, timedelta
import json
import logging
from typing import Dict

from peewee import DatabaseError

from .album_discovery_catalog import normalize_music_name
from .db import Album, AlbumArtist, AlbumDiscoveryRelease, Artist, Track, TrackArtist

logger = logging.getLogger(__name__)


def library_quality_report(day: date) -> Dict[str, object]:
    """Report candidate groups by resolved artist ID, keeping separate editions intact."""
    artists = {key: (name, parent) for key, name, parent in
               Artist.select(Artist.id, Artist.name, Artist.real_artist).tuples()}
    broken = set()
    roots = {}
    for key in artists:
        current, seen = key, set()
        while current in artists and artists[current][1] is not None and current not in seen:
            seen.add(current)
            current = artists[current][1]
        if current not in artists or current in seen:
            broken.add(key)
            current = key
        roots[key] = current

    used = set()
    album_names = Counter()
    track_names = Counter()
    primary = {}
    for artist, name in Album.select(Album.artist, Album.name).tuples().iterator():
        used.add(artist)
        album_names[roots[artist], normalize_music_name(name)] += 1
    for key, artist, title in Track.select(Track.id, Track.artist, Track.title).tuples().iterator():
        used.add(artist)
        primary[key] = roots[artist]
        track_names[roots[artist], normalize_music_name(title)] += 1
    used.update(row[0] for row in AlbumArtist.select(AlbumArtist.artist_id).distinct().tuples())
    credited = set()
    with_relations = set()
    for key, artist in TrackArtist.select(TrackArtist.track_id, TrackArtist.artist_id).tuples().iterator():
        used.add(artist)
        with_relations.add(key)
        if primary.get(key) == roots[artist]:
            credited.add(key)
    names = Counter(normalize_music_name(artists[key][0]) for key in {roots[k] for k in used})

    def collisions(counts: Counter) -> dict:
        repeated = [key for key, count in counts.items() if count > 1]
        return {"groups": len(repeated), "entities": sum(counts[key] for key in repeated),
                "examples": [(key[:90] if isinstance(key, str) else [artists[key[0]][0][:60], key[1][:90]])
                             for key in sorted(repeated)[:5]]}

    release = AlbumDiscoveryRelease
    conflicts = 0
    for raw, in release.select(release.reconciliation).where(
        release.ready_at.is_null(), release.created_at >= day - timedelta(days=6),
        release.created_at < day + timedelta(days=1),
    ).tuples().iterator():
        try:
            receipt = json.loads(raw or "{}")
        except ValueError:
            continue
        tracks = receipt.get("tracks") if isinstance(receipt, dict) else None
        if isinstance(tracks, list) and any(isinstance(row, dict) and row.get("reason") == "index_conflict"
                                            for row in tracks):
            conflicts += 1
    return {
        "day": day.isoformat(), "sameArtistNames": collisions(names),
        "sameAlbumNamesByArtist": collisions(album_names),
        "sameSongNamesByArtist": collisions(track_names),
        "brokenAliases": len(broken),
        "tracksWithoutRelations": len(primary.keys() - with_relations),
        "tracksMissingLeadInRelations": len(with_relations - credited),
        "recentIndexConflicts": conflicts,
    }


def log_weekly_library_report(day: str) -> None:
    """The existing daily refresh runs this once on Mondays, never during ranking."""
    try:
        report_day = date.fromisoformat(day)
        if report_day.weekday() == 0:
            logger.info("library_quality_report %s", json.dumps(
                library_quality_report(report_day), ensure_ascii=False, separators=(",", ":"),
            ))
    except (DatabaseError, KeyError, ValueError, TypeError) as exc:
        logger.warning("library_quality_report skipped error=%s", type(exc).__name__)
