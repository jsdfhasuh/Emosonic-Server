import threading
import time
import unittest
from contextlib import contextmanager
from typing import Dict, List, Tuple
from unittest import mock

from flask_socketio.test_client import SocketIOTestClient

from supysonic.db import execute_sql_resource_script
from supysonic.db_layer.core import db
from supysonic.emo import legacy_ws as emo_ws
from supysonic.emo import ws_state as emo_ws_state
from supysonic.emo.legacy_ws import (
    _expire_handoff_complete,
    _expire_prepare,
    socketio,
    strict_request_cache,
)
from supysonic.emo.ws_store import (
    PlaybackContextHandoffBarrierError,
    failActivePlaybackHandoffsForRestart,
    getActivePlaybackHandoffs,
    getDevicePlaybackStates,
    getPlaybackContextState,
    getPlaybackHandoff,
    getPlaybackHandoffByRequest,
    listPlaybackContexts,
    mutateStrictPlaybackContextQueue,
)
from supysonic.emo.ws_state import get_state

from tests.base.test_emo_ws import (
    CAPABILITY_PLAYBACK_CONTEXT_V2,
    EmoWebSocketTestCase,
)


class StrictV2HandoffTestCase(EmoWebSocketTestCase):
    def offer_request(self, client, action, request_id, **payload):
        client.emit(
            "message",
            {
                "type": "state" if action == "get" else "command",
                "action": "handoff.offer." + action,
                "requestId": request_id,
                "payload": payload,
            },
            namespace="/emo",
        )
        return self.get_messages(client)

    def create_offer(self, controller, age=0, request_id="offer-create"):
        return self.offer_request(
            controller, "create", request_id, eventId="departure-1",
            sourceClientId="source-1", sourceDeviceSessionId="device:source-1",
            targetClientId="target-1", playbackContextId="context-handoff-1",
            confirmedAtMs=emo_ws._server_time_ms() - age,
        )

    def offer_ack(self, messages, request_id):
        ack = self.get_ack(messages, request_id)
        self.assertIsNotNone(ack, messages)
        self.assertEqual(set(ack["payload"]), {"action", "offer"})
        return ack["payload"]["offer"]

    def test_departure_offer_binds_ready_to_one_handoff(self):
        source, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller), "offer-create")
        self.assertEqual(created["status"], "waiting")
        self.assertEqual(created["targetClientId"], "target-1")
        self.assertEqual(created["offerVersion"], 1)
        self.assertEqual(self.offer_ack(
            self.create_offer(controller, request_id="repeat"), "repeat"
        ), created)
        self.assertEqual(self.offer_ack(self.offer_request(target, "get", "get1"), "get1"), created)
        self.assertEqual(self.get_messages(source), [])
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        self.assertIsNotNone(self.get_error(
            self.offer_request(controller, "respond", "spoof", decision="auto", **ref), "spoof"
        ))
        self.assertIsNotNone(self.get_error(
            self.offer_request(source, "get", "private", offerId=ref["offerId"]), "private"
        ))
        ready_messages = self.offer_request(target, "respond", "approve", decision="auto", **ref)
        ready = self.offer_ack(ready_messages, "approve")
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["offerVersion"], 2)
        self.assertEqual(ready_messages[0]["action"], "system.ack")
        self.assertEqual(ready_messages[1]["action"], "handoff.offer.changed")
        self.assertNotIn("requestId", ready_messages[1])
        self.assertIsNotNone(self.get_error(
            self.start_handoff(controller, "bad-version", **ref), "bad-version"
        ))
        ref["offerVersion"] = ready["offerVersion"]
        start = self.start_handoff(controller, **ref)
        self.assertIsNotNone(self.get_ack(start, "handoff-start-1"), start)
        prepared = [m["payload"] for m in self.get_messages(target) if m["action"] == "playback.prepare"]
        self.assertEqual(len(prepared), 1)
        for key, value in ref.items():
            self.assertEqual(prepared[0][key], value)
        self.assertIsNotNone(self.get_error(
            self.start_handoff(controller, "unbound-replay"), "unbound-replay"
        ))
        get = self.offer_request(target, "get", "bound", offerId=ref["offerId"])
        bound = self.offer_ack(get, "bound")
        self.assertEqual(bound["status"], "started")
        self.assertEqual(bound["handoffId"], prepared[0]["handoffId"])
        get_state().departure_offers.clear()
        recovered = self.offer_request(controller, "get", "recovered", offerId=ref["offerId"])
        self.assertEqual(self.offer_ack(recovered, "recovered"), bound)

    def test_departure_offer_prompt_withdraw_cancel_and_expiry(self):
        _, target, controller = self.connect_handoff_devices()
        self.assertIsNotNone(self.get_error(self.create_offer(controller, 31000), "offer-create"))
        created = self.offer_ack(self.create_offer(controller, 21000, "ok"), "ok")
        self.assertEqual(created["status"], "prompt")
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        self.assertIsNotNone(self.get_error(
            self.offer_request(target, "respond", "late", decision="auto", **ref), "late"
        ))
        ready = self.offer_ack(
            self.offer_request(target, "respond", "user", decision="user", **ref), "user"
        )
        self.assertEqual(ready["status"], "ready")
        ref["offerVersion"] = 2
        prompt = self.offer_ack(
            self.offer_request(target, "respond", "undo", decision="withdraw", **ref), "undo"
        )
        self.assertEqual(prompt["status"], "prompt")
        self.assertNotIn("readyUntilMs", prompt)
        self.assertNotIn("targetDeviceSessionId", prompt)
        ref["offerVersion"] = 3
        cancel = self.offer_ack(self.offer_request(controller, "cancel", "home", **ref), "home")
        self.assertEqual(cancel["status"], "cancelled")
        self.assertIsNone(self.offer_ack(self.offer_request(target, "get", "none"), "none"))
        self.assertIsNotNone(self.get_error(
            self.start_handoff(controller, "cancelled", **ref), "cancelled"
        ))

    def test_departure_offline_prompt_timer_and_late_cold_start(self):
        _, target, controller = self.connect_handoff_devices()
        target.disconnect(namespace="/emo")
        self.clients.remove(target)
        with mock.patch.object(socketio, "start_background_task") as background:
            created = self.offer_ack(self.create_offer(controller), "offer-create")
        timer, item = background.call_args.args
        self.assertEqual(timer, emo_ws._expire_departure_offer)
        with mock.patch.object(socketio, "sleep", side_effect=[None, StopIteration]), mock.patch.object(
            emo_ws, "_server_time_ms", return_value=created["autoUntilMs"]
        ), self.assertRaises(StopIteration):
            timer(item)
        changed = self.get_messages(controller)
        self.assertEqual([m["payload"]["offer"]["status"] for m in changed], ["prompt"])
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), [])
        target = self.connect_handoff_replacement("target-1")
        self.register_handoff_replacement(target, "cold", "target-1", "device:target-new")
        claim = self.offer_ack(self.offer_request(target, "get", "lookup"), "lookup")
        self.assertEqual(claim["status"], "prompt")
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=created["expiresAtMs"]):
            expired = self.offer_ack(
                self.offer_request(target, "get", "expired", offerId=created["offerId"]), "expired"
            )
        self.assertEqual(expired["status"], "expired")
        self.assertIsNone(self.offer_ack(self.offer_request(target, "get", "empty"), "empty"))

    def test_departure_network_change_invalidates_ready_even_for_same_device_session(self):
        _, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller), "offer-create")
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        self.offer_ack(self.offer_request(target, "respond", "approve", decision="auto", **ref), "approve")
        target.disconnect(namespace="/emo")
        self.clients.remove(target)
        changes = [
            m["payload"]["offer"]["status"] for m in self.get_messages(controller)
            if m["action"] == "handoff.offer.changed"
        ]
        self.assertEqual(changes, ["ready", "prompt"])
        replacement = self.connect_handoff_replacement("target-1")
        self.register_handoff_replacement(replacement, "cellular", "target-1", "device:target-1")
        refreshed = self.offer_ack(self.offer_request(replacement, "get", "latest"), "latest")
        self.assertEqual(refreshed["status"], "prompt")
        self.assertEqual(refreshed["offerVersion"], 3)
        ref["offerVersion"] = 2
        self.assertIsNotNone(self.get_error(
            self.start_handoff(controller, "wrong-connection", **ref), "wrong-connection"
        ))
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), [])

    def test_departure_ready_timeout_source_pause_and_stale_offer_version(self):
        source, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller, 17000), "offer-create")
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        ready = self.offer_ack(
            self.offer_request(target, "respond", "approve", decision="auto", **ref), "approve"
        )
        self.assertEqual(ready["readyUntilMs"], created["autoUntilMs"])
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=ready["readyUntilMs"]):
            latest = self.offer_ack(self.offer_request(target, "get", "late"), "late")
        self.assertEqual(latest["status"], "prompt")
        ref["offerVersion"] = 3
        self.offer_ack(self.offer_request(target, "respond", "retry", decision="user", **ref), "retry")
        self.assertIsNotNone(self.get_error(
            self.offer_request(controller, "cancel", "old-cancel", **ref), "old-cancel"
        ))
        self.report_strict_playback_context(
            source, "paused", "context-handoff-1", "device:source-1",
            state="paused", position_ms=1700, client_seq=2,
        )
        ref["offerVersion"] = 4
        self.assertIsNotNone(self.get_error(self.start_handoff(controller, "paused", **ref), "paused"))
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), [])

    def test_departure_source_disconnect_cancels_and_other_account_cannot_claim(self):
        source, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller), "offer-create")
        other = self.connect_device(
            "bob", "B0b", "target-1", "device:other", ["player"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        self.assertIsNone(self.offer_ack(
            self.offer_request(other, "get", "wrong-user", offerId=created["offerId"]),
            "wrong-user",
        ))
        source.disconnect(namespace="/emo")
        self.clients.remove(source)
        self.assertEqual(self.offer_ack(
            self.offer_request(target, "get", "source-left", offerId=created["offerId"]),
            "source-left",
        )["status"], "cancelled")
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), [])

    def test_departure_disconnect_after_commit_never_prompts_for_duplicate_playback(self):
        _, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller), "offer-create")
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        self.offer_ack(self.offer_request(target, "respond", "approve", decision="auto", **ref), "approve")
        ref["offerVersion"] = 2
        start = self.get_ack(self.start_handoff(controller, **ref), "handoff-start-1")["payload"]
        ref["offerVersion"] = 3
        self.assertIsNotNone(self.get_error(
            self.offer_request(controller, "cancel", "too-late", **ref), "too-late"
        ))
        self._static_commit(target, start)
        target.disconnect(namespace="/emo")
        self.clients.remove(target)
        outcome = self.offer_ack(
            self.offer_request(controller, "get", "check", offerId=ref["offerId"]), "check"
        )
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(getPlaybackContextState("context-handoff-1")["authorityClientId"], "source-1")

    def test_departure_rejected_prepare_can_only_retry_with_explicit_consent(self):
        _, target, controller = self.connect_handoff_devices()
        created = self.offer_ack(self.create_offer(controller), "offer-create")
        ref = {"offerId": created["offerId"], "offerVersion": 1}
        self.offer_ack(self.offer_request(target, "respond", "approve", decision="auto", **ref), "approve")
        ref["offerVersion"] = 2
        start = self.get_ack(self.start_handoff(controller, **ref), "handoff-start-1")["payload"]
        target.emit("message", {
            "type": "event", "action": "playback.ready", "requestId": "not-ready",
            "payload": {
                "playbackContextId": "context-handoff-1", "handoffId": start["handoffId"],
                "prepareId": start["prepareId"], "deviceSessionId": "device:target-1",
                "ready": False, "errorCode": "prepare_failed",
            },
        }, namespace="/emo")
        prompt = self.offer_ack(self.offer_request(target, "get", "retry"), "retry")
        self.assertEqual(prompt["status"], "prompt")
        self.assertEqual(prompt["offerVersion"], 4)
        ref["offerVersion"] = 4
        self.assertIsNotNone(self.get_error(
            self.offer_request(target, "respond", "repeat", decision="auto", **ref), "repeat"
        ))
        self.offer_ack(self.offer_request(target, "respond", "user", decision="user", **ref), "user")
        ref["offerVersion"] = 5
        second = self.get_ack(self.start_handoff(controller, "second", **ref), "second")["payload"]
        self.assertNotEqual(second["handoffId"], start["handoffId"])
        commit = self._static_commit(target, second)
        self.complete_handoff(target, second["handoffId"], commit, "completed")
        complete = self.offer_ack(
            self.offer_request(controller, "get", "final", offerId=ref["offerId"]), "final"
        )
        self.assertEqual(complete["status"], "completed")
        self.assertEqual(complete["handoffId"], second["handoffId"])
        self.assertEqual(getPlaybackContextState("context-handoff-1")["authorityClientId"], "target-1")

    def test_start_preserves_fresh_sample_on_high_latency_database_connections(self):
        source, _, controller = self.connect_handoff_devices()
        now = emo_ws._server_time_ms()
        self.report_strict_playback_context(
            source, "aged-playing-sample", "context-handoff-1", "device:source-1",
            state="playing", position_ms=1300, client_seq=2, sampled_at_server_ms=now - 1350,
        )
        # Model the measured connection handshake cost without a timing-sensitive sleep.
        connect = db.obj._connect
        clock = now

        def open_database():
            nonlocal clock
            clock += 103
            return connect()

        with mock.patch.object(db.obj, "_connect", open_database), mock.patch.object(
            emo_ws, "_server_time_ms", side_effect=lambda: clock
        ):
            messages = self.start_handoff(controller)
        self.assertIsNotNone(self.get_ack(messages, "handoff-start-1"))

    def test_start_still_rejects_expired_playing_sample(self):
        _, target, controller = self.connect_handoff_devices()
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=emo_ws._server_time_ms() + 2100):
            messages = self.start_handoff(controller)
        error = self.get_error(messages, "handoff-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))

    def connect_handoff_replacement(self, client_id: str) -> SocketIOTestClient:
        return self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-replacement-%s" % client_id,
        )

    def register_handoff_replacement(
        self,
        client: SocketIOTestClient,
        request_id: str,
        client_id: str,
        device_session_id: str,
    ) -> List[Dict[str, object]]:
        return self.register_device(
            client,
            request_id,
            {
                "clientId": client_id,
                "deviceSessionId": device_session_id,
                "protocolVersion": "2.12.0",
                "deviceName": client_id,
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "playbackPrepare": True,
                    "effectiveAtPlayback": True,
                },
            },
        )

    def connect_handoff_devices(
        self, *, cold_paused: bool = False,
    ) -> Tuple[SocketIOTestClient, SocketIOTestClient, SocketIOTestClient]:
        source = self.connect_device(
            "alice",
            "Alic3",
            "source-1",
            "device:source-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        target = self.connect_device(
            "alice",
            "Alic3",
            "target-1",
            "device:target-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "playbackPrepare": True,
                "effectiveAtPlayback": True,
            },
        )
        controller = self.connect_device(
            "alice",
            "Alic3",
            "controller-1",
            "device:controller-1",
            ["controller"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        for client in (source, target, controller):
            self.get_messages(client)
        self.ensure_playback_context(
            source,
            "context-create-handoff-1",
            playback_context_id="context-handoff-1",
            device_session_id="device:source-1",
            queue_song_ids=["song-1", "song-2"],
            position_ms=74000 if cold_paused else 1200,
            state="paused" if cold_paused else "playing",
        )
        self.ensure_playback_context(
            target,
            "context-ensure-handoff-target-idle",
            playback_context_id="context-handoff-target-idle",
            device_session_id="device:target-1",
            queue_song_ids=[],
            position_ms=0,
            state="idle",
        )
        if not cold_paused:
            self.report_strict_playback_context(
                source,
                "source-state-handoff-1",
                "context-handoff-1",
                "device:source-1",
                state="playing",
                position_ms=1200,
                client_seq=1,
            )
        for client in (source, target, controller):
            self.get_messages(client)
        return source, target, controller

    def start_handoff(
        self,
        controller: SocketIOTestClient,
        request_id: str = "handoff-start-1",
        target_client_id: str = "target-1",
        target_device_session_id: str = None,
        base_control_version: int = 1,
        playback_context_id: str = "context-handoff-1",
        **offer,
    ) -> List[Dict[str, object]]:
        if target_device_session_id is None:
            target_device_session_id = "device:%s" % target_client_id
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "playback.handoff.start",
                "requestId": request_id,
                "payload": {
                    "playbackContextId": playback_context_id,
                    "targetClientId": target_client_id,
                    "targetDeviceSessionId": target_device_session_id,
                    "baseControlVersion": base_control_version,
                    **offer,
                },
            },
            namespace="/emo",
        )
        return self.get_messages(controller)

    def complete_handoff(
        self,
        target: SocketIOTestClient,
        handoff_id: str,
        commit: Dict[str, object],
        request_id: str,
        position_ms: int = None,
        client_seq: int = 1,
        overrides: Dict[str, object] = None,
        server_received_at_ms: int = None,
    ) -> List[Dict[str, object]]:
        commit_payload = commit["payload"]
        handoff = getPlaybackHandoff(handoff_id)
        effective_at_server_ms = commit_payload["effectiveAtServerMs"]
        if server_received_at_ms is None:
            server_received_at_ms = effective_at_server_ms
        payload = {
            "playbackContextId": commit_payload["playbackContextId"],
            "handoffId": handoff_id,
            "deviceSessionId": "device:target-1",
            "queueIndex": 0,
            "trackId": handoff["snapshot"]["trackId"],
            "state": "playing",
            "positionMs": (
                commit_payload["positionMs"]
                if position_ms is None
                else position_ms
            ),
            "positionSampledAtServerMs": effective_at_server_ms,
            "playbackRate": commit_payload["playbackRate"],
            "appliedControlVersion": commit_payload["controlVersion"],
            "clientSeq": client_seq,
        }
        payload.update(overrides or {})
        with mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=server_received_at_ms,
        ):
            target.emit(
                "message",
                {
                    "type": "event",
                    "action": "playback.handoff.complete",
                    "requestId": request_id,
                    "payload": payload,
                },
                namespace="/emo",
            )
        return self.get_messages(target)

    def _start_static_handoff(self, state: str, position_ms: int):
        source, target, controller = self.connect_handoff_devices()
        self.report_strict_playback_context(
            source, "static-source", "context-handoff-1", "device:source-1",
            state=state, position_ms=position_ms, client_seq=2,
        )
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=emo_ws._server_time_ms() + 601000):
            ack = self.get_ack(self.start_handoff(controller), "handoff-start-1")["payload"]
        prepare = next(m for m in self.get_messages(target) if m["action"] == "playback.prepare")
        self.assertEqual(prepare["payload"]["positionMs"], position_ms)
        return source, target, ack

    def _static_ready(self, target, ack: dict):
        target.emit("message", {
            "type": "event", "action": "playback.ready", "requestId": "static-ready",
            "payload": {
                "playbackContextId": "context-handoff-1", "handoffId": ack["handoffId"],
                "prepareId": ack["prepareId"], "deviceSessionId": "device:target-1",
                "ready": True,
            },
        }, namespace="/emo")
        return self.get_messages(target)

    def _static_commit(self, target, ack: dict) -> dict:
        return next(m for m in self._static_ready(target, ack) if m["action"] == "player.play")

    def test_r21_pause_at_track_end_does_not_commit(self):
        _, target, ack = self._start_static_handoff("paused", 74000)
        with mock.patch.object(emo_ws, "getTrackDurationMs", return_value=74000):
            messages = self._static_ready(target, ack)
        self.assertFalse(any(m["action"] == "player.play" for m in messages))
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")

    def test_r21_queue_sync_cannot_reuse_a_previous_pause_as_feedback(self):
        source, target, controller = self.connect_handoff_devices(cold_paused=True)
        self.report_strict_playback_context(
            source, "initial-pause", "context-handoff-1", "device:source-1",
            state="paused", position_ms=74000, client_seq=1,
        )
        source.emit("message", {
            "type": "state", "action": "queue.context.sync", "requestId": "new-track",
            "payload": {
                "playbackContextId": "context-handoff-1", "deviceSessionId": "device:source-1",
                "queueSongIds": ["song-1", "song-2"], "currentIndex": 1, "positionMs": 3000,
                "positionSampledAtServerMs": emo_ws._server_time_ms(),
                "baseQueueRevision": 1, "baseControlVersion": 1,
            },
        }, namespace="/emo")
        self.get_ack(self.get_messages(source), "new-track")
        before = self.start_handoff(controller, "queue-only", base_control_version=2)
        self.assertEqual(self.get_error(before, "queue-only")["payload"]["code"], "conflict")
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))
        self.report_strict_playback_context(
            source, "new-pause", "context-handoff-1", "device:source-1",
            state="paused", position_ms=3000, client_seq=2,
        )
        self.get_ack(self.start_handoff(controller, "confirmed", base_control_version=2), "confirmed")

    def test_r21_pause_in_future_is_not_a_valid_source(self):
        source, target, controller = self.connect_handoff_devices(cold_paused=True)
        now = emo_ws._server_time_ms()
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=now):
            self.report_strict_playback_context(
                source, "future", "context-handoff-1", "device:source-1",
                state="paused", position_ms=74000, client_seq=1, sampled_at_server_ms=now + 51,
            )
            error = self.get_error(self.start_handoff(controller), "handoff-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))

    def _assert_static_track_change_wins(self, *, committed: bool, clear: bool = False):
        source, target, ack = self._start_static_handoff("paused", 74000)
        commit = self._static_commit(target, ack) if committed else None
        context = getPlaybackContextState("context-handoff-1")
        selection = {"queueSongIds": []} if clear else {
            "queueSongIds": context["queueSongIds"], "currentIndex": 1,
        }
        source.emit("message", {
            "type": "state", "action": "queue.context.sync", "requestId": "skip",
            "payload": {
                "playbackContextId": "context-handoff-1", "deviceSessionId": "device:source-1",
                **selection, "positionMs": 0,
                "positionSampledAtServerMs": emo_ws._server_time_ms(),
                "baseQueueRevision": context["queueRevision"], "baseControlVersion": context["controlVersion"],
            },
        }, namespace="/emo")
        self.get_ack(self.get_messages(source), "skip")
        cancellations = [
            m["payload"]["handoffId"] for m in self.get_messages(target)
            if m["action"] == "playback.handoff.cancel"
        ]
        self.assertEqual(cancellations, [ack["handoffId"]])
        if commit is not None:
            self.complete_handoff(target, ack["handoffId"], commit, "skip-late")
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")
        updated = getPlaybackContextState("context-handoff-1")
        self.assertEqual(updated["authorityClientId"], "source-1")
        if clear:
            self.assertEqual(updated["queueSongIds"], [])
            self.assertEqual(updated["state"], "idle")
        else:
            self.assertEqual(updated["trackId"], "song-2")

    def test_r21_track_change_during_prepare(self):
        self._assert_static_track_change_wins(committed=False)

    def test_r21_track_change_after_commit(self):
        self._assert_static_track_change_wins(committed=True)

    def test_r21_clear_after_commit(self):
        self._assert_static_track_change_wins(committed=True, clear=True)

    def test_r21_stale_source_and_standby_queue_updates_cannot_abort_handoff(self):
        _, target, ack = self._start_static_handoff("paused", 74000)
        for context_id, client_id in (
            ("context-handoff-1", "source-1"),
            ("context-handoff-target-idle", "target-1"),
        ):
            before = getPlaybackContextState(context_id)
            generation = get_state().get_current_physical_generation(
                "alice", client_id, "device:" + client_id,
            )
            with self.assertRaises(PlaybackContextHandoffBarrierError):
                mutateStrictPlaybackContextQueue(
                    context_id, "alice", client_id, "device:" + client_id,
                    ["unrelated-song"], 0, 0, before["queueRevision"], before["controlVersion"],
                    connection_nonce="stale" if client_id == "source-1" else generation["connectionNonce"],
                    connection_epoch=generation["connectionEpoch"],
                )
            self.assertEqual(getPlaybackContextState(context_id), before)
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["status"], "preparing")
        self.assertEqual(self._static_commit(target, ack)["payload"]["positionMs"], 74000)

    def test_r21_cold_pause_requires_first_update_on_current_connection(self):
        source, target, controller = self.connect_handoff_devices(cold_paused=True)
        initial = self.start_handoff(controller, "snapshot-only")
        self.assertEqual(self.get_error(initial, "snapshot-only")["payload"]["code"], "conflict")
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))
        self.report_strict_playback_context(
            source, "cold-pause", "context-handoff-1", "device:source-1",
            state="paused", position_ms=74000, playback_rate=1.25, client_seq=1,
        )
        feedback, = getDevicePlaybackStates("context-handoff-1")
        self.assertEqual(feedback["clientSeq"], 1)
        self.assertEqual(feedback["state"], "paused")
        self.assertEqual(feedback["positionMs"], 74000)
        self.assertEqual(feedback["appliedControlVersion"], 1)
        ack = self.get_ack(self.start_handoff(controller), "handoff-start-1")["payload"]
        prepare = next(m for m in self.get_messages(target) if m["action"] == "playback.prepare")
        self.assertEqual(prepare["payload"]["positionMs"], 74000)
        commit = self._static_commit(target, ack)
        self.assertEqual(commit["payload"]["positionMs"], 74000)
        self.assertEqual(commit["payload"]["playbackRate"], 1.25)
        sample = commit["payload"]["effectiveAtServerMs"] + 400
        self.complete_handoff(
            target, ack["handoffId"], commit, "cold-complete", position_ms=74500,
            overrides={"positionSampledAtServerMs": sample}, server_received_at_ms=sample,
        )
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["status"], "completed")
        self.assertEqual(getPlaybackContextState("context-handoff-1")["authorityClientId"], "target-1")

    def test_r21_resume_during_prepare_invalidates_pause(self):
        source, _, ack = self._start_static_handoff("paused", 74000)
        self.report_strict_playback_context(
            source, "resume", "context-handoff-1", "device:source-1",
            state="playing", position_ms=74000, client_seq=3,
        )
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")

    def test_r21_resume_after_commit_invalidates_late_proof(self):
        source, target, ack = self._start_static_handoff("paused", 74000)
        commit = self._static_commit(target, ack)
        self.report_strict_playback_context(
            source, "resume", "context-handoff-1", "device:source-1",
            state="playing", position_ms=74000, client_seq=3,
        )
        self.complete_handoff(target, ack["handoffId"], commit, "resume-late")
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")
        self.assertEqual(getPlaybackContextState("context-handoff-1")["authorityClientId"], "source-1")

    def test_r21_source_disconnect_after_commit_cancels_static_handoff(self):
        source, target, ack = self._start_static_handoff("paused", 74000)
        commit = self._static_commit(target, ack)
        source.disconnect(namespace="/emo")
        self.clients.remove(source)
        self.complete_handoff(target, ack["handoffId"], commit, "disconnected-late")
        handoff = getPlaybackHandoff(ack["handoffId"])
        self.assertEqual(handoff["status"], "cancelled")
        self.assertEqual(handoff["errorCode"], "source_disconnected")
        self.assertEqual(getPlaybackContextState("context-handoff-1")["authorityClientId"], "source-1")

    def test_r21_long_pause_is_frozen_through_commit_and_complete(self):
        source, target, ack = self._start_static_handoff("paused", 74000)
        self.report_strict_playback_context(
            source, "repeat", "context-handoff-1", "device:source-1",
            state="paused", position_ms=74000, client_seq=3,
        )
        commit = self._static_commit(target, ack)
        self.assertEqual(commit["payload"]["positionMs"], 74000)
        self.complete_handoff(target, ack["handoffId"], commit, "static-complete")
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["status"], "completed")

    def test_r21_stopped_zero_is_frozen(self):
        _, target, ack = self._start_static_handoff("stopped", 0)
        self.assertEqual(self._static_commit(target, ack)["payload"]["positionMs"], 0)

    def test_r21_seek_forward_before_commit_invalidates_pause(self):
        source, _, ack = self._start_static_handoff("paused", 74000)
        self.report_strict_playback_context(
            source, "seek-forward", "context-handoff-1", "device:source-1",
            state="paused", position_ms=75000, client_seq=3,
        )
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")

    def test_r21_seek_after_commit_invalidates_late_proof(self):
        source, target, ack = self._start_static_handoff("paused", 74000)
        commit = self._static_commit(target, ack)
        self.report_strict_playback_context(
            source, "seek-back", "context-handoff-1", "device:source-1",
            state="paused", position_ms=72000, client_seq=3,
        )
        self.complete_handoff(target, ack["handoffId"], commit, "static-late")
        self.assertEqual(getPlaybackHandoff(ack["handoffId"])["errorCode"], "source_changed")

    def test_success_uses_strict_settlement_schema_and_atomic_authority_switch(self):
        source, target, controller = self.connect_handoff_devices()

        start_messages = self.start_handoff(controller)
        start_ack = self.get_ack(start_messages, "handoff-start-1")
        target_messages = self.get_messages(target)
        prepare = next(
            message
            for message in target_messages
            if message["action"] == "playback.prepare"
        )

        self.assertEqual(
            set(start_ack["payload"]),
            {"action", "handoffId", "prepareId", "status", "controlVersion"},
        )
        self.assertEqual(start_ack["payload"]["status"], "preparing")
        self.assertEqual(start_ack["payload"]["controlVersion"], 1)
        source_generation = get_state().get_current_physical_generation(
            "alice",
            "source-1",
            "device:source-1",
        )
        target_generation = get_state().get_current_physical_generation(
            "alice",
            "target-1",
            "device:target-1",
        )
        persisted_handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(
            {
                field_name: persisted_handoff[field_name]
                for field_name in (
                    "sourceClientId",
                    "sourceDeviceSessionId",
                    "sourceConnectionNonce",
                    "sourceConnectionEpoch",
                    "targetClientId",
                    "targetDeviceSessionId",
                    "targetConnectionNonce",
                    "targetConnectionEpoch",
                )
            },
            {
                "sourceClientId": source_generation["clientId"],
                "sourceDeviceSessionId": source_generation["deviceSessionId"],
                "sourceConnectionNonce": source_generation["connectionNonce"],
                "sourceConnectionEpoch": 1,
                "targetClientId": target_generation["clientId"],
                "targetDeviceSessionId": target_generation["deviceSessionId"],
                "targetConnectionNonce": target_generation["connectionNonce"],
                "targetConnectionEpoch": 1,
            },
        )
        self.assertNotIn(source_generation["sid"], repr(persisted_handoff))
        self.assertNotIn(target_generation["sid"], repr(persisted_handoff))
        self.assertNotIn("requestId", prepare)
        self.assertEqual(
            set(prepare["payload"]),
            {
                "playbackContextId",
                "handoffId",
                "prepareId",
                "sourceClientId",
                "authorityClientId",
                "authorityDeviceSessionId",
                "deviceSessionId",
                "queueSongIds",
                "currentIndex",
                "trackId",
                "positionMs",
                "positionSampledAtServerMs",
                "playbackRate",
                "controlVersion",
                "sourceEpoch",
                "sourceVersion",
                "sourceQueueRevision",
                "timelineId",
            },
        )
        self.assertEqual(prepare["payload"]["deviceSessionId"], "device:target-1")
        self.assertEqual(prepare["payload"]["controlVersion"], 1)
        self.assertEqual(prepare["payload"]["sourceEpoch"], 1)
        self.assertEqual(prepare["payload"]["sourceVersion"], 1)
        self.assertEqual(prepare["payload"]["sourceQueueRevision"], 1)
        self.assertFalse(
            any(message["action"] == "playback.prepare" for message in self.get_messages(source))
        )

        ready_started_at_ms = int(time.time() * 1000)
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-1",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        ready_messages = self.get_messages(target)
        commit = next(
            message
            for message in ready_messages
            if message["action"] == "player.play"
        )
        committing = next(
            message
            for message in ready_messages
            if message["action"] == "playback.handoff.status"
        )

        self.assertFalse(
            any(message["action"] == "system.ack" for message in ready_messages)
        )
        self.assertEqual(
            set(commit["payload"]),
            {
                "playbackContextId",
                "handoffId",
                "controlVersion",
                "sourceClientId",
                "serverTimeMs",
                "effectiveAtServerMs",
                "positionMs",
                "playbackRate",
            },
        )
        self.assertEqual(commit["payload"]["controlVersion"], 2)
        self.assertEqual(commit["payload"]["playbackRate"], 1.0)
        self.assertGreaterEqual(
            commit["payload"]["effectiveAtServerMs"]
            - commit["payload"]["serverTimeMs"],
            250,
        )
        self.assertGreaterEqual(
            commit["payload"]["effectiveAtServerMs"] - ready_started_at_ms,
            250,
        )
        self.assertEqual(committing["payload"]["status"], "committing")
        self.get_messages(source)
        before_complete_context = getPlaybackContextState(
            "context-handoff-1"
        )

        target_complete_messages = self.complete_handoff(
            target,
            start_ack["payload"]["handoffId"],
            commit,
            "handoff-complete-1",
            position_ms=1500,
        )
        source_complete_messages = self.get_messages(source)
        controller_complete_messages = self.get_messages(controller)

        self.assertFalse(
            any(
                message["action"] == "system.ack"
                for message in target_complete_messages
            )
        )
        self.assertEqual(
            [message["action"] for message in source_complete_messages],
            [
                "playback.handoff.status",
                "playback.context.status",
                "playback.handoff.release",
            ],
        )
        release = source_complete_messages[-1]
        completed_status = source_complete_messages[0]
        self.assertEqual(
            {
                field_name: completed_status["payload"][field_name]
                for field_name in (
                    "newAuthorityClientId",
                    "newAuthorityDeviceSessionId",
                )
            },
            {
                "newAuthorityClientId": "target-1",
                "newAuthorityDeviceSessionId": "device:target-1",
            },
        )
        self.assertEqual(
            release["payload"],
            {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "instruction": "pause",
                "controlVersion": 2,
                "newAuthorityClientId": "target-1",
                "newAuthorityDeviceSessionId": "device:target-1",
            },
        )
        binding_events = [
            message
            for message in controller_complete_messages
            if message.get("action")
            == "playback.context.bindings.changed"
        ]
        self.assertEqual(
            [message["payload"] for message in binding_events],
            [
                {
                    "authorityClientId": "source-1",
                    "authorityDeviceSessionId": "device:source-1",
                },
                {
                    "authorityClientId": "target-1",
                    "authorityDeviceSessionId": "device:target-1",
                },
            ],
        )

        context = getPlaybackContextState("context-handoff-1")
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(context["authorityClientId"], "target-1")
        self.assertEqual(
            context["authorityDeviceSessionId"],
            "device:target-1",
        )
        self.assertEqual(context["positionMs"], 1500)
        self.assertEqual(context["controlVersion"], 2)
        self.assertEqual(context["version"], 2)
        self.assertEqual(context["epoch"], 2)
        self.assertEqual(
            context["queueRevision"],
            before_complete_context["queueRevision"],
        )
        self.assertEqual(handoff["status"], "completed")
        self.assertEqual(handoff["originClientId"], "controller-1")
        standby = getPlaybackContextState("context-handoff-target-idle")
        self.assertEqual(standby["lifecycle"], "closed")
        self.assertTrue(
            any(
                message["action"] == "playback.context.closed"
                and message["payload"]["playbackContextId"]
                == "context-handoff-target-idle"
                for message in target_complete_messages
            )
        )
        target_states = getDevicePlaybackStates("context-handoff-1")
        self.assertEqual(len(target_states), 1)
        self.assertEqual(target_states[0]["clientSeq"], 1)
        self.assertEqual(target_states[0]["appliedControlVersion"], 2)
        self.assertEqual(target_states[0]["contextEpoch"], 2)
        self.assertEqual(target_states[0]["deviceSessionId"], "device:target-1")
        self.assertEqual(target_states[0]["positionMs"], 1500)
        self.assertEqual(
            target_states[0]["positionSampledAtServerMs"],
            commit["payload"]["effectiveAtServerMs"],
        )
        self.assertEqual(target_states[0]["playbackRate"], 1.0)
        self.assertEqual(target_states[0]["queueIndex"], 0)
        completion_snapshot = handoff["snapshot"]
        self.assertEqual(
            completion_snapshot["newAuthorityDeviceSessionId"],
            "device:target-1",
        )
        self.assertEqual(
            completion_snapshot["handoffCompleteProof"]["clientSeq"],
            1,
        )
        self.assertNotIn(source_generation["sid"], repr(completion_snapshot))
        self.assertNotIn(target_generation["sid"], repr(completion_snapshot))

        replay_messages = self.complete_handoff(
            target,
            start_ack["payload"]["handoffId"],
            commit,
            "handoff-complete-1",
            position_ms=1500,
            server_received_at_ms=(
                commit["payload"]["effectiveAtServerMs"] + 3000
            ),
        )
        self.assertEqual(
            [message["action"] for message in replay_messages],
            ["playback.handoff.status", "playback.context.status"],
        )
        self.assertEqual(self.get_messages(source), [])
        self.assertFalse(
            any(
                message.get("action")
                == "playback.context.bindings.changed"
                for message in self.get_messages(controller)
            )
        )
        replayed_context = getPlaybackContextState("context-handoff-1")
        self.assertEqual(replayed_context["version"], 2)
        self.assertEqual(replayed_context["epoch"], 2)

        conflict_messages = self.complete_handoff(
            target,
            start_ack["payload"]["handoffId"],
            commit,
            "handoff-complete-conflicting-proof",
            position_ms=1499,
        )
        conflict = self.get_error(
            conflict_messages,
            "handoff-complete-conflicting-proof",
        )
        self.assertEqual(conflict["payload"]["code"], "client_sequence_conflict")
        self.assertEqual(conflict["payload"]["currentClientSeq"], 1)
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(getPlaybackContextState("context-handoff-1"), replayed_context)

    def test_status_reports_ordinary_pause_and_seek_after_handoff(self):
        _, target, controller = self.connect_handoff_devices()
        ack = self.get_ack(self.start_handoff(controller), "handoff-start-1")["payload"]
        target.emit("message", {
            "type": "event", "action": "playback.ready", "requestId": "ready",
            "payload": {
                "playbackContextId": "context-handoff-1", "handoffId": ack["handoffId"],
                "prepareId": ack["prepareId"], "deviceSessionId": "device:target-1", "ready": True,
            },
        }, namespace="/emo")
        commit = next(m for m in self.get_messages(target) if m["action"] == "player.play")
        self.complete_handoff(target, ack["handoffId"], commit, "complete")
        for seq, position in ((2, 1200), (3, 0)):
            request_id = "ordinary-%d" % seq
            target.emit("message", {
                "type": "event", "action": "playback.update", "requestId": request_id,
                "payload": {
                    "playbackContextId": "context-handoff-1", "deviceSessionId": "device:target-1",
                    "origin": "localUser", "executionStatus": "committed", "intentId": request_id,
                    "epoch": 2, "observedControlVersion": seq, "queueIndex": 0, "trackId": "song-1",
                    "state": "paused", "positionMs": position, "playbackRate": 1.0, "clientSeq": seq,
                    "positionSampledAtServerMs": int(time.time() * 1000),
                },
            }, namespace="/emo")
            self.assertFalse(any(m["action"] == "system.error" for m in self.get_messages(target)))
            controller.emit("message", {
                "type": "state", "action": "playback.context.status", "requestId": request_id,
                "payload": {"playbackContextId": "context-handoff-1"},
            }, namespace="/emo")
            status = self.get_direct_response(self.get_messages(controller), "playback.context.status", request_id)
            self.assertEqual(status["payload"]["playbackContext"]["controlVersion"], seq + 1)
            device, = status["payload"]["deviceStates"]
            self.assertEqual((device["appliedControlVersion"], device["state"], device["positionMs"]),
                             (seq + 1, "paused", position))

    def test_ready_rejects_payload_device_outside_frozen_current_target(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        self.get_messages(source)
        self.get_messages(controller)

        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-wrong-device",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:not-the-frozen-target",
                    "ready": True,
                },
            },
            namespace="/emo",
        )

        error = self.get_error(
            self.get_messages(target),
            "handoff-ready-wrong-device",
        )
        self.assertEqual(error["payload"]["code"], "forbidden")
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"])["status"],
            "preparing",
        )
        self.assertEqual(
            get_state().get_prepare(start_ack["payload"]["prepareId"])["status"],
            "preparing",
        )
        self.assertEqual(
            getPlaybackContextState("context-handoff-1")["authorityClientId"],
            "source-1",
        )
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_complete_requires_current_target_clock_gate_without_mutation(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-clock-complete",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": prepare["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        commit = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "player.play"
        )
        self.get_messages(source)
        self.get_messages(controller)
        state = get_state()
        target_sid = state.get_sid_for_client("target-1", user_name="alice")
        with state._lock:
            state._sessions[target_sid]["clockPingCount"] = 2
        before_context = getPlaybackContextState("context-handoff-1")
        before_handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        before_device_states = getDevicePlaybackStates("context-handoff-1")

        messages = self.complete_handoff(
            target,
            start_ack["payload"]["handoffId"],
            commit,
            "handoff-complete-clock-rejected",
        )

        error = self.get_error(messages, "handoff-complete-clock-rejected")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before_context)
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"]),
            before_handoff,
        )
        self.assertEqual(
            getDevicePlaybackStates("context-handoff-1"),
            before_device_states,
        )
        self.assertEqual(self.get_messages(source), [])

    def test_target_replacement_first_rejects_start_without_side_effects(self):
        source, target, controller = self.connect_handoff_devices()
        replacement = self.connect_handoff_replacement("target-1-first")
        self.get_messages(replacement)

        replacement_messages = self.register_handoff_replacement(
            replacement,
            "register-target-replacement-first",
            "target-1",
            "device:target-1-replacement",
        )
        self.clients.remove(target)
        before = getPlaybackContextState("context-handoff-1")
        response = self.start_handoff(
            controller,
            "handoff-start-after-target-replacement",
        )

        error = self.get_error(response, "handoff-start-after-target-replacement")
        self.assertEqual(error["payload"]["code"], "not_found")
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before)
        self.assertIsNone(
            getPlaybackHandoffByRequest(
                "alice",
                "controller-1",
                "handoff-start-after-target-replacement",
            )
        )
        self.assertFalse(
            any(message["action"] == "system.ack" for message in response)
        )
        self.assertFalse(
            any(
                message["action"] == "playback.prepare"
                for message in replacement_messages
            )
        )
        self.assertFalse(target.is_connected(namespace="/emo"))

    def test_handoff_start_finishes_before_real_target_replacement_swap(self):
        _source, target, controller = self.connect_handoff_devices()
        replacement = self.connect_handoff_replacement("target-1-control-first")
        self.get_messages(replacement)
        state = get_state()
        old_target_sid = state.get_sid_for_client("target-1", user_name="alice")

        replacement_trying = threading.Event()
        replacement_entered = threading.Event()
        release_start = threading.Event()
        start_result = []
        start_errors = []
        replacement_result = []
        replacement_errors = []
        prepare_deliveries = []
        real_lifecycle = emo_ws.strictPhysicalGenerationLockSet
        real_send_prepare = emo_ws._send_playback_prepare
        real_emit = emo_ws._emit_message
        replacement_thread = None

        def observed_lifecycle(keys):
            @contextmanager
            def observed():
                is_replacement = threading.current_thread() is replacement_thread
                if is_replacement:
                    replacement_trying.set()
                with real_lifecycle(keys):
                    if is_replacement:
                        replacement_entered.set()
                    yield

            return observed()

        def register_replacement():
            try:
                replacement_result.extend(
                    self.register_handoff_replacement(
                        replacement,
                        "register-target-control-first",
                        "target-1",
                        "device:target-1-replacement",
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                replacement_errors.append(exc)

        replacement_thread = threading.Thread(target=register_replacement)

        def observed_emit(message, sid=None, *args, **kwargs):
            if message.get("action") == "playback.prepare":
                prepare_deliveries.append((message, sid))
            return real_emit(message, sid, *args, **kwargs)

        def send_prepare_then_hold(prepare, payload):
            result = real_send_prepare(prepare, payload)
            replacement_thread.start()
            if not replacement_trying.wait(1):
                raise RuntimeError("replacement did not reach handoff lifecycle lock")
            if not release_start.wait(2):
                raise RuntimeError("handoff replacement test window was not released")
            return result

        def run_start():
            try:
                start_result.extend(
                    self.start_handoff(
                        controller,
                        "handoff-start-target-control-first",
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                start_errors.append(exc)

        start_thread = threading.Thread(target=run_start)
        with mock.patch.object(
            emo_ws,
            "strictPhysicalGenerationLockSet",
            side_effect=observed_lifecycle,
        ), mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=observed_emit,
        ), mock.patch.object(
            emo_ws,
            "_send_playback_prepare",
            side_effect=send_prepare_then_hold,
        ):
            start_thread.start()
            self.assertTrue(replacement_trying.wait(2))
            self.assertFalse(replacement_entered.is_set())
            release_start.set()
            start_thread.join(2)
            replacement_thread.join(2)

        self.assertFalse(start_thread.is_alive())
        self.assertFalse(replacement_thread.is_alive())
        self.assertEqual(start_errors, [])
        self.assertEqual(replacement_errors, [])
        self.assertTrue(replacement_entered.is_set())
        self.clients.remove(target)
        start_ack = self.get_ack(
            start_result,
            "handoff-start-target-control-first",
        )
        self.assertEqual(
            [sid for message, sid in prepare_deliveries if message["action"] == "playback.prepare"],
            [old_target_sid],
        )
        self.assertFalse(
            any(
                message["action"] == "playback.prepare"
                for message in replacement_result
            )
        )
        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "failed")
        self.assertEqual(persisted["errorCode"], "target_disconnected")
        self.assertEqual(
            state.get_current_physical_generation(
                "alice",
                "target-1",
                "device:target-1-replacement",
            )["sid"],
            state.get_sid_for_client("target-1", user_name="alice"),
        )

    def test_handoff_target_requires_three_current_connection_pings(self):
        _source, target, controller = self.connect_handoff_devices()
        state = get_state()
        target_sid = state.get_sid_for_client("target-1", user_name="alice")
        with state._lock:
            state._sessions[target_sid]["clockPingCount"] = 2
            state._sessions[target_sid]["lastClockPingAtMs"] = int(
                time.time() * 1000
            )

        rejected = self.start_handoff(
            controller,
            request_id="handoff-clock-rejected",
        )
        error = next(
            message
            for message in rejected
            if message["action"] == "system.error"
        )
        self.assertEqual(error["payload"]["code"], "conflict")

        target.emit(
            "message",
            {
                "type": "system",
                "action": "system.ping",
                "requestId": "handoff-clock-third",
                "payload": {},
            },
            namespace="/emo",
        )
        self.get_messages(target)
        accepted = self.start_handoff(
            controller,
            request_id="handoff-clock-accepted",
        )
        self.get_ack(accepted, "handoff-clock-accepted")

    def test_idle_source_returns_queue_required_with_source_cursors(self):
        source, _, controller = self.connect_handoff_devices()
        idle = "context-handoff-target-idle"
        messages = self.start_handoff(
            controller, target_client_id="source-1", playback_context_id=idle,
        )
        payload = self.get_error(messages, "handoff-start-1")["payload"]
        self.assertEqual(payload["code"], "queue_required")
        self.assertEqual(payload["playbackContextId"], idle)
        for key in ("currentControlVersion", "currentQueueRevision", "currentVersion", "currentEpoch"):
            self.assertEqual(payload[key], 1)
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(source)))

    def test_idle_target_with_pending_queue_replacement_cannot_be_retired(self):
        _, target, controller = self.connect_handoff_devices()
        idle = "context-handoff-target-idle"
        controller.emit("message", {
            "type": "command", "action": "queue.playItem", "requestId": "pending-selection",
            "payload": {"playbackContextId": idle, "queueIndex": 0, "queueSongIds": ["new-song"],
                        "baseQueueRevision": 1, "baseControlVersion": 1},
        }, namespace="/emo")
        self.get_ack(self.get_messages(controller), "pending-selection")
        self.assertEqual(getPlaybackContextState(idle)["state"], "idle")
        error = self.get_error(self.start_handoff(controller), "handoff-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(emo_ws.getPlaybackControlTransaction(idle, 1, 2)["status"], "pending")
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))
        self.assertFalse(getActivePlaybackHandoffs("context-handoff-1"))

    def test_reconnected_source_must_report_its_own_playback_before_start(self):
        source, target, controller = self.connect_handoff_devices()
        replacement = self.connect_device(
            "alice", "Alic3", "source-1", "device:source-1", ["player"],
            capabilities={"effectiveAtPlayback": True},
        )
        self.assertFalse(source.is_connected(namespace="/emo"))
        self.clients.remove(source)
        error = self.get_error(self.start_handoff(controller), "handoff-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertIn("earlier connection", error["payload"]["message"])
        self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))
        self.report_strict_playback_context(
            replacement, "fresh-source", "context-handoff-1", "device:source-1",
            state="playing", position_ms=1600, client_seq=1,
        )
        self.get_ack(self.start_handoff(controller, "fresh-start"), "fresh-start")

    def test_target_missing_pause_or_seek_reports_capability_required(self):
        _, _, controller = self.connect_handoff_devices()
        for missing in ("canPause", "canSeek"):
            with self.subTest(missing=missing):
                target_id = "without-" + missing
                target = self.connect_device(
                    "alice", "Alic3", target_id, "device:" + target_id, ["player"],
                    capabilities={"effectiveAtPlayback": True, "playbackPrepare": True, missing: False},
                )
                messages = self.start_handoff(controller, missing, target_client_id=target_id)
                error = self.get_error(messages, missing)
                self.assertEqual(error["payload"]["code"], "capability_required")
                self.assertFalse(any(m["action"] == "playback.prepare" for m in self.get_messages(target)))

    def test_restorable_player_with_a_paused_queue_can_receive_handoff(self):
        _, _, controller = self.connect_handoff_devices()
        target = self.connect_authenticated_client("alice", "Alic3", "login-desktop")
        registration = self.register_device(target, "register-desktop", {
            "clientId": "desktop", "deviceSessionId": "device:desktop",
            "roles": ["player", "controller"], "handoffRestoreVersion": 1,
            "capabilities": {"playbackContextV2": True, "effectiveAtPlayback": True,
                             "playbackPrepare": True},
        })
        ack = self.get_ack(registration, "register-desktop")["payload"]
        self.assertEqual(ack["strictV2"]["protocolVersion"], "2.12.0")
        self.assertEqual(ack["handoffRestoreVersion"], 1)
        for i in range(3):
            target.emit("message", {
                "type": "system", "action": "system.ping", "requestId": f"desktop-ping-{i}",
                "payload": {},
            }, namespace="/emo")
        self.ensure_playback_context(
            target, "desktop-queue", "context-desktop", "device:desktop",
            queue_song_ids=["first", "second"], current_index=1, state="paused", position_ms=3100,
        )
        start = self.start_handoff(controller, target_client_id="desktop")
        handoff_id = self.get_ack(start, "handoff-start-1")["payload"]["handoffId"]
        snapshot = getPlaybackHandoff(handoff_id)["snapshot"]
        self.assertEqual(snapshot["targetStandbyPlaybackContextId"], "context-desktop")
        self.assertEqual(snapshot["targetRestoreControlVersion"], 1)
        self.assertEqual(getPlaybackContextState("context-desktop")["lifecycle"], "active")
        prepare = next(m for m in self.get_messages(target) if m["action"] == "playback.prepare")
        self.assertEqual(prepare["payload"]["deviceSessionId"], "device:desktop")

    def test_start_rejects_target_context_that_is_no_longer_idle(self):
        source, target, controller = self.connect_handoff_devices()
        target.emit(
            "message",
            {
                "type": "state",
                "action": "queue.context.sync",
                "requestId": "target-queue-before-handoff",
                "payload": {
                    "playbackContextId": "context-handoff-target-idle",
                    "deviceSessionId": "device:target-1",
                    "queueSongIds": ["target-song-1"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "positionSampledAtServerMs": int(time.time() * 1000),
                    "baseQueueRevision": 1,
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        self.get_ack(
            self.get_messages(target),
            "target-queue-before-handoff",
        )

        first_error = self.get_error(
            self.start_handoff(controller, "handoff-target-busy-1"),
            "handoff-target-busy-1",
        )
        second_error = self.get_error(
            self.start_handoff(controller, "handoff-target-busy-2"),
            "handoff-target-busy-2",
        )

        self.assertEqual(first_error["payload"]["code"], "conflict")
        self.assertEqual(second_error["payload"]["code"], "conflict")
        self.assertEqual(
            getPlaybackContextState("context-handoff-1")["authorityClientId"],
            "source-1",
        )
        self.assertEqual(
            getPlaybackContextState("context-handoff-target-idle")["lifecycle"],
            "active",
        )
        self.assertFalse(get_state()._handoffs)
        self.get_messages(source)

    def test_complete_push_failure_preserves_commit_and_replays_confirmation(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        self.get_messages(source)
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-before-push-failure",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": prepare["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        commit = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "player.play"
        )
        self.get_messages(source)
        self.get_messages(controller)
        complete_request = {
            "type": "event",
            "action": "playback.handoff.complete",
            "requestId": "handoff-complete-push-failure",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "deviceSessionId": "device:target-1",
                "queueIndex": 0,
                "trackId": "song-1",
                "state": "playing",
                "positionMs": 1800,
                "positionSampledAtServerMs": commit["payload"][
                    "effectiveAtServerMs"
                ],
                "playbackRate": commit["payload"]["playbackRate"],
                "appliedControlVersion": commit["payload"]["controlVersion"],
                "clientSeq": 1,
            },
        }
        settled_before_push = []

        def fail_after_settlement(*_args, **_kwargs):
            settled_before_push.append(
                any(
                    cached_request_id == complete_request["requestId"]
                    and entry.result is not None
                    for (_nonce, cached_request_id), entry
                    in strict_request_cache._entries.items()
                )
            )
            raise RuntimeError("injected handoff status emit failure")

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_status",
            side_effect=fail_after_settlement,
        ):
            with mock.patch(
                "supysonic.emo.legacy_ws._server_time_ms",
                return_value=commit["payload"]["effectiveAtServerMs"],
            ):
                target.emit("message", complete_request, namespace="/emo")

        self.assertEqual(settled_before_push, [True])
        first_target_messages = self.get_messages(target)
        self.assertFalse(
            any(
                message["action"] == "system.error"
                for message in first_target_messages
            )
        )
        self.assertTrue(
            any(
                message["action"] == "playback.context.status"
                for message in first_target_messages
            )
        )
        source_messages = self.get_messages(source)
        self.assertEqual(
            [message["action"] for message in source_messages],
            ["playback.context.status", "playback.handoff.release"],
        )
        context = getPlaybackContextState("context-handoff-1")
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(context["authorityClientId"], "target-1")
        self.assertEqual(context["positionMs"], 1800)
        self.assertEqual(context["version"], 2)
        self.assertEqual(handoff["status"], "completed")

        with mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=commit["payload"]["effectiveAtServerMs"],
        ):
            target.emit("message", complete_request, namespace="/emo")
        replay_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in replay_messages],
            ["playback.handoff.status", "playback.context.status"],
        )
        self.assertEqual(
            replay_messages[0]["payload"]["status"],
            "completed",
        )
        self.assertEqual(
            replay_messages[1]["payload"]["playbackContext"][
                "authorityClientId"
            ],
            "target-1",
        )
        self.assertEqual(self.get_messages(source), [])

    def test_same_source_target_retry_reuses_handoff_and_prepare(self):
        _source, target, controller = self.connect_handoff_devices()

        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        first_prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        retry_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-retry"),
            "handoff-start-retry",
        )

        self.assertEqual(
            retry_ack["payload"]["handoffId"],
            first_ack["payload"]["handoffId"],
        )
        self.assertEqual(
            retry_ack["payload"]["prepareId"],
            first_prepare["payload"]["prepareId"],
        )
        self.assertEqual(self.get_messages(target), [])

    def test_active_handoff_retry_with_different_target_device_is_rejected_without_mutation(self):
        source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        self.get_messages(target)
        handoff_id = first_ack["payload"]["handoffId"]
        prepare_id = first_ack["payload"]["prepareId"]
        before_context = getPlaybackContextState("context-handoff-1")
        before_handoff = getPlaybackHandoff(handoff_id)
        before_prepare = get_state().get_prepare(prepare_id)
        before_handoffs = getActivePlaybackHandoffs("context-handoff-1")

        with mock.patch.object(
            emo_ws,
            "_rebuild_handoff_prepare_if_missing",
            wraps=emo_ws._rebuild_handoff_prepare_if_missing,
        ) as rebuild_prepare, mock.patch.object(
            emo_ws,
            "_expire_stale_handoff",
            wraps=emo_ws._expire_stale_handoff,
        ) as expire_handoff:
            retry_messages = self.start_handoff(
                controller,
                "handoff-start-different-device",
                target_device_session_id="device:target-2",
            )

        error = self.get_error(retry_messages, "handoff-start-different-device")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(
            {
                field_name: error["payload"][field_name]
                for field_name in (
                    "playbackContextId",
                    "currentEpoch",
                    "currentVersion",
                    "currentQueueRevision",
                    "currentControlVersion",
                )
            },
            {
                "playbackContextId": "context-handoff-1",
                "currentEpoch": before_context["epoch"],
                "currentVersion": before_context["version"],
                "currentQueueRevision": before_context["queueRevision"],
                "currentControlVersion": before_context["controlVersion"],
            },
        )
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before_context)
        self.assertEqual(getPlaybackHandoff(handoff_id), before_handoff)
        self.assertEqual(get_state().get_prepare(prepare_id), before_prepare)
        self.assertEqual(
            getActivePlaybackHandoffs("context-handoff-1"),
            before_handoffs,
        )
        rebuild_prepare.assert_not_called()
        expire_handoff.assert_not_called()
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(target), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_active_handoff_retry_with_different_base_control_version_is_rejected_without_mutation(self):
        source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        self.get_messages(target)
        handoff_id = first_ack["payload"]["handoffId"]
        prepare_id = first_ack["payload"]["prepareId"]
        before_context = getPlaybackContextState("context-handoff-1")
        before_handoff = getPlaybackHandoff(handoff_id)
        before_prepare = get_state().get_prepare(prepare_id)
        before_handoffs = getActivePlaybackHandoffs("context-handoff-1")

        with mock.patch.object(
            emo_ws,
            "_rebuild_handoff_prepare_if_missing",
            wraps=emo_ws._rebuild_handoff_prepare_if_missing,
        ) as rebuild_prepare, mock.patch.object(
            emo_ws,
            "_expire_stale_handoff",
            wraps=emo_ws._expire_stale_handoff,
        ) as expire_handoff:
            retry_messages = self.start_handoff(
                controller,
                "handoff-start-different-base",
                base_control_version=2,
            )

        error = self.get_error(retry_messages, "handoff-start-different-base")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before_context)
        self.assertEqual(getPlaybackHandoff(handoff_id), before_handoff)
        self.assertEqual(get_state().get_prepare(prepare_id), before_prepare)
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), before_handoffs)
        rebuild_prepare.assert_not_called()
        expire_handoff.assert_not_called()
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(target), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_active_handoff_retry_from_wrong_user_is_rejected_without_mutation(self):
        source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        for client in (source, target, controller):
            self.get_messages(client)

        bob_controller = self.connect_device(
            "bob",
            "B0b",
            "bob-controller-1",
            "device:bob-controller-1",
            ["controller"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        self.get_messages(bob_controller)
        before_context = getPlaybackContextState("context-handoff-1")
        before_handoff = getPlaybackHandoff(first_ack["payload"]["handoffId"])
        before_prepare = get_state().get_prepare(first_ack["payload"]["prepareId"])
        before_handoffs = getActivePlaybackHandoffs("context-handoff-1")

        bob_controller.emit(
            "message",
            {
                "type": "command",
                "action": "playback.handoff.start",
                "requestId": "handoff-start-wrong-user",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "targetClientId": "target-1",
                    "targetDeviceSessionId": "device:target-1",
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        error = self.get_error(
            self.get_messages(bob_controller),
            "handoff-start-wrong-user",
        )
        self.assertEqual(error["payload"]["code"], "not_found")
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before_context)
        self.assertEqual(
            getPlaybackHandoff(first_ack["payload"]["handoffId"]),
            before_handoff,
        )
        self.assertEqual(
            get_state().get_prepare(first_ack["payload"]["prepareId"]),
            before_prepare,
        )
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), before_handoffs)
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(target), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_active_handoff_retry_from_stale_requester_generation_is_rejected_without_mutation(self):
        source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        for client in (source, target, controller):
            self.get_messages(client)
        before_context = getPlaybackContextState("context-handoff-1")
        before_handoff = getPlaybackHandoff(first_ack["payload"]["handoffId"])
        before_prepare = get_state().get_prepare(first_ack["payload"]["prepareId"])
        before_handoffs = getActivePlaybackHandoffs("context-handoff-1")
        stale_client = {
            "userName": "alice",
            "clientId": "controller-1",
            "deviceSessionId": "device:controller-old",
        }
        controller_sid = get_state().get_sid_for_client(
            "controller-1",
            user_name="alice",
        )
        registered_controller = get_state().get_client_for_sid(controller_sid)
        client_lookups = iter((registered_controller, stale_client))

        def resolve_requester_client(_sid):
            return next(client_lookups, stale_client)

        with mock.patch.object(
            get_state(),
            "get_client_for_sid",
            side_effect=resolve_requester_client,
        ), mock.patch.object(
            emo_ws,
            "_expire_stale_handoff",
            wraps=emo_ws._expire_stale_handoff,
        ) as expire_handoff:
            retry_messages = self.start_handoff(
                controller,
                "handoff-start-stale-requester",
            )

        error = self.get_error(retry_messages, "handoff-start-stale-requester")
        self.assertEqual(error["payload"]["code"], "forbidden")
        self.assertEqual(getPlaybackContextState("context-handoff-1"), before_context)
        self.assertEqual(
            getPlaybackHandoff(first_ack["payload"]["handoffId"]),
            before_handoff,
        )
        self.assertEqual(
            get_state().get_prepare(first_ack["payload"]["prepareId"]),
            before_prepare,
        )
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), before_handoffs)
        expire_handoff.assert_not_called()
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(target), [])

    def test_equivalent_retry_after_source_progress_reuses_active_handoff(self):
        source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        self.get_messages(target)

        progress_messages = self.report_strict_playback_context(
            source,
            "handoff-source-progress",
            "context-handoff-1",
            "device:source-1",
            state="playing",
            position_ms=1500,
            client_seq=2,
        )
        self.assertFalse(
            any(message["action"] == "system.error" for message in progress_messages)
        )
        self.get_messages(controller)

        retry_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-after-progress"),
            "handoff-start-after-progress",
        )
        self.assertEqual(
            retry_ack["payload"]["handoffId"],
            first_ack["payload"]["handoffId"],
        )
        self.assertEqual(self.get_messages(target), [])

    def test_duplicate_start_rebuilds_prepare_without_reenqueue(self):
        _source, target, controller = self.connect_handoff_devices()
        first_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-first"),
            "handoff-start-first",
        )
        first_prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        ws_state = get_state()
        with ws_state._lock:
            ws_state._pending_prepares.pop(
                first_ack["payload"]["prepareId"],
                None,
            )

        retry_ack = self.get_ack(
            self.start_handoff(controller, "handoff-start-rebuilt"),
            "handoff-start-rebuilt",
        )

        self.assertEqual(
            retry_ack["payload"]["handoffId"],
            first_ack["payload"]["handoffId"],
        )
        self.assertEqual(
            retry_ack["payload"]["prepareId"],
            first_prepare["payload"]["prepareId"],
        )
        self.assertEqual(self.get_messages(target), [])
        rebuilt = ws_state.get_prepare(first_ack["payload"]["prepareId"])
        self.assertIsNotNone(rebuilt)
        self.assertEqual(
            rebuilt["expiresAtMs"],
            getPlaybackHandoff(first_ack["payload"]["handoffId"])[
                "prepareExpiresAtMs"
            ],
        )

    def test_duplicate_and_late_ready_do_not_reenqueue_commit(self):
        _source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )

        def send_ready(request_id):
            target.emit(
                "message",
                {
                    "type": "event",
                    "action": "playback.ready",
                    "requestId": request_id,
                    "payload": {
                        "playbackContextId": "context-handoff-1",
                        "handoffId": start_ack["payload"]["handoffId"],
                        "prepareId": prepare["payload"]["prepareId"],
                        "deviceSessionId": "device:target-1",
                        "ready": True,
                    },
                },
                namespace="/emo",
            )
            return self.get_messages(target)

        first_messages = send_ready("handoff-ready-first")
        retry = self.start_handoff(controller, "retry-after-commit")
        self.assertEqual(self.get_ack(retry, "retry-after-commit")["payload"], start_ack["payload"])
        self.assertEqual(self.get_messages(target), [])
        self.assertEqual(
            sum(
                message["action"] == "player.play"
                for message in first_messages
            ),
            1,
        )
        duplicate_messages = send_ready("handoff-ready-duplicate")
        self.assertEqual(
            [message["action"] for message in duplicate_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(
            get_state().get_prepare(prepare["payload"]["prepareId"])["status"],
            "committed",
        )

        ws_state = get_state()
        with ws_state._lock:
            ws_state._pending_prepares.pop(
                prepare["payload"]["prepareId"],
                None,
            )
        late_messages = send_ready("handoff-ready-late")

        self.assertEqual(
            [message["action"] for message in late_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(
            late_messages[0]["payload"]["status"],
            "committing",
        )
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(handoff["status"], "committed")
        self.assertEqual(
            sum(
                message["action"] == "player.play"
                for message in duplicate_messages + late_messages
            ),
            0,
        )

    def test_start_prepare_enqueue_failure_is_terminal_without_ack(self):
        _source, target, controller = self.connect_handoff_devices()

        with mock.patch(
            "supysonic.emo.legacy_ws._send_playback_prepare",
            side_effect=RuntimeError("injected prepare emit failure"),
        ):
            first_messages = self.start_handoff(controller)

        error = self.get_error(first_messages, "handoff-start-1")
        self.assertEqual(error["payload"]["code"], "internal_error")
        target_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel"],
        )
        self.assertEqual(
            target_messages[0]["payload"]["reason"],
            "prepare_failed",
        )
        self.assertEqual(target_messages[0]["payload"]["controlVersion"], 1)
        handoffs = getActivePlaybackHandoffs("context-handoff-1")
        self.assertEqual(handoffs, [])
        handoff = getPlaybackHandoffByRequest(
            "alice",
            "controller-1",
            "handoff-start-1",
        )
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "prepare_failed")
        self.assertEqual(handoff["controlVersion"], 2)
        self.assertEqual(
            getPlaybackContextState("context-handoff-1")["controlVersion"],
            1,
        )

        retry_messages = self.start_handoff(controller)
        retry_error = self.get_error(retry_messages, "handoff-start-1")
        self.assertEqual(retry_error["payload"]["code"], "internal_error")
        self.assertEqual(self.get_messages(target), [])

    def test_start_ack_emit_failure_still_sends_one_prepare_and_replays_ack(self):
        _source, target, controller = self.connect_handoff_devices()
        request_id = "handoff-start-ack-failure"
        real_emit = socketio.emit

        def fail_start_ack(event, message, **kwargs):
            if (
                message["action"] == "system.ack"
                and message.get("requestId") == request_id
            ):
                raise RuntimeError("injected handoff start ACK failure")
            return real_emit(event, message, **kwargs)

        with mock.patch.object(
            socketio,
            "emit",
            side_effect=fail_start_ack,
        ):
            first_messages = self.start_handoff(
                controller,
                request_id=request_id,
            )

        self.assertEqual(first_messages, [])
        target_messages = self.get_messages(target)
        prepare = next(
            message
            for message in target_messages
            if message["action"] == "playback.prepare"
        )
        handoff = getPlaybackHandoff(prepare["payload"]["handoffId"])
        self.assertEqual(handoff["status"], "preparing")

        replay_messages = self.start_handoff(
            controller,
            request_id=request_id,
        )
        replay_ack = self.get_ack(replay_messages, request_id)
        self.assertEqual(
            replay_ack["payload"]["handoffId"],
            prepare["payload"]["handoffId"],
        )
        self.assertEqual(
            replay_ack["payload"]["prepareId"],
            prepare["payload"]["prepareId"],
        )
        self.assertEqual(self.get_messages(target), [])

    def test_ready_commit_enqueue_failure_replays_failed_confirmation(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        self.get_messages(source)
        ready_request = {
            "type": "event",
            "action": "playback.ready",
            "requestId": "handoff-ready-commit-push-failure",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "prepareId": prepare["payload"]["prepareId"],
                "deviceSessionId": "device:target-1",
                "ready": True,
            },
        }
        settled_before_push = []

        def fail_after_settlement(*_args, **_kwargs):
            settled_before_push.append(
                any(
                    cached_request_id == ready_request["requestId"]
                    and entry.result is not None
                    for (_nonce, cached_request_id), entry
                    in strict_request_cache._entries.items()
                )
            )
            raise RuntimeError("injected commit emit failure")

        with mock.patch(
            "supysonic.emo.legacy_ws._send_strict_handoff_commit",
            side_effect=fail_after_settlement,
        ):
            target.emit("message", ready_request, namespace="/emo")

        self.assertEqual(settled_before_push, [False])
        ready_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in ready_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertEqual(ready_messages[0]["type"], "event")
        self.assertEqual(ready_messages[0]["payload"]["reason"], "commit_failed")
        self.assertEqual(ready_messages[0]["payload"]["controlVersion"], 1)
        self.assertEqual(ready_messages[1]["payload"]["status"], "failed")
        self.assertEqual(
            ready_messages[1]["payload"]["errorCode"],
            "commit_failed",
        )
        self.assertFalse(
            any(message["action"] == "player.play" for message in ready_messages)
        )
        context = getPlaybackContextState("context-handoff-1")
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "commit_failed")
        self.assertEqual(
            get_state().get_prepare(prepare["payload"]["prepareId"])["status"],
            "failed",
        )
        self.assertEqual(context["controlVersion"], 1)

        self.get_messages(source)
        self.get_messages(controller)
        target.emit("message", ready_request, namespace="/emo")
        replay_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in replay_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(replay_messages[0]["payload"]["status"], "failed")
        self.assertEqual(self.get_messages(source), [])

    def test_start_requires_controller_and_target_prepare_capabilities(self):
        source, _target, controller = self.connect_handoff_devices()

        source.emit(
            "message",
            {
                "type": "command",
                "action": "playback.handoff.start",
                "requestId": "handoff-start-player",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "targetClientId": "target-1",
                    "targetDeviceSessionId": "device:target-1",
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        role_error = self.get_error(
            self.get_messages(source),
            "handoff-start-player",
        )

        weak_target = self.connect_device(
            "alice",
            "Alic3",
            "weak-target-1",
            "device:weak-target-1",
            ["player"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        self.get_messages(weak_target)
        capability_error = self.get_error(
            self.start_handoff(
                controller,
                "handoff-start-weak-target",
                target_client_id="weak-target-1",
            ),
            "handoff-start-weak-target",
        )

        bob_target = self.connect_device(
            "bob",
            "B0b",
            "bob-target-1",
            "device:bob-target-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "playbackPrepare": True,
                "effectiveAtPlayback": True,
            },
        )
        self.get_messages(bob_target)
        cross_user_error = self.get_error(
            self.start_handoff(
                controller,
                "handoff-start-cross-user",
                target_client_id="bob-target-1",
            ),
            "handoff-start-cross-user",
        )

        self.assertEqual(role_error["payload"]["code"], "forbidden")
        self.assertEqual(
            capability_error["payload"]["code"],
            "capability_required",
        )
        self.assertEqual(cross_user_error["payload"]["code"], "forbidden")

    def test_source_requires_can_pause(self):
        source = self.connect_device(
            "alice",
            "Alic3",
            "source-1",
            "device:source-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "canPause": False,
            },
        )
        target = self.connect_device(
            "alice",
            "Alic3",
            "target-1",
            "device:target-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "playbackPrepare": True,
                "effectiveAtPlayback": True,
            },
        )
        controller = self.connect_device(
            "alice",
            "Alic3",
            "controller-1",
            "device:controller-1",
            ["controller"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        for client in (source, target, controller):
            self.get_messages(client)
        self.ensure_playback_context(
            source,
            "context-create-no-pause",
            playback_context_id="context-handoff-1",
            device_session_id="device:source-1",
        )
        self.get_messages(controller)

        error = self.get_error(
            self.start_handoff(controller, "handoff-start-no-pause"),
            "handoff-start-no-pause",
        )

        self.assertEqual(error["payload"]["code"], "capability_required")

    def test_ready_false_is_event_confirmed_failed_status(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)

        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-failed",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": False,
                    "errorCode": "decoder_unavailable",
                    "errorMessage": "Decoder unavailable",
                },
            },
            namespace="/emo",
        )
        target_messages = self.get_messages(target)
        failed_status = next(
            message
            for message in target_messages
            if message["action"] == "playback.handoff.status"
        )

        self.assertFalse(
            any(message["action"] == "system.ack" for message in target_messages)
        )
        self.assertEqual(failed_status["payload"]["status"], "failed")
        self.assertEqual(
            failed_status["payload"]["errorCode"],
            "decoder_unavailable",
        )
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "decoder_unavailable")
        self.assertTrue(
            any(
                message["action"] == "playback.handoff.status"
                for message in self.get_messages(source)
            )
        )

    def test_ready_false_cancel_push_failure_replays_failed_confirmation(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        self.get_messages(source)
        self.get_messages(controller)
        ready_request = {
            "type": "event",
            "action": "playback.ready",
            "requestId": "handoff-ready-failed-push-failure",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "prepareId": start_ack["payload"]["prepareId"],
                "deviceSessionId": "device:target-1",
                "ready": False,
                "errorCode": "decoder_unavailable",
                "errorMessage": "Decoder unavailable",
            },
        }
        settled_before_push = []

        def fail_after_settlement(*_args, **_kwargs):
            settled_before_push.append(
                any(
                    cached_request_id == ready_request["requestId"]
                    and entry.result is not None
                    for (_nonce, cached_request_id), entry
                    in strict_request_cache._entries.items()
                )
            )
            raise RuntimeError("injected cancel emit failure")

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_cancel",
            side_effect=fail_after_settlement,
        ):
            target.emit("message", ready_request, namespace="/emo")

        self.assertEqual(settled_before_push, [True])
        target_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(target_messages[0]["payload"]["status"], "failed")
        self.assertEqual(
            target_messages[0]["payload"]["errorCode"],
            "decoder_unavailable",
        )
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "decoder_unavailable")

        self.get_messages(source)
        self.get_messages(controller)
        target.emit("message", ready_request, namespace="/emo")
        replay_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in replay_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(replay_messages[0]["payload"]["status"], "failed")
        self.assertEqual(self.get_messages(source), [])

    def test_cancel_is_idempotent_action_ack_and_terminal_push(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)

        cancel_request = {
            "type": "command",
            "action": "playback.handoff.cancel",
            "requestId": "handoff-cancel-1",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "reason": "user_cancelled",
            },
        }
        controller.emit("message", cancel_request, namespace="/emo")
        controller_messages = self.get_messages(controller)
        self.assertEqual(
            [message["action"] for message in controller_messages],
            ["system.ack"],
        )
        cancel_ack = self.get_ack(controller_messages, "handoff-cancel-1")
        target_messages = self.get_messages(target)
        cancel_push = next(
            message
            for message in target_messages
            if message["action"] == "playback.handoff.cancel"
        )
        status_push = next(
            message
            for message in target_messages
            if message["action"] == "playback.handoff.status"
        )

        self.assertEqual(cancel_ack["payload"], {"action": "playback.handoff.cancel"})
        self.assertEqual(cancel_push["type"], "event")
        self.assertEqual(status_push["payload"]["status"], "cancelled")
        self.assertEqual(
            cancel_push["payload"],
            {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "reason": "user_cancelled",
                "controlVersion": 1,
            },
        )
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertEqual(
            [message["action"] for message in self.get_messages(source)],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )

        retry_request = dict(cancel_request)
        retry_request["requestId"] = "handoff-cancel-2"
        controller.emit("message", retry_request, namespace="/emo")
        retry_messages = self.get_messages(controller)
        retry_ack = self.get_ack(retry_messages, "handoff-cancel-2")
        self.assertEqual(retry_ack["payload"], {"action": "playback.handoff.cancel"})
        self.assertEqual(len(retry_messages), 1)
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"])["status"],
            "cancelled",
        )

    def test_target_commit_failed_cancel_is_failed_idempotent_and_terminal(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        ready_request = {
            "type": "event",
            "action": "playback.ready",
            "requestId": "handoff-ready-before-client-commit-failure",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "prepareId": prepare["payload"]["prepareId"],
                "deviceSessionId": "device:target-1",
                "ready": True,
            },
        }
        target.emit("message", ready_request, namespace="/emo")
        ready_messages = self.get_messages(target)
        commit = next(
            message
            for message in ready_messages
            if message["action"] == "player.play"
        )
        for client in (source, controller):
            self.get_messages(client)

        cancel_request = {
            "type": "command",
            "action": "playback.handoff.cancel",
            "requestId": "handoff-cancel-commit-failed",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "reason": "commit_failed",
                "errorCode": "commit_failed",
                "errorMessage": "commit_failed",
            },
        }
        controller_spoof = dict(cancel_request)
        controller_spoof["requestId"] = "handoff-cancel-commit-failed-controller"
        controller.emit("message", controller_spoof, namespace="/emo")
        spoof_error = self.get_error(
            self.get_messages(controller),
            "handoff-cancel-commit-failed-controller",
        )
        self.assertEqual(spoof_error["payload"]["code"], "forbidden")
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"])["status"],
            "committed",
        )

        target.emit("message", cancel_request, namespace="/emo")
        target_messages = self.get_messages(target)
        self.get_ack(target_messages, "handoff-cancel-commit-failed")
        cancel_push = next(
            message
            for message in target_messages
            if message["action"] == "playback.handoff.cancel"
        )
        status_push = next(
            message
            for message in target_messages
            if message["action"] == "playback.handoff.status"
        )
        self.assertEqual(
            cancel_push["payload"],
            {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "reason": "commit_failed",
                "controlVersion": 1,
                "errorCode": "commit_failed",
                "errorMessage": "commit_failed",
            },
        )
        self.assertEqual(status_push["payload"]["status"], "failed")
        self.assertEqual(status_push["payload"]["errorCode"], "commit_failed")
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "commit_failed")
        self.assertEqual(handoff["errorMessage"], "commit_failed")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(context["controlVersion"], 1)
        self.assertEqual(getActivePlaybackHandoffs("context-handoff-1"), [])

        retry_request = dict(cancel_request)
        retry_request["requestId"] = "handoff-cancel-commit-failed-retry"
        target.emit("message", retry_request, namespace="/emo")
        retry_messages = self.get_messages(target)
        self.get_ack(retry_messages, "handoff-cancel-commit-failed-retry")
        self.assertEqual(
            [message["action"] for message in retry_messages],
            ["system.ack"],
        )

        late_ready = dict(ready_request)
        late_ready["requestId"] = "handoff-ready-after-client-commit-failure"
        target.emit("message", late_ready, namespace="/emo")
        late_ready_messages = self.get_messages(target)
        self.assertEqual(
            [message["action"] for message in late_ready_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(late_ready_messages[0]["payload"]["status"], "failed")

        late_complete_messages = self.complete_handoff(
            target,
            start_ack["payload"]["handoffId"],
            commit,
            "handoff-complete-after-client-commit-failure",
        )
        late_complete_error = self.get_error(
            late_complete_messages,
            "handoff-complete-after-client-commit-failure",
        )
        self.assertEqual(late_complete_error["payload"]["code"], "conflict")
        self.assertFalse(
            any(
                message["action"] == "playback.handoff.release"
                for message in late_complete_messages
            )
        )
        self.assertEqual(
            getPlaybackContextState("context-handoff-1"),
            context,
        )

    def test_cancel_push_failures_keep_single_ack_settlement(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        for client in (source, target, controller):
            self.get_messages(client)
        cancel_request = {
            "type": "command",
            "action": "playback.handoff.cancel",
            "requestId": "handoff-cancel-push-failure",
            "payload": {
                "playbackContextId": "context-handoff-1",
                "handoffId": start_ack["payload"]["handoffId"],
                "reason": "user_cancelled",
            },
        }

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_cancel",
            side_effect=RuntimeError("injected cancel push failure"),
        ), mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_status",
            side_effect=RuntimeError("injected status push failure"),
        ):
            controller.emit("message", cancel_request, namespace="/emo")

        controller_messages = self.get_messages(controller)
        self.assertEqual(
            [message["action"] for message in controller_messages],
            ["system.ack"],
        )
        self.assertEqual(
            controller_messages[0]["payload"],
            {"action": "playback.handoff.cancel"},
        )
        self.assertEqual(self.get_messages(source), [])
        self.assertEqual(self.get_messages(target), [])
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"])["status"],
            "cancelled",
        )

        controller.emit("message", cancel_request, namespace="/emo")
        replay_messages = self.get_messages(controller)
        self.assertEqual(
            [message["action"] for message in replay_messages],
            ["system.ack"],
        )
        self.assertEqual(
            replay_messages[0]["payload"],
            controller_messages[0]["payload"],
        )

    def test_prepare_timeout_is_terminal_and_keeps_source_authority(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        prepare = get_state().get_prepare(start_ack["payload"]["prepareId"])
        for client in (source, target, controller):
            self.get_messages(client)

        with mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=prepare["expiresAtMs"],
        ):
            _expire_prepare(start_ack["payload"]["prepareId"])

        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        target_messages = self.get_messages(target)
        self.assertEqual(handoff["status"], "timed_out")
        self.assertEqual(handoff["errorCode"], "prepare_timeout")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertEqual(
            target_messages[0]["payload"]["reason"],
            "prepare_timeout",
        )
        self.assertEqual(
            target_messages[1]["payload"]["status"],
            "timedOut",
        )

    def test_prepare_timeout_cancel_push_failure_still_emits_status(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = get_state().get_prepare(start_ack["payload"]["prepareId"])
        for client in (source, target, controller):
            self.get_messages(client)

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_cancel",
            side_effect=RuntimeError("injected timeout cancel failure"),
        ), mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=prepare["expiresAtMs"],
        ):
            _expire_prepare(start_ack["payload"]["prepareId"])

        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "timed_out")
        self.assertEqual(persisted["errorCode"], "prepare_timeout")
        for client in (source, target):
            messages = self.get_messages(client)
            self.assertEqual(
                [message["action"] for message in messages],
                ["playback.handoff.status"],
            )
            self.assertEqual(messages[0]["payload"]["status"], "timedOut")

    def test_commit_timeout_is_terminal_and_keeps_source_authority(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-timeout",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        self.get_messages(target)
        for client in (source, controller):
            self.get_messages(client)
        handoff = get_state().get_playback_handoff(
            start_ack["payload"]["handoffId"]
        )

        with mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=handoff["completeExpiresAtMs"],
        ):
            _expire_handoff_complete(start_ack["payload"]["handoffId"])

        persisted_handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        target_messages = self.get_messages(target)
        self.assertEqual(persisted_handoff["status"], "timed_out")
        self.assertEqual(persisted_handoff["errorCode"], "commit_timeout")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )

    def test_late_complete_atomically_times_out_before_authority_switch(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        prepare = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "playback.prepare"
        )
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-before-late-complete",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": prepare["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        commit = next(
            message
            for message in self.get_messages(target)
            if message["action"] == "player.play"
        )
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        for client in (source, target, controller):
            self.get_messages(client)

        target_messages = self.complete_handoff(
            target,
            handoff["handoffId"],
            commit,
            "handoff-complete-after-deadline",
            server_received_at_ms=handoff["completeExpiresAtMs"],
        )

        persisted = getPlaybackHandoff(handoff["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        self.assertEqual(persisted["status"], "timed_out")
        self.assertEqual(persisted["errorCode"], "commit_timeout")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(context["controlVersion"], 1)
        self.assertTrue(
            any(
                message["action"] == "playback.handoff.cancel"
                and message["payload"].get("errorCode") == "commit_timeout"
                for message in target_messages
            )
        )
        self.assertTrue(
            any(
                message["action"] == "playback.handoff.status"
                and message["payload"]["status"] == "timedOut"
                for message in target_messages
            )
        )
        self.assertFalse(
            any(
                message["action"] == "playback.handoff.release"
                for message in target_messages
            )
        )

    def test_commit_timeout_cancel_push_failure_still_emits_status(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-timeout-push-failure",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        for client in (source, target, controller):
            self.get_messages(client)
        handoff = get_state().get_playback_handoff(
            start_ack["payload"]["handoffId"]
        )

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_cancel",
            side_effect=RuntimeError("injected timeout cancel failure"),
        ), mock.patch(
            "supysonic.emo.legacy_ws._server_time_ms",
            return_value=handoff["completeExpiresAtMs"],
        ):
            _expire_handoff_complete(start_ack["payload"]["handoffId"])

        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "timed_out")
        self.assertEqual(persisted["errorCode"], "commit_timeout")
        for client in (source, target):
            messages = self.get_messages(client)
            self.assertEqual(
                [message["action"] for message in messages],
                ["playback.handoff.status"],
            )
            self.assertEqual(messages[0]["payload"]["status"], "timedOut")

    def test_context_close_conflicts_with_nonterminal_handoff(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)
        target.emit(
            "message",
            {
                "type": "event",
                "action": "playback.ready",
                "requestId": "handoff-ready-before-close",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "handoffId": start_ack["payload"]["handoffId"],
                    "prepareId": start_ack["payload"]["prepareId"],
                    "deviceSessionId": "device:target-1",
                    "ready": True,
                },
            },
            namespace="/emo",
        )
        for client in (source, target, controller):
            self.get_messages(client)

        controller.emit(
            "message",
            {
                "type": "command",
                "action": "playback.context.close",
                "requestId": "context-close-during-handoff",
                "payload": {
                    "playbackContextId": "context-handoff-1",
                    "expectedEpoch": 1,
                    "baseVersion": 1,
                },
            },
            namespace="/emo",
        )
        close_error = self.get_error(
            self.get_messages(controller),
            "context-close-during-handoff",
        )
        context = getPlaybackContextState("context-handoff-1")
        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])

        self.assertEqual(close_error["payload"]["code"], "conflict")
        self.assertEqual(close_error["payload"]["playbackContextId"], "context-handoff-1")
        self.assertEqual(close_error["payload"]["currentEpoch"], 1)
        self.assertEqual(close_error["payload"]["currentVersion"], 1)
        self.assertEqual(close_error["payload"]["currentQueueRevision"], 1)
        self.assertEqual(close_error["payload"]["currentControlVersion"], 1)
        self.assertEqual(context["lifecycle"], "active")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(context["version"], 1)
        self.assertEqual(context["controlVersion"], 1)
        self.assertEqual(handoff["status"], "committed")
        self.assertIsNone(handoff["errorCode"])
        self.assertFalse(
            any(
                message["action"] == "playback.context.closed"
                for message in self.get_messages(source)
                + self.get_messages(target)
            )
        )

    def test_target_disconnect_fails_handoff_without_switching_authority(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        for client in (source, target, controller):
            self.get_messages(client)

        target.disconnect(namespace="/emo")
        self.clients.remove(target)

        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        source_messages = self.get_messages(source)
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "target_disconnected")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(
            [message["action"] for message in source_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertEqual(
            source_messages[1]["payload"]["status"],
            "failed",
        )

    def test_handoff_start_finishes_before_real_target_disconnect(self):
        _source, target, controller = self.connect_handoff_devices()
        state = get_state()
        old_target_sid = state.get_sid_for_client("target-1", user_name="alice")

        disconnect_trying = threading.Event()
        disconnect_entered = threading.Event()
        release_start = threading.Event()
        disconnect_finished = threading.Event()
        start_result = []
        start_errors = []
        disconnect_errors = []
        prepare_deliveries = []
        real_lifecycle = emo_ws.strictPhysicalGenerationLockSet
        real_send_prepare = emo_ws._send_playback_prepare
        real_emit = emo_ws._emit_message
        disconnect_thread = None

        def observed_lifecycle(keys):
            @contextmanager
            def observed():
                is_disconnect = threading.current_thread() is disconnect_thread
                if is_disconnect:
                    disconnect_trying.set()
                with real_lifecycle(keys):
                    if is_disconnect:
                        disconnect_entered.set()
                    yield

            return observed()

        def disconnect_target():
            try:
                target.disconnect(namespace="/emo")
            except BaseException as exc:  # pragma: no cover - asserted below
                disconnect_errors.append(exc)
            finally:
                disconnect_finished.set()

        disconnect_thread = threading.Thread(target=disconnect_target)

        def observed_emit(message, sid=None, *args, **kwargs):
            if message.get("action") == "playback.prepare":
                prepare_deliveries.append((message, sid))
            return real_emit(message, sid, *args, **kwargs)

        def send_prepare_then_hold(prepare, payload):
            result = real_send_prepare(prepare, payload)
            disconnect_thread.start()
            if not disconnect_trying.wait(1):
                raise RuntimeError("disconnect did not reach handoff lifecycle lock")
            if not release_start.wait(2):
                raise RuntimeError("handoff disconnect test window was not released")
            return result

        def run_start():
            try:
                start_result.extend(
                    self.start_handoff(
                        controller,
                        "handoff-start-target-disconnect-control-first",
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                start_errors.append(exc)

        start_thread = threading.Thread(target=run_start)
        with mock.patch.object(
            emo_ws,
            "strictPhysicalGenerationLockSet",
            side_effect=observed_lifecycle,
        ), mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=observed_emit,
        ), mock.patch.object(
            emo_ws,
            "_send_playback_prepare",
            side_effect=send_prepare_then_hold,
        ):
            start_thread.start()
            self.assertTrue(disconnect_trying.wait(2))
            self.assertFalse(disconnect_entered.is_set())
            release_start.set()
            start_thread.join(2)
            disconnect_thread.join(2)

        self.assertFalse(start_thread.is_alive())
        self.assertFalse(disconnect_thread.is_alive())
        self.assertTrue(disconnect_finished.is_set())
        self.assertEqual(start_errors, [])
        self.assertEqual(disconnect_errors, [])
        self.assertTrue(disconnect_entered.is_set())
        self.clients.remove(target)
        start_ack = self.get_ack(
            start_result,
            "handoff-start-target-disconnect-control-first",
        )
        self.assertEqual(
            [sid for _message, sid in prepare_deliveries],
            [old_target_sid],
        )
        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "failed")
        self.assertEqual(persisted["errorCode"], "target_disconnected")
        self.assertIsNone(
            state.get_current_physical_generation(
                "alice",
                "target-1",
                "device:target-1",
            )
        )
        self.assertEqual(
            getPlaybackContextState("context-handoff-1")["authorityClientId"],
            "source-1",
        )

    def test_stale_prune_waits_for_both_active_handoff_generation_locks(self):
        source, _target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(
                controller,
                "handoff-start-before-stale-prune",
            ),
            "handoff-start-before-stale-prune",
        )
        state = get_state()
        source_sid = state.get_sid_for_client("source-1", user_name="alice")
        state.touch_session(source_sid, now=1)

        resolver_called = threading.Event()
        prune_finished = threading.Event()
        prune_errors = []
        removed_clients = []
        resolved_keys = []
        real_resolver = emo_ws._profile_connection_lifecycle_keys

        def observed_resolver(client_info, session_info):
            keys = real_resolver(client_info, session_info)
            if client_info.get("clientId") == "source-1":
                resolved_keys.append(tuple(keys))
                resolver_called.set()
            return keys

        def run_prune():
            try:
                removed_clients.extend(emo_ws._prune_stale_profile_clients(1))
            except BaseException as exc:  # pragma: no cover - asserted below
                prune_errors.append(exc)
            finally:
                prune_finished.set()

        prune_thread = threading.Thread(target=run_prune)
        with mock.patch.object(
            emo_ws,
            "_profile_connection_lifecycle_keys",
            side_effect=observed_resolver,
        ):
            with emo_ws_state.strictPhysicalGenerationLockSet(
                (("alice", "target-1"),)
            ):
                prune_thread.start()
                self.assertTrue(resolver_called.wait(2))
                self.assertFalse(prune_finished.is_set())
            prune_thread.join(2)

        self.assertFalse(prune_thread.is_alive())
        self.assertEqual(prune_errors, [])
        self.assertEqual(
            resolved_keys[0],
            (("alice", "source-1"), ("alice", "target-1")),
        )
        self.assertEqual(
            [client["clientId"] for client in removed_clients],
            ["source-1"],
        )
        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "cancelled")
        self.assertEqual(persisted["errorCode"], "source_disconnected")
        self.assertIsNone(
            state.get_current_physical_generation(
                "alice",
                "source-1",
                "device:source-1",
            )
        )
        self.assertIsNotNone(
            state.get_current_physical_generation(
                "alice",
                "target-1",
                "device:target-1",
            )
        )

    def test_disconnect_cancel_push_failure_still_emits_terminal_status(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        for client in (source, target, controller):
            self.get_messages(client)

        with mock.patch(
            "supysonic.emo.legacy_ws._broadcast_handoff_cancel",
            side_effect=RuntimeError("injected disconnect cancel failure"),
        ):
            target.disconnect(namespace="/emo")
        self.clients.remove(target)

        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(persisted["status"], "failed")
        self.assertEqual(persisted["errorCode"], "target_disconnected")
        source_messages = self.get_messages(source)
        self.assertEqual(
            [message["action"] for message in source_messages],
            ["playback.handoff.status"],
        )
        self.assertEqual(source_messages[0]["payload"]["status"], "failed")

    def test_source_disconnect_cancels_handoff_without_switching_authority(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        for client in (source, target, controller):
            self.get_messages(client)

        source.disconnect(namespace="/emo")
        self.clients.remove(source)

        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        target_messages = self.get_messages(target)
        self.assertEqual(handoff["status"], "cancelled")
        self.assertEqual(handoff["errorCode"], "source_disconnected")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertEqual(
            target_messages[1]["payload"]["status"],
            "cancelled",
        )

    def test_real_source_replacement_terminalizes_frozen_generation_once(self):
        source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(
                controller,
                "handoff-start-before-source-replacement",
            ),
            "handoff-start-before-source-replacement",
        )
        for client in (source, target, controller):
            self.get_messages(client)
        replacement = self.connect_handoff_replacement("source-1-replacement")
        self.get_messages(replacement)

        replacement_messages = self.register_handoff_replacement(
            replacement,
            "register-source-replacement",
            "source-1",
            "device:source-1-replacement",
        )
        self.clients.remove(source)

        persisted = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        context = getPlaybackContextState("context-handoff-1")
        target_messages = self.get_messages(target)
        self.assertEqual(persisted["status"], "cancelled")
        self.assertEqual(persisted["errorCode"], "source_disconnected")
        self.assertEqual(context["authorityClientId"], "source-1")
        self.assertEqual(
            context["authorityDeviceSessionId"],
            "device:source-1",
        )
        self.assertEqual(
            [message["action"] for message in target_messages],
            ["playback.handoff.cancel", "playback.handoff.status"],
        )
        self.assertFalse(
            any(
                message["action"]
                in {
                    "playback.prepare",
                    "player.play",
                    "playback.handoff.release",
                }
                for message in replacement_messages
            )
        )

        replayed = emo_ws._settle_handoffs_for_generation(
            {
                "sid": "stale-source-sid",
                "userName": "alice",
                "clientId": "source-1",
                "deviceSessionId": persisted["sourceDeviceSessionId"],
                "connectionNonce": persisted["sourceConnectionNonce"],
                "connectionEpoch": persisted["sourceConnectionEpoch"],
            }
        )
        self.assertEqual(replayed, [])
        self.assertEqual(
            getPlaybackHandoff(start_ack["payload"]["handoffId"])["status"],
            "cancelled",
        )

    def test_restart_fails_nonterminal_handoff_with_server_restart(self):
        _source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)

        reconciled = failActivePlaybackHandoffsForRestart()
        get_state().restore_strict_playback_contexts(listPlaybackContexts())

        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(reconciled, [start_ack["payload"]["handoffId"]])
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "server_restart")
        self.assertIsNone(
            get_state().get_playback_handoff(start_ack["payload"]["handoffId"])
        )

    def test_start_does_not_restore_legacy_queue_as_strict_context(self):
        target = self.connect_device(
            "alice",
            "Alic3",
            "target-1",
            "device:target-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "playbackPrepare": True,
                "effectiveAtPlayback": True,
            },
        )
        controller = self.connect_device(
            "alice",
            "Alic3",
            "controller-1",
            "device:controller-1",
            ["controller"],
            capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        )
        self.get_messages(target)
        self.get_messages(controller)
        # An upgraded database may still contain rows written by the old server.
        execute_sql_resource_script("schema/migration/sqlite/20260322.sql")
        db.execute_sql(
            "INSERT INTO emo_session_queue "
            "(id, session_id, user_name, owner_client_id, queue_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            ("old-queue", "context-handoff-1", "alice", "source-1", '["song-legacy"]'),
        )

        error = self.get_error(
            self.start_handoff(controller, "handoff-start-legacy-queue"),
            "handoff-start-legacy-queue",
        )

        self.assertEqual(error["payload"]["code"], "not_found")
        self.assertIsNone(getPlaybackContextState("context-handoff-1"))

    def test_cancel_and_complete_reject_session_id_before_mutation(self):
        _source, target, controller = self.connect_handoff_devices()
        start_ack = self.get_ack(
            self.start_handoff(controller),
            "handoff-start-1",
        )
        self.get_messages(target)

        for client, action, request_id in (
            (controller, "playback.handoff.cancel", "handoff-cancel-session"),
            (target, "playback.handoff.complete", "handoff-complete-session"),
        ):
            with self.subTest(action=action):
                client.emit(
                    "message",
                    {
                        "type": "command" if action.endswith("cancel") else "event",
                        "action": action,
                        "requestId": request_id,
                        "payload": {
                            "playbackContextId": "context-handoff-1",
                            "handoffId": start_ack["payload"]["handoffId"],
                            "sessionId": "legacy-room",
                        },
                    },
                    namespace="/emo",
                )
                error = self.get_error(self.get_messages(client), request_id)
                self.assertEqual(error["payload"]["code"], "bad_request")

        handoff = getPlaybackHandoff(start_ack["payload"]["handoffId"])
        self.assertEqual(handoff["status"], "preparing")


def load_tests(loader, standard_tests, pattern):
    del loader, standard_tests, pattern
    suite = unittest.TestSuite()
    for test_name in sorted(
        name
        for name in StrictV2HandoffTestCase.__dict__
        if name.startswith("test_")
    ):
        suite.addTest(StrictV2HandoffTestCase(test_name))
    return suite


if __name__ == "__main__":
    unittest.main()
