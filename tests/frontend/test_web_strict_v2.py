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

    def test_strict_mode_renders_shared_client_without_legacy_action_surface(self):
        for path in ("/player", "/control"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("emo_strict_v2_client.js", response.data)
            self.assertIn("PlaybackContext strict-v2 2.11.0", response.data)
            self.assertIn('id="strict-retry-connection"', response.data)
            for action in FORBIDDEN_STRICT_ACTIONS:
                self.assertNotIn(action, response.data)
            self.assertNotIn('"sessionId"', response.data)
            self.assertNotIn('"sourceSessionId"', response.data)
            self.assert_inline_scripts_parse(response.data)

    def test_retired_selectors_cannot_restore_the_old_protocol(self):
        with self.app_context():
            current_app.config["WEBAPP"]["emo_web_realtime_protocol"] = "legacy"
        for path in ("/player?protocol=legacy", "/control?protocol=legacy"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn("emo_strict_v2_client.js", response.data)
            self.assertIn("Realtime control is unavailable", response.data)
            self.assertNotIn("?protocol=", response.data)
            for action in FORBIDDEN_STRICT_ACTIONS:
                self.assertNotIn(action, response.data)

    def test_ready_core_exposes_context_controls(self):
        with self.app_context():
            current_app.config["WEBAPP"]["emo_strict_v2_core_enabled"] = True
        response = self.client.get("/control")
        self.assertNotIn("Realtime control is unavailable", response.data)
        self.assertIn('data-search-url="/player/search"', response.data)
        self.assertIn("initialQueueSongIds: ids", response.data)
        self.assertIn("playback.context.prepared", response.data)
        self.assertIn('id="strict-initial-submit"', response.data)

    def test_strict_player_exposes_context_follow_broadcast_handoff_and_owner_lock(self):
        response = self.client.get("/player")
        for evidence in (
            "new api.PlayerOwnerLock",
            "playback.context.ensure",
            "playback.context.prepare",
            "queue.context.sync",
            "playback.context.close",
            "playback.update",
            "playback.control.settled",
            "follow.start",
            "follow.stop",
            "playback.ready",
            "playback.handoff.complete",
            "const handoffCommit = message.action === 'player.play' && payload.handoffId",
            "const hasIdleStandby = Boolean(",
            "feedbackMutation: Promise.resolve()",
            "state.controlLeases.delete(leaseKey)",
            "contextSnapshots: new Map()",
            "state.client.isCurrentContextSnapshot(context)",
            "const canonicalContext = state.client.cursor(context.playbackContextId)",
            "latestSnapshot.epoch !== snapshot.epoch",
            "devices?.find((item) => item.clientId === context.authorityClientId",
            "item.deviceSessionId === context.authorityDeviceSessionId",
            "item.appliedControlVersion === context.controlVersion",
            "loadRequiredCurrent(position, seek, current)",
            "META_BATCH_SIZE = 50",
            "missing.slice(offset, offset + META_BATCH_SIZE)",
            "audio.dataset.trackId === trackId",
            "audio.currentSrc === new URL(expectedUrl, window.location.href).href",
            "await waitForPlayback(prepared, 8000, 'canplay')",
            "await waitForPlayback(prepared, Math.ceil(remaining), 'seeked')",
            "loadRequiredCurrent(position, true, current)",
            "await failHandoffPrepare(prepared, 'media_load_failed')",
            "clearPendingPrepare(errorCode, true)",
            "if (!saveHandoff(prepared))",
            "if (message.payload.instruction === 'pause') handleSourceRelease(message.payload)",
            "if (!currentHandoff(prepared)) return",
            "await closeContext(true)",
            "closeContext().catch((error) => showError('结束接管失败",
            "runQueueMutation(resetDevice)",
            "state.playbackState = 'paused'",
            "broadcast.",
            "strict-v2 队列不支持重复曲目",
            "autoplay_blocked",
        ):
            self.assertIn(evidence, response.data)
        self.assertNotIn("reportFeedback(releasedContextId)", response.data)
        for profile in ('"broadcast": false', '"follow": false', '"handoff": false'):
            self.assertIn(profile, response.data)
        self.assertIn("followSourceUnavailable('source offline')", response.data)
        self.assertIn("optionalProfiles.follow === true", response.data)
        self.assertIn("await restoreFollowTask(delivery)", response.data)
        self.assertIn("broadcast.status", response.data)

    def test_strict_player_loads_primary_track_and_syncs_first_queue_item(self):

        response = self.client.get("/player")

        self.assertEqual(response.status_code, 200)
        self.assertIn("const contextAlreadyExists = Boolean(state.contextId)", response.data)
        self.assertIn("if (contextAlreadyExists) await syncAuthorityQueue()", response.data)
        self.assertNotIn("if (state.queue.length > 1) await syncAuthorityQueue()", response.data)
        self.assertIn("const currentTrackId = state.queue[state.index]", response.data)
        self.assertIn(
            "runQueueMutation(() => playIndex(state.index, positionMs, true, false))",
            response.data,
        )
        self.assertNotIn(
            "safePlay('播放失败').then(() => reportFeedback())",
            response.data,
        )

    def test_strict_player_recovers_durable_follow_before_context_and_stops_reliably(self):
        response = self.client.get("/player")

        self.assertEqual(response.status_code, 200)
        for evidence in (
            "followLeaseUrl",
            "async function restoreFollowLease()",
            "FOLLOW_LEASE_PHASES.has(lease.phase)",
            "lease.phase === 'cleanupRequired'",
            "state.followLeaseKnown = true",
            "state.followLeaseKnown = false",
            "suspendTransientFollow('connection lost')",
            "await state.client.request('follow.stop', { sourcePlaybackContextId });",
            "suspendTransientFollow('stop failed')",
            "if (!state.followingContextId && !keepLocalMediaDuringHandshake(context)) await applyContext(context)",
        ):
            self.assertIn(evidence, response.data)
        self.assertNotIn(
            "state.client.request('follow.stop', { sourcePlaybackContextId }).catch",
            response.data,
        )
        ready = response.data[response.data.index("onReady() {") :]
        follow = ready.index("restoreFollowLease()")
        failure = ready.index(".catch((error) =>")
        handoff = ready.index("if (state.handoffRecord) return recoverHandoff()")
        context = ready.index("await restoreContext()")
        self.assertLess(follow, failure)
        self.assertLess(failure, handoff)
        self.assertIn("return null;", ready[failure:handoff])
        self.assertLess(handoff, context)
        self.assertLess(context, ready.index("await ensureContext()"))
        self.assertIn(
            "document.getElementById('strict-follow-stop').disabled = !ready || !state.followingContextId",
            response.data,
        )
        self.assertIn(
            "&& state.followLeaseKnown",
            response.data,
        )

    def test_strict_control_uses_context_cursor_and_disables_unsupported_operations(self):
        response = self.client.get("/control")
        for evidence in (
            "fetchContextBindings",
            "state.client.subscribe",
            "selectionGeneration",
            "generation !== state.selectionGeneration",
            "contextRenderGeneration",
            "renderGeneration !== state.contextRenderGeneration",
            "META_BATCH_SIZE = 50",
            "missing.slice(offset, offset + META_BATCH_SIZE)",
            "state.client.isCurrentContextSnapshot(receivedContext)",
            "playback.context.status",
            "playback.context.bindings.changed",
            "baseControlVersion",
            "baseQueueRevision",
            "authority_offline",
            "capability_required",
            "broadcast.start",
            "response.payload.skippedClientIds",
            "未加入群播的设备",
            "playback.handoff.start",
            "Follow 必须由实际 follower player 发起",
            "device.setVolume",
            "device.volume.update",
            "远程音量可直接控制所选在线设备",
        ):
            self.assertIn(evidence, response.data)
        self.assertIn('"broadcast": false', response.data)

    def test_strict_control_renders_professional_workspace_and_contextless_diagnostics(self):
        response = self.client.get("/control")

        self.assertEqual(response.status_code, 200)
        for evidence in (
            'class="strict-control-workspace"',
            'class="strict-control-metrics mb-3"',
            'id="strict-player-count"',
            'id="strict-context-empty"',
            'id="strict-context-active"',
            'id="strict-now-cover"',
            'id="strict-broadcast-participants"',
            'id="strict-broadcast-tab"',
            'id="strict-handoff-tab"',
            'id="strict-follow-tab"',
            'class="card strict-control-diagnostics mt-3"',
            "设备在线，但客户端尚未创建 PlaybackContext",
            "if (!nextContextId)",
            "state.selectedClientId = nextClientId",
            "updatePlaybackProgress()",
        ):
            self.assertIn(evidence, response.data)
        self.assertNotIn("<style>", response.data)
        self.assertIn('aria-current="page"', response.data)

    def test_optional_web_profiles_require_explicit_configuration(self):
        self.set_optional_profiles(True)
        player = self.client.get("/player")
        control = self.client.get("/control")
        for profile in ('"broadcast": true', '"follow": true', '"handoff": true'):
            self.assertIn(profile, player.data)
        self.assertIn('"broadcast": true', control.data)


if __name__ == "__main__":
    import unittest

    unittest.main()
