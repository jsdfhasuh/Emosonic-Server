"""Personal, library-only selections for one credited artist."""

from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re
from typing import Deque, List, Mapping, Optional, Sequence, Tuple

from peewee import fn

from .artist_charts import normalized
from .db import Album, Artist, StarredTrack, Track, TrackArtist, TrackMetadata, User, User_Play_Activity, now
from .recommend import (
    _buildLikedMoreProfile, _buildMetadataPreferenceProfile, _dailyRecommendationJitter,
    _getPreferenceCounts, _normalized_count, _recommendationFeedbackScore,
    _trackMetadataScore, getRecommendationDay,
)
from .recommendation_feedback import (
    get_recommendation_feedback_preferences, track_matches_negative_recommendation_feedback,
)
from .user_listening_profile import build_recommendation_play_weights, get_recommendation_language

_VERSION = re.compile(
    r"\s*(?:[\[(]|[-–—]\s*)(?:[^\])]*\b(?:live|remaster(?:ed)?|remix|acoustic|"
    r"unplugged|instrumental|karaoke|demo)\b|[^\])]*(?:现场|重制|伴奏|演唱会|翻唱))[^\])]*[\])]?$"
)


def artist_tracks(artist: Artist) -> List[Track]:
    artist_ids = Artist.select(Artist.id).where((Artist.id == artist.id) | (Artist.real_artist == artist))
    collaborations = TrackArtist.select(TrackArtist.track_id).where(TrackArtist.artist_id.in_(artist_ids))
    return list(Track.select(Track, Artist, Album).join(Artist).switch(Track).join(Album)
                .where(Track.artist.in_(artist_ids) | Track.id.in_(collaborations))
                .order_by(Track.id))


@dataclass
class _Pick:
    track: Track
    heat: float
    affinity: float
    discovery: float
    memory: float
    reason: str
    unheard: bool


def _candidates(user: User, artist: Artist, tracks: Sequence[Track], charts: Mapping,
                reference: datetime) -> List[_Pick]:
    preferences = get_recommendation_feedback_preferences(user)
    if str(artist.id) in preferences["hidden_artist_ids"]:
        return []
    titles = {t.id: normalized(t.title) for t in tracks}
    keys = {identifier: _VERSION.sub("", title).strip() or title for identifier, title in titles.items()}
    disliked = {keys[t.id] for t in tracks if str(t.id) in preferences["disliked_song_ids"]}
    allowed = [t for t in tracks if keys[t.id] not in disliked
               and not track_matches_negative_recommendation_feedback(t, preferences)]
    if not allowed:
        return []
    ids = [track.id for track in allowed]
    weights = build_recommendation_play_weights(user, reference)
    genres, _, albums = _getPreferenceCounts(weights)
    profile = _buildMetadataPreferenceProfile(weights)
    languages = profile.get("language_counts", {})
    top_genre = max(genres.values(), default=0)
    top_album = max(albums.values(), default=0)
    top_language = max(languages.values(), default=0)
    liked = _buildLikedMoreProfile(preferences)
    metadata = {row.track_id: row for row in TrackMetadata.select().where(TrackMetadata.track.in_(ids))}
    starred = {row[0] for row in StarredTrack.select(StarredTrack.starred).where(
        (StarredTrack.user == user) & StarredTrack.starred.in_(ids)).tuples()}
    counts = Counter()
    latest = {}
    for track_id, count, stamp in (User_Play_Activity.select(
            User_Play_Activity.track, fn.COUNT(User_Play_Activity.id), fn.MAX(User_Play_Activity.time))
            .where((User_Play_Activity.user == user) & User_Play_Activity.track.in_(ids))
            .group_by(User_Play_Activity.track).tuples()):
        key = keys[track_id]
        counts[key] += count
        latest[key] = max(stamp, latest.get(key, stamp))

    picks = {}
    day = getRecommendationDay()
    for track in allowed:
        key = keys[track.id]
        identifier = str(track.id)
        classic, apple, lastfm = (charts.get(source, {}).get(identifier, 0)
                                  for source in ("essentials", "apple", "lastfm"))
        heat = 0.45 * classic + 0.35 * apple + 0.20 * lastfm
        if not heat and track.play_count_web:
            heat = min(0.1, math.log1p(max(0, track.play_count_web)) / 180)
        reason = "经典代表作" if classic else "热门歌曲"
        meta = metadata.get(track.id)
        language = get_recommendation_language(track, meta)
        taste = (
            0.25 * _normalized_count(genres.get(track.genre, 0), top_genre)
            + 0.15 * _normalized_count(albums.get(track.album_id, 0), top_album)
            + 0.20 * _normalized_count(languages.get(language, 0), top_language)
            + 0.08 * sum(_trackMetadataScore(meta, profile).values())
            + 0.08 * _recommendationFeedbackScore(track, liked)
        )
        primary = (track.artist.real_artist_id or track.artist_id) == artist.id
        # The same recording may occur on a single, an album and a compilation.
        preference = (titles[track.id] == key, primary, track.id in starred, heat, track.bitrate)
        previous = picks.get(key)
        if previous and previous[0] >= preference:
            continue
        last = latest.get(key)
        fresh = last is None
        recent = last is not None and last > reference - timedelta(days=7)
        memory = math.log1p(counts[key]) if last and last <= reference - timedelta(days=30) else 0
        jitter = _dailyRecommendationJitter(track, day) * 100000
        bonus = 0.2 * (track.id in starred) + 0.05 * primary + jitter
        penalty = 0.25 if recent else 1.0
        picks[key] = (preference, _Pick(
            track, heat * penalty, (taste + bonus) * penalty,
            taste + bonus + (0.1 if fresh else 0), memory, reason, fresh,
        ))
    return [pick for _, pick in picks.values()]


def _take_diverse(pool: Deque[_Pick], chosen: set, albums: Counter, eras: Counter) -> Optional[_Pick]:
    """Spread neighbouring choices across albums and eras without scanning the whole pool each time."""
    candidates = []
    while pool and len(candidates) < 10:
        pick = pool.popleft()
        if pick.track.id not in chosen:
            candidates.append(pick)
    if not candidates:
        return None

    def penalty(position: int) -> float:
        track = candidates[position].track
        return position + 2 * albums[track.album_id] + (eras[track.year // 5] * 0.5 if track.year else 0)

    selected = candidates.pop(min(range(len(candidates)), key=penalty))
    pool.extendleft(reversed(candidates))
    return selected


def recommend_for_artist(user: User, artist: Artist, tracks: Sequence[Track], charts: Mapping,
                         count: int, batch: int) -> List[Tuple[Track, str]]:
    picks = _candidates(user, artist, tracks, charts, now())
    if not picks:
        return []
    heard = sum(not p.unheard for p in picks)
    weights = {"hits": 30, "personal": 35, "discovery": 20, "memory": 15}
    if not heard:
        weights.update(hits=50, personal=30, discovery=20, memory=0)
    elif heard >= 10:
        weights.update(hits=20, discovery=30)
    pools = {
        "hits": deque(sorted((p for p in picks if p.heat), key=lambda p: -p.heat)),
        "personal": deque(sorted(picks, key=lambda p: -p.affinity)),
        "discovery": deque(sorted((p for p in picks if p.unheard), key=lambda p: -p.discovery)),
        "memory": deque(sorted((p for p in picks if p.memory), key=lambda p: -p.memory)),
    }
    # Page through the merged selection. Rotating overlapping pools independently would repeat songs.
    offset = batch * (count if len(picks) > count else 1) % len(picks)
    served = Counter()
    chosen = set()
    albums = Counter()
    eras = Counter()
    result = []
    while len(result) < min(offset + count, len(picks)):
        # Prefer the most underrepresented available category. Personal covers all remaining songs.
        kind = max(pools, key=lambda k: weights[k] * (len(result) + 1) - served[k] * 100)
        pick = _take_diverse(pools[kind], chosen, albums, eras)
        if pick is None:
            del pools[kind]
            continue
        served[kind] += 1
        track = pick.track
        chosen.add(track.id)
        albums[track.album_id] += 1
        if track.year:
            eras[track.year // 5] += 1
        personal = "符合你的口味" if heard else "歌手精选"
        reason = {"hits": pick.reason, "personal": personal,
                  "discovery": "尚未听过", "memory": "很久没听"}[kind]
        result.append((track, reason))
    return (result[offset:] + result[:offset])[:count]
