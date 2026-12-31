import os
import re
import subprocess
import tempfile

from flask import current_app

from .frontendtestbase import FrontendTestBase


FORBIDDEN_STRICT_ACTIONS = (
    "player.setVolume",
    "player.requestState",
    "session.subscribe",
    "session.unsubscribe",
    "queue.local.get",
    "queue.local.set",
    "queue.session.sync",
    "queue.ready.complete",
)


class WebStrictV2FrontendTestCase(FrontendTestBase):
    def setUp(self):
        super().setUp()
        self._login("alice", "Alic3")

    def set_optional_profiles(self, enabled):
        with self.app_context():
            current_app.config["WEBAPP"].update(
                {
                    "emo_web_strict_v2_follow_enabled": enabled,
                    "emo_web_strict_v2_handoff_enabled": enabled,
                    "emo_web_strict_v2_broadcast_enabled": enabled,
                }
            )

    def assert_inline_scripts_parse(self, html):
        scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.DOTALL)
        self.assertTrue(scripts)
        for script in scripts:
            path = None
            try:
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", encoding="utf-8", delete=False
                ) as script_file:
                    script_file.write(script)
                    path = script_file.name
                result = subprocess.run(
                    ["node", "--check", path],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
            finally:
                if path:
                    os.remove(path)

    def test_both_pages_use_the_same_client_and_keep_their_original_shell(self):
        for path, selectors in [
            ('/player', ('player-stage', 'strict-player-audio', 'strict-player-queue', 'show-vinyl')),
            ('/control', ('mixer-devices', 'strict-control-queue', 'strict-device-volume', 'precision-tab')),
        ]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            for script in ('player-owner.js', 'emo_v3.js', 'emo_v3_player.js', 'emo_v3_ui.js'):
                self.assertIn(script, response.data)
            for selector in (*selectors, 'strict-retry-connection', 'clear-choice', 'sync-devices'):
                self.assertIn(f'id="{selector}"', response.data)
            for action in (*FORBIDDEN_STRICT_ACTIONS, 'PlaybackContext', 'strict-follow-start', 'strict-handoff-cancel'):
                self.assertNotIn(action, response.data)
            self.assert_inline_scripts_parse(response.data)

    def test_retired_selectors_cannot_restore_the_old_protocol(self):
        with self.app_context():
            current_app.config['WEBAPP']['emo_web_realtime_protocol'] = 'legacy'
        for path in ('/player?protocol=legacy', '/control?protocol=legacy'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn('emo_v3.js', response.data)
            self.assertNotIn('emo_strict_v2_client.js', response.data)
            self.assertNotIn('contextBindingsUrl', response.data)
            self.assertNotIn('followLeaseUrl', response.data)
