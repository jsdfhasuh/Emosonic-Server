"""Read-only listening evidence and unheard album tracks for the existing ranker."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Iterable
from uuid import UUID

from .album_discovery_catalog import normalize_discovery_style, normalize_music_name
from .album_discovery_context import _activity, _chunks, _indexed_tracks, _local_naive
from .album_discovery_quota import SHANGHAI
from .bilibili_discovery.matcher import _title_parts
from .db import Artist, Track, TrackMetadata, User, User_Play_Activity
from .recommendation_feedback import get_recommendation_feedback_preferences
from .track_metadata_quality import is_high_quality_track_metadata


def _labels(tracks: dict) -> dict:
    """Only use current labels. Remove broad catalog genres from fine-grained matches."""
    labels = {}
    query = (TrackMetadata.select().join(Track)
             .where(TrackMetadata.track_last_modification == Track.last_modification))
    for batch in _chunks(tracks):
        for metadata in query.where(TrackMetadata.track.in_(batch)):
            if not is_high_quality_track_metadata(metadata):
                continue
            genre = normalize_music_name(tracks[metadata.track_id].genre or "")
            tags = {normalize_music_name(v) for v in metadata.get_tags()}
            moods = {normalize_music_name(v) for v in metadata.get_moods()}
            tags = sorted(v for v in tags if v and v != genre and not normalize_discovery_style(v)
                          and len(v) <= 40)[:6]
            moods = sorted(v for v in moods if 0 < len(v) <= 40)[:4]
            if tags or moods:
                labels[metadata.track_id] = {"tags": tags, "moods": moods}
    return labels


def _repeated(user: User, reference: datetime) -> tuple:
    activity, _, truncated = _activity(user, reference.astimezone(SHANGHAI))
    repeated = {key: (week, prior) for key, (week, prior, _) in activity.items()
                if len(week.keys() | prior.keys()) >= 2}
    tracks = _indexed_tracks(user, repeated)
    labels = _labels(tracks)
    rows = []
    for key, track in tracks.items():
        if key not in labels or not track.title or track.duration <= 0:
            continue
        week, prior = repeated[key]
        rows.append((track, {
            "artist": track.artist.get_artist_name()[:72], "title": track.title[:96],
            "playDays30": len(week.keys() | prior.keys()),
            "plays7": sum(week.values()), "playsPrevious23": sum(prior.values()),
            **labels[key],
        }))
    rows.sort(key=lambda item: (-item[1]["playDays30"], -item[1]["plays7"],
                                item[1]["artist"], item[1]["title"], str(item[0].id)))
    return rows, len(tracks), truncated


def _window(examples: list[dict], count: str) -> dict:
    covered = [row for row in examples if row[count]]
    result = {"labelledTracks": len(covered), "plays": sum(row[count] for row in covered)}
    for field in ("tags", "moods"):
        groups = defaultdict(list)
        for row in covered:
            for label in row[field]:
                groups[label].append(row)
        common = []
        for label, rows in groups.items():
            artists = {normalize_music_name(row["artist"]) for row in rows}
            if len(artists) >= 2:
                common.append({"label": label, "artists": len(artists), "tracks": len(rows),
                               "plays": sum(row[count] for row in rows)})
        common.sort(key=lambda item: (-item["artists"], -item["tracks"], -item["plays"], item["label"]))
        result[field] = common[:8]
    return result


def taste_evidence(user: User, reference: datetime) -> dict:
    """Compare non-overlapping windows for the same cohort of cross-day recordings."""
    rows, total, truncated = _repeated(user, reference)
    if not rows:
        return {}
    examples = [row for _, row in rows]
    return {
        "crossDayTracks30": total, "withLabels": len(rows), "activityReadLimitReached": truncated,
        "across30": _window([dict(row, total=row["plays7"] + row["playsPrevious23"])
                             for row in examples], "total"),
        "last7": _window(examples, "plays7"), "previous23": _window(examples, "playsPrevious23"),
        "examples": examples[:10],
    }


def _excluded_works(user: User, reference: datetime, recent_ids: Iterable) -> set:
    """Avoid presenting a reissue of a played, disliked or recently recommended title as new."""
    activity = User_Play_Activity
    heard = activity.select(activity.track).where(activity.user == user, activity.time < _local_naive(reference))
    excluded = set()
    for key in (*recent_ids, *get_recommendation_feedback_preferences(user)["disliked_song_ids"]):
        try:
            excluded.add(UUID(str(key)))
        except ValueError:
            continue
    query = Track.select(Artist.id, Artist.real_artist, Track.title).join(Artist)
    rows = query.where(Track.id.in_(heard) | Track.id.in_(list(excluded))).tuples()
    return {(canonical or artist, normalize_music_name(_title_parts(title)[0]))
            for artist, canonical, title in rows.iterator()}


def album_gems(
    user: User, reference: datetime, recent_ids: Iterable, limit: int = 8,
) -> tuple[list[Track], dict[str, dict]]:
    """Offer one unheard, semantically related track per album and primary artist."""
    if limit <= 0:
        return [], {}
    rows, _, _ = _repeated(user, reference)
    sources = defaultdict(list)
    for track, evidence in rows[:80]:
        sources[track.album_id].append(evidence)
    if not sources:
        return [], {}
    ids = Track.select(Track.id).where(Track.album.in_(list(sources))).tuples()
    tracks = _indexed_tracks(user, (key for key, in ids))
    labels = _labels(tracks)
    excluded = _excluded_works(user, reference, recent_ids or ())
    ranked = []
    for key, track in tracks.items():
        if key not in labels or not track.title or track.duration <= 0:
            continue
        artist = track.artist.real_artist_id or track.artist_id
        if (artist, normalize_music_name(_title_parts(track.title)[0])) in excluded:
            continue
        for source in sources[track.album_id]:
            tags = sorted(set(source["tags"]).intersection(labels[key]["tags"]))
            moods = sorted(set(source["moods"]).intersection(labels[key]["moods"]))
            if not (tags or moods):
                continue
            evidence = {"sourceArtist": source["artist"], "sourceTitle": source["title"],
                        "sourcePlayDays30": source["playDays30"], "sharedTags": tags, "sharedMoods": moods}
            score = (2 * len(tags) + len(moods), bool(source["plays7"]), source["playDays30"])
            ranked.append((score, track, artist, evidence))
    ranked.sort(key=lambda item: (item[0], str(item[1].id)), reverse=True)
    artists, albums, signals = set(), set(), {}
    for _, track, artist, evidence in ranked:
        if artist in artists or track.album_id in albums:
            continue
        artists.add(artist)
        albums.add(track.album_id)
        signals[str(track.id)] = evidence
        if len(signals) >= limit:
            break
    # _indexed_tracks is deliberately partial. The normal ranker needs full Track objects.
    chosen = {str(track.id): track for track in Track.select().where(Track.id.in_(list(signals)))}
    return [chosen[key] for key in signals if key in chosen], signals
