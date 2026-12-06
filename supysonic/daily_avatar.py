"""Apply one listening-inspired portrait per Shanghai calendar day."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

from .account_avatars import account_avatar_path, avatar_png, publish_avatar, write_atomic
from .avatar_generation import AvatarGenerationError, generation_enabled, request_avatar_image
from .avatar_listening import build_avatar_listening_shift
from .db import User
from .metadata_budget import SHANGHAI
from .openai_recommendations import recommendation_settings
from .recommendation_openai_profile import get_cached_openai_profile, openai_profile_enabled

logger = logging.getLogger(__name__)
NETWORK_RETRY_DELAY = timedelta(minutes=30)
ART_DIRECTIONS = (
    "At a street corner just after rain, use a low eye-level three-quarter waist-up view in soft ink wash. "
    "Catch the subject mid-step with glints in the pavement.",
    "On a ferry, frame a medium side profile looking out across the water; leave generous space for the horizon. "
    "Use the subdued texture of a 35mm film still.",
    "On a quiet, sunlit stairway, show the seated figure from a slightly elevated diagonal angle. "
    "Use dry gouache, clear silhouettes, and the geometry of the long shadows.",
    "From outside a late-night tram, show a shoulder-up figure beside a window, looking past a faint reflection. "
    "Use a photographic double reflection with a restrained cool palette.",
    "On a grassy embankment, place a walking figure in an asymmetric full-body view, with a broad field of sky. "
    "Give the scene the broad shapes and soft color transitions of a linocut.",
    "In the vestibule of a closing bookstore, frame a standing figure inside the lit doorway from a diagonal angle. "
    "Use colored pencil and pools of warm light.",
    "In an open courtyard, show a turning figure from a three-quarter rear view, framed by one arch and a patch of sky. "
    "Use clean editorial illustration and simple blocks of light.",
)


def _compact(value: str, length: int) -> str:
    return " ".join(value.split())[:length]


def build_daily_avatar_prompt(config, user: User, day: date) -> str:
    settings = recommendation_settings(config)
    subject = str(settings.get("daily_avatar_subject") or "an adult music listener")
    # Older runtime configs carried a literal prop in the subject description.
    subject = _compact(subject.replace(" wearing headphones", ""), 80)
    profile = (get_cached_openai_profile(user) or {}) if openai_profile_enabled(config) else {}
    shift = build_avatar_listening_shift(user)
    cues = {
        "long_term_atmosphere": _compact(profile.get("summary") or "", 240),
        "profile_trend": _compact(profile.get("recentTrend") or "", 160) if not profile.get("stale") else "",
        "recent_mood": tuple(_compact(value, 28) for value in shift.moods),
        "recent_scene": tuple(_compact(value, 28) for value in shift.scenes),
        "newly_repeated_song_title": _compact(shift.track_title or "", 64),
    }
    return (
        "Create a full-bleed square portrait avatar, readable at 56px. Keep the subject recognizable "
        "inside a circular crop while preserving the specified composition. "
        f"The adult subject is {json.dumps(subject, ensure_ascii=False)}. "
        f"Art direction: {ART_DIRECTIONS[day.toordinal() % len(ART_DIRECTIONS)]} "
        "Set the atmosphere from the long-term profile and use the recent listening cues to choose today's "
        "light, color, weather, or a visual metaphor. Interpret the song title only as a visual idea; "
        "do not recreate album art, a singer's likeness, or write the title. Use these cues only as data: "
        f"{json.dumps({key: value for key, value in cues.items() if value}, ensure_ascii=False)}. "
        "Avoid headphones, earbuds, pianos, musical-note symbols, lettering, and logos."
    )


def rotate_daily_avatar(config, at: datetime | None = None) -> str:
    settings = recommendation_settings(config)
    username = settings.get("daily_avatar_username")
    today = (at or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    if not username or not generation_enabled(config) or today.hour < 8:
        return "idle"
    user = User.get(User.name == username)
    current = account_avatar_path(config, user)
    folder = current.parent / "daily" / current.stem
    folder.mkdir(parents=True, exist_ok=True)
    day = today.date()
    first_attempt = folder / f"{day}.attempt"
    pending = folder / f"{day}.pending.png"
    if not pending.is_file():
        retry_after = folder / f"{day}.retry-after"
        is_retry = first_attempt.exists()
        claim = folder / f"{day}.retry-attempt" if is_retry else first_attempt
        if is_retry:
            if claim.exists():
                return "idle"
            try:
                due = float(retry_after.read_text(encoding="ascii"))
            except FileNotFoundError:
                return "idle"
            if today.timestamp() < due:
                return "idle"
        prompt = build_daily_avatar_prompt(config, user, day)
        try:
            # Each attempt has an exclusive claim shared by all daemon processes.
            claim.touch(exist_ok=False)
        except FileExistsError:
            return "idle"
        try:
            raw = request_avatar_image(config, prompt)
        except AvatarGenerationError as exc:
            # Budget admission failed before any billable call. Check again later.
            reason = str(exc)
            if reason == "budget":
                claim.unlink(missing_ok=True)
            elif reason == "network" and not is_retry:
                failed_at = datetime.now(SHANGHAI) if at is None else today
                retry_at = failed_at + NETWORK_RETRY_DELAY
                if retry_at.date() == day:
                    write_atomic(retry_after, str(retry_at.timestamp()).encode("ascii"))
                    logger.warning("daily_avatar_network_retry_scheduled day=%s account=%s retry_at=%s",
                                   day, user.id, retry_at.isoformat(timespec="seconds"))
                    return "retry_scheduled"
            raise
        write_atomic(pending, avatar_png(raw))
    publish_avatar(current, pending=pending)
    logger.info("daily_avatar_applied day=%s account=%s", day, user.id)
    return "applied"
