"""Recent listening cues for the daily avatar."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from peewee import Case, fn

from .db import Track, User, User_Play_Activity, now
from .user_listening_profile import build_track_count_listening_profile


@dataclass(frozen=True)
class AvatarListeningShift:
    moods: tuple[str, ...] = ()
    scenes: tuple[str, ...] = ()
    track_title: str | None = None


def _rising_labels(recent: dict, prior: dict, key: str) -> tuple[str, ...]:
    prior_total = max(1, prior["playCount"])
    scores = []
    for label, count in recent[key].items():
        # Rank the difference in shares without floating-point ties.
        increase = count * prior_total - prior[key].get(label, 0) * recent["playCount"]
        if count >= 2 and increase > 0:
            scores.append((-increase, -count, label))
    return tuple(label for _, _, label in sorted(scores)[:2])


def build_avatar_listening_shift(
    user: User, reference_time: datetime | None = None,
) -> AvatarListeningShift:
    reference_time = reference_time or now()
    split = reference_time - timedelta(days=1)
    activity = User_Play_Activity
    rows = (
        activity.select(
            activity.track, Track.title, fn.COUNT(activity.id),
            fn.SUM(Case(None, ((activity.time > split, 1),), 0)),
        )
        .join(Track)
        .where(
            activity.user == user,
            activity.time <= reference_time,
            activity.time > split - timedelta(days=1),
        )
        .group_by(activity.track, Track.title)
        .tuples()
    )
    recent, prior = {}, {}
    titles = []
    for track_id, title, total, latest in rows:
        earlier = total - latest
        if latest:
            recent[track_id] = latest
        if earlier:
            prior[track_id] = earlier
        if title and latest >= 2 and latest > earlier:
            # Prefer songs that crossed the repeat threshold in the latest window.
            titles.append((earlier >= 2, earlier - latest, -latest, title))

    recent_profile = build_track_count_listening_profile(recent or prior)
    prior_profile = build_track_count_listening_profile(prior if recent else {})
    return AvatarListeningShift(
        moods=_rising_labels(recent_profile, prior_profile, "moodCounts"),
        scenes=_rising_labels(recent_profile, prior_profile, "sceneCounts"),
        track_title=min(titles)[-1] if titles else None,
    )
