"""Review recent playlist outcomes without inferring playback intent or skips."""

from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Dict, Optional
from uuid import UUID

from .db import (
    AlbumDiscoveryPlacement, Artist, Playlist, StarredTrack, Track, User,
    UserRecommendationFeedback, User_Play_Activity,
)
from .recommendation_feedback import (
    DISLIKE_SONG_ACTIONS, RECOMMENDATION_FEEDBACK_ACTION_LIKE_MORE,
    RECOMMENDATION_TARGET_TYPE_SONG, _active_feedback_query,
)


def _track_ids(value: str) -> set:
    # Playlist.get_tracks() repairs invalid references and saves; reviews must be read-only.
    result = set()
    for token in (value or "").split(","):
        try:
            result.add(UUID(token.strip()))
        except ValueError:
            continue
    return result


def daily_review(user: User, day: str, reference: datetime) -> Optional[Dict[str, object]]:
    """Summarize retained daily playlists for the previous seven completed server days."""
    from .recommend import (
        _get_recommendation_date_for_playlist, _parse_recommendation_date,
        recommended_playlist_where,
    )

    today = _parse_recommendation_date(day)
    if not today:
        return None
    end = datetime.combine(today, time.min)
    start = end - timedelta(days=7)
    if end > reference:
        return None

    playlists = Playlist.select().where(
        Playlist.user == user, recommended_playlist_where(), Playlist.created < end,
    ).order_by(Playlist.created.desc(), Playlist.id)
    days = {}
    for playlist in playlists:
        date = _get_recommendation_date_for_playlist(playlist)
        if not date or date < start.date() or date >= today or date in days:
            continue
        begin = max(playlist.created, datetime.combine(date, time.min))
        if begin.date() == date:
            days[date] = (playlist.id, begin, _track_ids(playlist.tracks))
    if not days:
        return None

    ids = set().union(*(row[2] for row in days.values()))
    if not ids:
        return None
    tracks = {t.id: t for t in Track.select(Track, Artist).join(Artist).where(Track.id.in_(ids))}
    discoveries = set(AlbumDiscoveryPlacement.select(
        AlbumDiscoveryPlacement.playlist_id, AlbumDiscoveryPlacement.track_id,
    ).where(
        AlbumDiscoveryPlacement.user == user,
        AlbumDiscoveryPlacement.playlist_id.in_([row[0] for row in days.values()]),
    ).tuples())
    activity = User_Play_Activity
    plays = defaultdict(set)
    album_plays = defaultdict(list)
    for key, stamp, album_id in activity.select(activity.track, activity.time, Track.album).join(Track).where(
        activity.user == user, activity.time >= start, activity.time < end,
    ).tuples().iterator():
        plays[(stamp.date(), key)].add(stamp)
        album_plays[(stamp.date(), album_id)].append((key, stamp))
    stars = dict(StarredTrack.select(StarredTrack.starred, StarredTrack.date).where(
        StarredTrack.user == user, StarredTrack.date >= start, StarredTrack.date < end,
    ).tuples())
    feedback = UserRecommendationFeedback
    actions = {
        target: (stamp, action)
        for target, stamp, action in _active_feedback_query(user).select(
            feedback.target_id, feedback.updated_at, feedback.action,
        ).where(
            feedback.target_type == RECOMMENDATION_TARGET_TYPE_SONG,
            feedback.updated_at >= start, feedback.updated_at < end,
        ).tuples()
    }

    summaries = []
    examples = []
    for date, (playlist_id, begin, track_ids) in sorted(days.items(), reverse=True):
        current = track_ids.intersection(tracks)
        counts = dict(listed=len(current), observed=0, repeated=0, newStars=0,
                      likeMore=0, disliked=0, discoveries=0, discoveryObserved=0,
                      otherAlbumTracksObservedLater=0)
        for key in sorted(current):
            track = tracks[key]
            times = [stamp for stamp in plays[date, key] if stamp >= begin]
            discovery = (playlist_id, key) in discoveries
            star = key in stars and begin <= stars[key] and stars[key].date() == date
            stamp, action = actions.get(str(key), (None, None))
            if not stamp or stamp < begin or stamp.date() != date:
                action = None
            liked = action == RECOMMENDATION_FEEDBACK_ACTION_LIKE_MORE
            disliked = action in DISLIKE_SONG_ACTIONS
            counts["observed"] += bool(times)
            counts["repeated"] += len(times) > 1
            counts["newStars"] += star
            counts["likeMore"] += liked
            counts["disliked"] += disliked
            counts["discoveries"] += discovery
            counts["discoveryObserved"] += discovery and bool(times)
            others = 0
            if discovery and times:
                first = min(times)
                others = len({other for other, at in album_plays[date, track.album_id]
                              if other != key and at > first})
                counts["otherAlbumTracksObservedLater"] += others
            if star or liked or disliked or len(times) > 1 or others:
                examples.append((bool(star or liked or disliked), date, {
                    "daysAgo": (today - date).days, "artist": track.artist.name[:80],
                    "title": track.title[:100], "genre": (track.genre or "")[:48],
                    "observedPlays": len(times), "newStar": star, "likeMore": liked,
                    "disliked": disliked, "albumDiscovery": discovery,
                    "otherAlbumTracksObservedLater": others,
                }))
        summaries.append({"daysAgo": (today - date).days, **counts})
    examples.sort(key=lambda row: row[:2], reverse=True)
    return {"playbackSource": "unknown", "sameDayOutcomes": summaries,
            "examples": [row[2] for row in examples[:12]]}
