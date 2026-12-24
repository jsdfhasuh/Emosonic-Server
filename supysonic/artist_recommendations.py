"""Personal, library-only selections for one credited artist."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import re
from typing import List, Mapping, Optional, Sequence, Tuple

from peewee import fn

from .artist_charts import is_live_recording, normalized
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

_NON_SONG = re.compile(r"伴奏版|串烧|[\[(](?:伴奏|纯伴奏|instrumental|karaoke)|\b(?:medley|interlude)\b")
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
    classic: float
    popular: float
    affinity: float
    discovery: float
    memory: float
    personal_reason: str
    unheard: bool
    live: bool


def _candidates(user: User, artist: Artist, tracks: Sequence[Track], charts: Mapping,
                reference: datetime) -> List[_Pick]:
    preferences = get_recommendation_feedback_preferences(user)
    if str(artist.id) in preferences["hidden_artist_ids"]:
        return []
    titles = {t.id: normalized(t.title) for t in tracks}
    keys = {identifier: _VERSION.sub("", title).strip() or title for identifier, title in titles.items()}
    disliked = {keys[t.id] for t in tracks if str(t.id) in preferences["disliked_song_ids"]}
    allowed = [t for t in tracks if keys[t.id] not in disliked
               and not track_matches_negative_recommendation_feedback(t, preferences)
               and not _NON_SONG.search(titles[t.id])]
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
        popular = 0.35 * apple + 0.20 * lastfm
        live = is_live_recording(titles[track.id], normalized(track.album.name))
        primary = (track.artist.real_artist_id or track.artist_id) == artist.id
        # Keep the chart-matched edition when choosing between studio duplicates.
        preference = (not live, titles[track.id] == key, primary, 0.45 * classic + popular,
                      track.id in starred, track.bitrate)
        previous = picks.get(key)
        if previous and previous[0] >= preference:
            continue
        meta = metadata.get(track.id)
        language = get_recommendation_language(track, meta)
        taste = (
            0.25 * _normalized_count(genres.get(track.genre, 0), top_genre)
            + 0.03 * _normalized_count(albums.get(track.album_id, 0), top_album)
            + 0.20 * _normalized_count(languages.get(language, 0), top_language)
            + 0.08 * sum(_trackMetadataScore(meta, profile).values())
            + 0.08 * _recommendationFeedbackScore(track, liked)
        )
        last = latest.get(key)
        fresh = last is None
        recent = last is not None and last > reference - timedelta(days=7)
        memory = math.log1p(counts[key]) if last and last <= reference - timedelta(days=30) else 0
        bonus = 0.2 * (track.id in starred) + 0.05 * primary + _dailyRecommendationJitter(track, day) * 5000
        if track.id in starred:
            reason = "你收藏过"
        elif identifier in preferences["liked_more_song_ids"]:
            reason = "你点过多推荐"
        elif counts[key] >= 3:
            reason = "你常听的歌"
        elif fresh:
            reason = "尚未听过"
        elif memory:
            reason = "很久没听"
        else:
            reason = "歌手精选"
        picks[key] = (preference, _Pick(
            track, classic, popular, (taste + bonus) * (0.25 if recent else 1),
            taste + bonus, memory, reason, fresh, live,
        ))
    return [pick for _, pick in picks.values()]


def _live_limit(count: int) -> int:
    return min(2, max(1, count // 15))


def _select_page(picks: Sequence[_Pick], count: int) -> List[Tuple[Track, str]]:
    """Select chart evidence first, then fill the personal section without reusing tracks."""
    chart_slots = (2 * count + 1) // 3
    personal_slots = count - chart_slots
    live_limit = _live_limit(count)
    live_count = 0
    chosen = set()
    albums = Counter()
    result = []

    def take(pool: Sequence[_Pick], limit: int, reason: Optional[str], *, relax_album: bool = False) -> None:
        nonlocal live_count
        for pick in pool:
            if limit <= 0 or len(result) >= count:
                break
            track = pick.track
            if track.id in chosen or (pick.live and live_count >= live_limit):
                continue
            if not relax_album and albums[track.album_id] >= 3:
                continue
            result.append((track, reason or pick.personal_reason))
            chosen.add(track.id)
            albums[track.album_id] += 1
            live_count += int(pick.live)
            limit -= 1

    classics = sorted((p for p in picks if p.classic), key=lambda p: -(p.classic + 0.3 * p.popular))
    popular = sorted((p for p in picks if p.popular), key=lambda p: -p.popular)
    # Reserve the top chart positions before overlapping Essentials entries
    # can consume them. One recording can appear in only one section.
    take(popular, (chart_slots * 2 + 2) // 5, "热门歌曲")
    take(classics, chart_slots - len(result), "经典代表作")
    take(popular, chart_slots - len(result), "热门歌曲")

    personal = sorted(picks, key=lambda p: (p.live, -p.affinity))
    discovery = sorted((p for p in picks if p.unheard), key=lambda p: (p.live, -p.discovery))
    memory = sorted((p for p in picks if p.memory), key=lambda p: (p.live, -p.memory))
    take(personal, personal_slots // 2, None)
    take(discovery, (personal_slots * 3 + 5) // 10, "尚未听过")
    take(memory, (personal_slots + 2) // 5, "很久没听")
    take(personal, count, None)
    # Small discographies may have only one album. The Live cap always applies.
    take(personal, count, None, relax_album=True)
    return result


def recommend_for_artist(user: User, artist: Artist, tracks: Sequence[Track], charts: Mapping,
                         count: int, batch: int) -> List[Tuple[Track, str]]:
    remaining = _candidates(user, artist, tracks, charts, now())
    if not remaining:
        return []
    # The last batches may contain only live performances.
    live_ids = {p.track.id for p in remaining if p.live}
    pages = []
    while remaining:
        if all(p.live for p in remaining):
            limit = _live_limit(count)
            remaining.sort(key=lambda p: -(p.classic + p.popular + p.affinity))
            for start in range(0, len(remaining), limit):
                pages.append(_select_page(remaining[start:start + limit], count))
            break
        page = _select_page(remaining, count)
        pages.append(page)
        if len(pages) > batch:
            break
        used = {t.id for t, _ in page}
        remaining = [p for p in remaining if p.track.id not in used]
    page = pages[batch % len(pages)]
    if len(page) < count and len(pages) > 1:
        # Wrap to earlier songs only after the unused part of the library.
        live_count = sum(t.id in live_ids for t, _ in page)
        for track, reason in pages[0]:
            if len(page) >= count:
                break
            live = track.id in live_ids
            if not live or live_count < _live_limit(count):
                page.append((track, reason))
                live_count += int(live)
    # Wrapping a short final batch must not place chart songs after personal ones.
    section = {"热门歌曲": 0, "经典代表作": 1}
    return sorted(page, key=lambda item: section.get(item[1], 2))
