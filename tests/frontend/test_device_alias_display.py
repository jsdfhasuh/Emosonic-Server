import unittest
from unittest.mock import patch
from pathlib import Path

from supysonic.db import User

from .frontendtestbase import FrontendTestBase


ROOT = Path(__file__).resolve().parents[2]


def read_project_file(*parts):
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


class DeviceAliasDisplayTestCase(FrontendTestBase):
    def setUp(self):
        super().setUp()
        alice = User.get(User.name == "alice")
        with self.client.session_transaction() as session:
            session["userid"] = str(alice.id)

    def monitor(self, name):
        accounts = [name] if name else ['alice', 'bob']
        return dict(complete=True, groups=[], devices=[{
            'clientId': 'player-1', 'deviceSessionId': 'device-main', 'userName': user,
            'alias': '客厅播放器', 'deviceName': 'Windows Player', 'roles': ['player'],
            'state': dict(volume=0, queueRev=7, intentRev=2, playbackStatus='playing',
                          positionMs=1250, currentItemId='a2', currentSongId='missing-track',
                          sampledAtServerMs=1000, queueSize=2, queue=[
                              dict(itemId='a1', songId='missing-track'), dict(itemId='a2', songId='missing-track')]),
        } for user in accounts])

    def test_devices_page_prefers_alias_for_visible_device_name(self):
        with patch('supysonic.emo.ws.playback_devices_v3', side_effect=self.monitor):
            response = self.client.get('/devices')
        self.assertEqual(response.status_code, 200)
        self.assertIn('<div class="console-table-title">客厅播放器</div>', response.data)

    def test_admin_queue_preserves_occurrence_identity(self):
        with patch('supysonic.emo.ws.playback_devices_v3', side_effect=self.monitor):
            response = self.client.get('/devices/data')
        self.assertEqual(response.status_code, 200)
        rows = {row['userName']: row for row in response.json['devices']}
        self.assertEqual(set(rows), {'alice', 'bob'})
        self.assertEqual(response.json['summary']['playingDevices'], 2)
        self.assertEqual(rows['alice']['positionMs'], 1250)
        self.assertEqual([item['isCurrent'] for item in rows['alice']['queueEntries']], [False, True])
        self.assertNotIn('contexts', rows['alice'])

    def test_summary_uses_session_account_without_queue_or_legacy_state(self):
        with patch('supysonic.emo.ws.playback_devices_v3', side_effect=self.monitor) as provider:
            response = self.client.get('/emo/active-playback-summary')
        provider.assert_called_once_with('alice')
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        row, = response.json['devices']
        self.assertEqual((row['name'], row['trackId'], row['volume']), ('客厅播放器', 'missing-track', 0))
        self.assertNotIn('queue', row)
        self.assertNotIn('playbackContextId', row)
        self.assertNotIn('bob', response.data)

    def test_control_lists_players_by_alias(self):
        self.assertIn('emo_v3_ui.js', self.client.get('/control').data)
        script = read_project_file('supysonic', 'static', 'js', 'emo_v3_ui.js')
        self.assertIn('device?.alias?.trim() || device?.deviceName?.trim()', script)

    def test_devices_template_uses_alias_display_helper_for_refreshes(self):
        template = read_project_file("supysonic", "templates", "devices.html")

        self.assertIn("function getDeviceDisplayName(device)", template)
        self.assertIn("return alias || deviceName || clientId || \"-\";", template)
        self.assertIn(
            "const displayName = getDeviceDisplayName(device);",
            template,
        )


if __name__ == "__main__":
    unittest.main()
