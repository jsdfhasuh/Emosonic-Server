import io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

from PIL import Image

from supysonic.account_avatars import account_avatar_path, avatar_png, publish_avatar
from supysonic.avatar_generation import AvatarGenerationError, ENDPOINT
from supysonic.avatar_listening import AvatarListeningShift
from supysonic.daily_avatar import build_daily_avatar_prompt, rotate_daily_avatar
from supysonic.db import User, close_connection
from .frontendtestbase import FrontendTestBase


class DailyAvatarTests(FrontendTestBase):
    def setUp(self):
        super().setUp()
        self.config = self.client.application.config
        self.config["BASE"] = dict(self.config["BASE"], tempdatafolder=self.config["WEBAPP"]["cache_dir"])
        self.config["RECOMMENDATION_AGENT"] = dict(
            self.config["RECOMMENDATION_AGENT"], enabled=True, provider="openai",
            api_base_url=ENDPOINT, profile_enabled=True, daily_avatar_username="bob",
            daily_avatar_subject="an adult male music listener wearing headphones",
        )
        self.user = User.get(User.name == "bob")
        self.current = account_avatar_path(self.config, self.user)
        self.morning = datetime(2026, 11, 26, 0, 0, tzinfo=timezone.utc)
        self.draw = self.enter_draw()
        self.draw.return_value = self.png("blue")

    def enter_draw(self):
        mock = patch("supysonic.daily_avatar.request_avatar_image")
        self.addCleanup(mock.stop)
        return mock.start()

    @staticmethod
    def png(color):
        with Image.new("RGB", (70, 70), color) as image, io.BytesIO() as output:
            image.save(output, "PNG")
            return output.getvalue()

    def test_calendar_scope_profile_and_exact_history(self):
        previous = avatar_png(self.png("red"))
        publish_avatar(self.current, data=previous)
        self.assertEqual(rotate_daily_avatar(self.config, self.morning - timedelta(seconds=1)), "idle")
        with patch("supysonic.daily_avatar.build_avatar_listening_shift", return_value=AvatarListeningShift(
            moods=("gentle", "wistful"), scenes=("late evening",), track_title="Low sun",
        )) as listening, patch("supysonic.daily_avatar.get_cached_openai_profile", return_value={
            "summary": "Warm and nostalgic", "recentTrend": "Quieter than usual", "stale": False,
        }) as profile:
            self.assertEqual(rotate_daily_avatar(self.config, self.morning), "applied")
        listening.assert_called_once_with(self.user)
        profile.assert_called_once_with(self.user)
        prompt = self.draw.call_args.args[1]
        for value in ("adult male music listener", "Warm and nostalgic", "Quieter than usual",
                      "gentle", "wistful", "late evening", "Low sun"):
            self.assertIn(value, prompt)
        self.assertNotIn("wearing headphones", prompt)
        self.assertIn("Avoid headphones, earbuds", prompt)
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(hours=15)), "idle")
        self.draw.assert_called_once()
        history = self.current.parent / "history" / self.current.stem
        self.assertEqual([p.read_bytes() for p in history.glob("*.png")], [previous])
        first = self.current.read_bytes()
        self.draw.return_value = self.png("green")
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(days=1)), "applied")
        publish_avatar(self.current)
        self.assertEqual({p.read_bytes() for p in history.glob("*.png")},
                         {previous, first, avatar_png(self.png("green"))})
        other = User.get(User.name == "alice")
        self.assertFalse(account_avatar_path(self.config, other).exists())
        self.config["RECOMMENDATION_AGENT"]["daily_avatar_username"] = ""
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(days=2)), "idle")
        self.assertEqual(self.draw.call_count, 2)

    def test_art_direction_rotates_with_missing_listening_data(self):
        with patch("supysonic.daily_avatar.get_cached_openai_profile", return_value=None):
            empty = [build_daily_avatar_prompt(self.config, self.user, self.morning.date() + timedelta(days=i))
                     for i in range(7)]
        self.assertEqual(len(set(empty)), 7)
        self.assertTrue(all("adult male music listener" in prompt for prompt in empty))
        with patch("supysonic.daily_avatar.get_cached_openai_profile", return_value={
            "summary": "Warm and nostalgic", "recentTrend": "Old trend", "stale": True,
        }):
            stale = build_daily_avatar_prompt(self.config, self.user, self.morning.date())
        self.assertIn("Warm and nostalgic", stale)
        self.assertNotIn("Old trend", stale)

    def test_network_failure_retries_after_30_minutes_and_archives_same_day(self):
        previous = avatar_png(self.png("red"))
        publish_avatar(self.current, data=previous)
        self.draw.side_effect = [AvatarGenerationError("network"), self.png("blue")]
        self.assertEqual(rotate_daily_avatar(self.config, self.morning), "retry_scheduled")
        self.assertEqual(self.current.read_bytes(), previous)
        almost = self.morning + timedelta(minutes=29, seconds=59)
        self.assertEqual(rotate_daily_avatar(self.config, almost), "idle")
        self.draw.assert_called_once()
        self.assertEqual(rotate_daily_avatar(self.config, almost + timedelta(seconds=1)), "applied")
        self.assertEqual(self.current.read_bytes(), avatar_png(self.png("blue")))
        history = self.current.parent / "history" / self.current.stem
        self.assertEqual([p.read_bytes() for p in history.glob("*.png")], [previous])
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(hours=12)), "idle")
        self.assertEqual(self.draw.call_count, 2)

    def test_retry_limit_with_budget_admission_on_both_attempts(self):
        publish_avatar(self.current, data=avatar_png(self.png("red")))
        previous = self.current.read_bytes()
        self.draw.side_effect = [
            AvatarGenerationError(reason) for reason in ("budget", "network", "budget", "network")
        ] + [self.png("green")]
        retry_time = self.morning + timedelta(minutes=30)
        with self.assertRaisesRegex(AvatarGenerationError, "budget"):
            rotate_daily_avatar(self.config, self.morning)
        self.assertEqual(rotate_daily_avatar(self.config, self.morning), "retry_scheduled")
        with self.assertRaisesRegex(AvatarGenerationError, "budget"):
            rotate_daily_avatar(self.config, retry_time)
        with self.assertRaisesRegex(AvatarGenerationError, "network"):
            rotate_daily_avatar(self.config, retry_time + timedelta(minutes=5))
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(hours=12)), "idle")
        self.assertEqual(self.current.read_bytes(), previous)
        self.assertEqual(self.draw.call_count, 4)
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(days=1)), "applied")

    def test_non_network_and_legacy_attempts_do_not_schedule_retry(self):
        self.draw.side_effect = AvatarGenerationError("upstream")
        with self.assertRaisesRegex(AvatarGenerationError, "upstream"):
            rotate_daily_avatar(self.config, self.morning)
        attempt = self.current.parent / "daily" / self.current.stem / "2026-11-26.attempt"
        self.assertEqual(attempt.read_bytes(), b"")
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(hours=1)), "idle")
        self.draw.assert_called_once()

    def test_waiting_retry_does_not_carry_over_after_midnight(self):
        self.draw.side_effect = [
            AvatarGenerationError("network"), self.png("blue"),
        ]
        late = self.morning + timedelta(hours=15, minutes=45)
        with self.assertRaisesRegex(AvatarGenerationError, "network"):
            rotate_daily_avatar(self.config, late)
        self.assertEqual(rotate_daily_avatar(self.config, late + timedelta(minutes=35)), "idle")
        self.assertEqual(rotate_daily_avatar(self.config, self.morning + timedelta(days=1)), "applied")
        self.assertEqual(self.draw.call_count, 2)

    def test_staged_image_survives_archive_failure_and_restart(self):
        previous = avatar_png(self.png("red"))
        publish_avatar(self.current, data=previous)
        with patch("supysonic.account_avatars.write_atomic", side_effect=OSError):
            with self.assertRaises(OSError):
                rotate_daily_avatar(self.config, self.morning)
        self.assertEqual(self.current.read_bytes(), previous)
        self.assertEqual(rotate_daily_avatar(self.config, self.morning), "applied")
        self.assertEqual(self.current.read_bytes(), avatar_png(self.png("blue")))
        self.draw.assert_called_once()

    def test_second_worker_cannot_issue_an_additional_retry(self):
        entered, resume = Event(), Event()
        def draw(*_):
            entered.set()
            self.assertTrue(resume.wait(5))
            return self.png("blue")
        self.draw.side_effect = AvatarGenerationError("network")
        self.assertEqual(rotate_daily_avatar(self.config, self.morning), "retry_scheduled")
        self.draw.side_effect = draw
        retry_time = self.morning + timedelta(minutes=30)
        def worker():
            try:
                return rotate_daily_avatar(self.config, retry_time)
            finally:
                close_connection()
        with ThreadPoolExecutor(1) as executor:
            future = executor.submit(worker)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(rotate_daily_avatar(self.config, retry_time), "idle")
            finally:
                resume.set()
            self.assertEqual(future.result(), "applied")
        self.assertEqual(self.draw.call_count, 2)
