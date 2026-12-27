import unittest
import uuid
from pathlib import Path

from supysonic.db import EmoBroadcast, EmoDevicePlaybackState, EmoPlaybackContext, User
from supysonic.emo.ws_state import get_state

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

    def register_device(self, name="alice"):
        sid = f"sid-{name}"
        get_state().register_session(sid)
        self.addCleanup(get_state().unregister_session, sid)
        get_state().register_client(
            sid,
            "player-1",
            {
                "userName": name,
                "deviceName": "Windows Player",
                "alias": "\u5ba2\u5385\u64ad\u653e\u5668",
                "roles": ["player"],
                "deviceSessionId": "device-main",
                "capabilities": {},
            },
        )

    def test_devices_page_prefers_alias_for_visible_device_name(self):
        self.register_device()
        response = self.client.get("/devices")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            '<div class="console-table-title">\u5ba2\u5385\u64ad\u653e\u5668</div>',
            response.data,
        )

    def test_monitor_matches_active_contexts_and_feedback_to_the_physical_device(self):
        for user in ("alice", "bob"):
            self.register_device(user)
        for context_id, user, device, lifecycle in (
            ("alice-one", "alice", "device-main", "active"),
            ("alice-two", "alice", "device-main", "active"),
            ("alice-closed", "alice", "device-main", "closed"),
            ("wrong-device", "alice", "other-device", "active"),
            ("bob-one", "bob", "device-main", "active"),
        ):
            EmoPlaybackContext.create(
                playback_context_id=context_id, user_name=user, authority_client_id="player-1",
                authority_device_session_id=device, lifecycle=lifecycle, queue_json='["missing-track"]',
            )
        EmoDevicePlaybackState.create(
            playback_context_id="alice-one", owner_client_id="player-1", user_name="alice",
            device_session_id="device-main", state="playing", track_id="missing-track",
            position_ms=1250, context_epoch=1, applied_control_version=1, client_seq=1,
        )
        response = self.client.get("/devices/data")
        self.assertEqual(response.status_code, 200)
        rows = {row["userName"]: row for row in response.json["devices"]}
        self.assertEqual(response.json["summary"]["activeContexts"], 3)
        self.assertEqual(response.json["summary"]["playingDevices"], 1)
        self.assertEqual(rows["alice"]["positionMs"], 1250)
        self.assertIsNone(rows["bob"]["state"])
        self.assertEqual(
            [c["playbackContextId"] for c in rows["alice"]["contexts"]],
            ["alice-one", "alice-two"],
        )
        self.assertEqual(rows["bob"]["contexts"][0]["playbackContextId"], "bob-one")
        self.assertEqual(rows["alice"]["contexts"][0]["queueEntries"],
                         [{"label": "missing-track", "isCurrent": True}])
        self.assertNotIn("sessionId", rows["alice"])
        self.assertNotIn("localQueueCount", rows["alice"])

    def test_summary_exposes_only_fresh_authority_for_the_signed_in_user(self) -> None:
        track = str(uuid.uuid4())
        for user in ("alice", "bob"):
            self.register_device(user)
            EmoPlaybackContext.create(
                playback_context_id=user, user_name=user, authority_client_id="player-1",
                authority_device_session_id="device-main", lifecycle="active",
                track_id=track, epoch=2, control_version=7, queue_json='["private-queue"]',
            )
            EmoDevicePlaybackState.create(
                playback_context_id=user, owner_client_id="player-1", user_name=user,
                device_session_id="device-main", state="playing", track_id=track,
                position_ms=1250, context_epoch=2, is_authority=1,
                applied_control_version=7, client_seq=1,
            )
        url = "/emo/active-playback-summary"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotIn("private-queue", response.data)
        self.assertNotIn("bob", response.data)
        row, = response.json["devices"]
        self.assertEqual((row["playbackContextId"], row["trackId"]), ("alice", track))
        EmoPlaybackContext.update(control_version=8).execute()
        self.assertNotIn("trackId", self.client.get(url).json["devices"][0])
        EmoBroadcast.create(
            broadcast_id="recovering", playback_context_id="alice", user_name="alice",
            authority_client_id="player-1", authority_device_session_id="device-main",
            owner_client_id="controller", intent_id="first", lifecycle_state="waitingForSource",
            snapshot_json="{}",
        )
        row, = self.client.get(url).json["devices"]
        self.assertEqual(row["state"], "waiting")
        self.assertNotIn("positionMs", row)
        get_state().unregister_session("sid-alice")
        data = self.client.get(url).json
        self.assertEqual(data["devices"], [])
        self.assertEqual(data["groups"][0]["broadcastId"], "recovering")
        self.assertEqual(data["groups"][0]["lifecycleState"], "waitingForSource")

    def test_control_lists_players_by_alias(self):
        response = self.client.get("/control")
        self.assertIn("device?.alias?.trim() || device?.deviceName?.trim()", response.data)
        self.assertIn("name.textContent = displayName(device)", response.data)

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
