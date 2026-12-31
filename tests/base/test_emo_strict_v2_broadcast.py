import json
from pathlib import Path
from contextlib import contextmanager, nullcontext
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from unittest import mock

from flask_socketio.test_client import SocketIOTestClient

from supysonic import db
from supysonic.emo import broadcast_store as emo_broadcast_store
from supysonic.emo import legacy_ws as emo_ws
from supysonic.emo import ws_store as emo_store
from supysonic.emo.broadcast_store import terminalBroadcastState
from supysonic.emo.ws_store import (
    PlaybackContextBroadcastBarrierError,
    applyStrictPlaybackUpdate,
    closeStrictPlaybackContextState,
    commitStrictPlaybackHandoff,
    completeStrictPlaybackHandoff,
    createPlaybackControlTransaction,
    createPlaybackPrepareTransaction,
    createStrictPlaybackContextState,
    createStrictPlaybackHandoff,
    ensureStrictPlaybackContextState,
    getDevicePlaybackState,
    getPlaybackContextCloseTombstone,
    getPlaybackContextState,
    getPlaybackHandoff,
    getPlaybackPrepareTransaction,
    mutateStrictPlaybackContextControl,
    mutateStrictPlaybackContextQueue,
    savePlaybackLocalIntent,
    settlePlaybackControlTransaction,
    settlePlaybackPrepareTransaction,
    terminateStrictPlaybackHandoff,
)
from supysonic.emo.ws_state import WebSocketState, get_state

from tests.base.test_emo_ws import (
    CAPABILITY_PLAYBACK_CONTEXT_V2,
    EmoWebSocketTestCase,
    STRICT_V2_CAPABILITIES,
)


class StrictV2BroadcastTestCase(EmoWebSocketTestCase):
    def setUp(self):
        self.broadcast_ready_patcher = mock.patch(
            "supysonic.emo.strict_v2_readiness.BROADCAST_IMPLEMENTATION_READY",
            True,
        )
        self.broadcast_ready_patcher.start()
        super().setUp()

    def tearDown(self):
        try:
            self.clients = [
                client
                for client in self.clients
                if client.is_connected(namespace="/emo")
            ]
            super().tearDown()
        finally:
            self.broadcast_ready_patcher.stop()

    def connect_broadcast_devices(
        self, participant_roles=None, source_context_state="playing"
    ):
        authority = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        participant = self.connect_device(
            "alice",
            "Alic3",
            "participant-1",
            "device:participant-1",
            participant_roles or ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        controller = self.connect_device(
            "alice",
            "Alic3",
            "controller-1",
            "device:controller-1",
            ["controller"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "canPlay": False,
                "canPause": False,
                "canSeek": False,
            },
        )
        self.ensure_playback_context(
            authority,
            "context-create-broadcast-source",
            playback_context_id="context-broadcast-source",
            device_session_id="device:authority-1",
            queue_song_ids=["source-song-1", "source-song-2"],
            position_ms=900,
            state=source_context_state,
        )
        self.ensure_playback_context(
            participant,
            "context-create-participant-original",
            playback_context_id="context-participant-original",
            device_session_id="device:participant-1",
            queue_song_ids=["original-song-1"],
            position_ms=500,
            state="paused",
        )
        for client in (authority, participant, controller):
            self.get_messages(client)
        self.report_source_state(authority)
        for client in (authority, participant, controller):
            self.get_messages(client)
        return authority, participant, controller

    def report_source_state(self, authority, sampled_at_ms=None, client_seq=1):
        if sampled_at_ms is None:
            sampled_at_ms = int(time.time() * 1000)
        authority.emit(
            "message",
            {
                "type": "event",
                "action": "playback.update",
                "requestId": "source-state-%d" % client_seq,
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "deviceSessionId": "device:authority-1",
                    "origin": "passive",
                    "appliedControlVersion": 1,
                    "state": "playing",
                    "trackId": "source-song-1",
                    "positionMs": 1000,
                    "positionSampledAtServerMs": sampled_at_ms,
                    "playbackRate": 1.0,
                    "clientSeq": client_seq,
                },
            },
            namespace="/emo",
        )

    def refresh_strict_clock_gate(self, client, request_prefix):
        for index in range(3):
            request_id = "%s-%d" % (request_prefix, index)
            client.emit(
                "message",
                {
                    "type": "system",
                    "action": "system.ping",
                    "requestId": request_id,
                    "payload": {},
                },
                namespace="/emo",
            )
            messages = self.get_messages(client)
            self.assertTrue(
                any(
                    message["action"] == "system.pong"
                    and message["requestId"] == request_id
                    for message in messages
                ),
                messages,
            )

    def set_source_context_state(self, state_name):
        record = db.EmoPlaybackContext.get(
            db.EmoPlaybackContext.playback_context_id
            == "context-broadcast-source"
        )
        record.state = state_name
        record.save(only=(db.EmoPlaybackContext.state,))
        context = getPlaybackContextState("context-broadcast-source")
        get_state().restore_playback_context(
            "context-broadcast-source",
            context,
        )
        return context

    @staticmethod
    def set_persisted_source_device_state(**changes):
        record = db.EmoDevicePlaybackState.get(
            (db.EmoDevicePlaybackState.playback_context_id
             == "context-broadcast-source")
            & (db.EmoDevicePlaybackState.owner_client_id == "authority-1")
        )
        playback = json.loads(record.playback_json)
        column_fields = {
            "appliedControlVersion": "applied_control_version",
            "state": "state",
            "trackId": "track_id",
            "positionMs": "position_ms",
        }
        for field_name, value in changes.items():
            playback[field_name] = value
            column_name = column_fields.get(field_name)
            if column_name is not None:
                setattr(record, column_name, value)
        record.playback_json = json.dumps(playback, ensure_ascii=True)
        record.save()

    def sync_source_queue(
        self,
        authority,
        queue_song_ids,
        current_index=None,
        position_ms=0,
        sampled_at_ms=None,
        request_id="source-queue-sync-1",
    ):
        if sampled_at_ms is None:
            sampled_at_ms = int(time.time() * 1000)
        context = getPlaybackContextState("context-broadcast-source")
        queue_song_ids = list(queue_song_ids)
        previous_queue = context["queueSongIds"]
        previous_index = context.get("currentIndex") if previous_queue else None
        next_index = current_index if queue_song_ids else None
        next_track = (
            queue_song_ids[next_index]
            if queue_song_ids and next_index is not None
            else None
        )
        control_changed = (
            previous_index != next_index
            or context.get("trackId") != next_track
            or bool(previous_queue) != bool(queue_song_ids)
        )
        payload = {
            "playbackContextId": "context-broadcast-source",
            "deviceSessionId": "device:authority-1",
            "queueSongIds": queue_song_ids,
            "positionMs": position_ms,
            "positionSampledAtServerMs": sampled_at_ms,
            "baseQueueRevision": context["queueRevision"],
        }
        if control_changed:
            payload["baseControlVersion"] = context["controlVersion"]
        if current_index is not None:
            payload["currentIndex"] = current_index
        authority.emit(
            "message",
            {
                "type": "state",
                "action": "queue.context.sync",
                "requestId": request_id,
                "payload": payload,
            },
            namespace="/emo",
        )
        return payload

    def update_source_playback(
        self,
        authority,
        client_seq,
        sampled_at_ms,
        **extra,
    ):
        payload = {
            "playbackContextId": "context-broadcast-source",
            "deviceSessionId": "device:authority-1",
            "origin": "passive",
            "appliedControlVersion": getPlaybackContextState(
                "context-broadcast-source"
            )["controlVersion"],
            "state": "playing",
            "trackId": "source-song-1",
            "positionMs": 1000,
            "positionSampledAtServerMs": sampled_at_ms,
            "playbackRate": 1.0,
            "clientSeq": client_seq,
        }
        payload.update(extra)
        if payload["origin"] == "localUser":
            payload.pop("appliedControlVersion", None)
        authority.emit(
            "message",
            {
                "type": "event",
                "action": "playback.update",
                "requestId": "source-update-%d" % client_seq,
                "payload": payload,
            },
            namespace="/emo",
        )

    def send_broadcast_feedback(
        self,
        client,
        broadcast_id,
        delivery_payload,
        request_id="broadcast-feedback-1",
        client_seq=1,
        execution_status="applied",
        **extra,
    ):
        payload = {
            "playbackContextId": "context-broadcast-source",
            "broadcastId": broadcast_id,
            "deviceSessionId": "device:participant-1",
            "deliveryId": delivery_payload["deliveryId"],
            "executionStatus": execution_status,
            "clientSeq": client_seq,
        }
        if execution_status == "applied":
            payload.update(
                {
                    "appliedBroadcastRevision": delivery_payload[
                        "broadcastRevision"
                    ],
                    "queueIndex": delivery_payload["currentIndex"],
                    "trackId": delivery_payload["trackId"],
                    "state": delivery_payload["state"],
                    "positionMs": delivery_payload["positionMs"],
                    "playbackRate": delivery_payload["playbackRate"],
                }
            )
        else:
            payload.update(
                {
                    "failedBroadcastRevision": delivery_payload[
                        "broadcastRevision"
                    ],
                    "lastAppliedBroadcastRevision": 0,
                    "errorCode": "execution_failed",
                }
            )
        payload.update(extra)
        client.emit(
            "message",
            {
                "type": "event",
                "action": "broadcast.feedback",
                "requestId": request_id,
                "payload": payload,
            },
            namespace="/emo",
        )
        return payload

    def start_strict_broadcast(
        self,
        client,
        request_id="broadcast-start-1",
        intent_id="intent-1",
        participants=None,
        **extra,
    ):
        payload = {
            "playbackContextId": "context-broadcast-source",
            "intentId": intent_id,
        }
        if participants is not None:
            payload["participants"] = participants
        payload.update(extra)
        client.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.start",
                "requestId": request_id,
                "payload": payload,
            },
            namespace="/emo",
        )
        return self.get_messages(client)

    def terminalize_broadcast_with_restore_pending(
        self,
        authority,
        participant,
        controller,
    ):
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        terminal_snapshot = dict(
            persisted["snapshot"],
            lifecycleState="stopped",
            broadcastRevision=2,
        )
        terminalBroadcastState(
            start_ack["broadcastId"],
            terminal_snapshot,
            {
                "action": "broadcast.stop",
                "broadcastId": start_ack["broadcastId"],
            },
        )
        for client in (authority, participant, controller):
            self.get_messages(client)
        return start_ack

    def emit_participant_registration(
        self,
        client,
        request_id,
        *,
        supports_broadcast=False,
    ):
        capabilities = dict(STRICT_V2_CAPABILITIES)
        capabilities["supportsBroadcast"] = supports_broadcast
        client.emit(
            "message",
            {
                "type": "device",
                "action": "device.register",
                "requestId": request_id,
                "payload": {
                    "clientId": "participant-1",
                    "protocolVersion": "2.12.0",
                    "deviceName": "participant-1",
                    "deviceSessionId": "device:participant-1",
                    "roles": ["player"],
                    "capabilities": capabilities,
                },
            },
            namespace="/emo",
        )

    def create_raced_handoff(
        self,
        handoff_id,
        *,
        status="preparing",
        prepare_id=None,
    ):
        state = get_state()
        source_generation = state.get_current_physical_generation(
            "alice",
            "authority-1",
            "device:authority-1",
        )
        target_generation = state.get_current_physical_generation(
            "alice",
            "participant-1",
            "device:participant-1",
        )
        context = getPlaybackContextState("context-broadcast-source")
        snapshot = {
            "prepareId": prepare_id,
            "completeExpiresAtMs": int(time.time() * 1000) + 10000,
        }
        db.EmoPlaybackHandoff.create(
            handoff_id=handoff_id,
            playback_context_id="context-broadcast-source",
            user_name="alice",
            source_client_id=source_generation["clientId"],
            source_device_session_id=source_generation["deviceSessionId"],
            source_connection_nonce=source_generation["connectionNonce"],
            source_connection_epoch=source_generation["connectionEpoch"],
            target_client_id=target_generation["clientId"],
            target_device_session_id=target_generation["deviceSessionId"],
            target_connection_nonce=target_generation["connectionNonce"],
            target_connection_epoch=target_generation["connectionEpoch"],
            status=status,
            base_control_version=context["controlVersion"],
            context_epoch=context["epoch"],
            provisional_control_version=context["controlVersion"] + 1,
            snapshot_json=json.dumps(snapshot, ensure_ascii=True),
        )
        return getPlaybackHandoff(handoff_id)

    @staticmethod
    def _push(messages, action="broadcast.start"):
        return next(message for message in messages if message["action"] == action)

    def test_start_uses_source_context_and_separates_three_roles(self):
        authority, participant, controller = self.connect_broadcast_devices()
        source_state = getDevicePlaybackState(
            "context-broadcast-source",
            "authority-1",
        )

        controller_messages = self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        ack = self.get_ack(controller_messages, "broadcast-start-1")
        controller_push = self._push(controller_messages)
        source_messages = self.get_messages(authority)
        participant_messages = self.get_messages(participant)
        source_push = self._push(source_messages)
        participant_push = self._push(participant_messages)

        self.assertEqual(
            set(ack["payload"]),
            {
                "action",
                "started",
                "intentId",
                "broadcastId",
                "participants",
                "skippedClientIds",
            },
        )
        self.assertEqual(ack["payload"]["participants"], ["participant-1"])
        self.assertEqual(ack["payload"]["intentId"], "intent-1")
        base = source_push["payload"]
        self.assertEqual(base["ownerClientId"], "controller-1")
        self.assertEqual(base["authorityClientId"], "authority-1")
        self.assertEqual(base["queueSongIds"], ["source-song-1", "source-song-2"])
        self.assertEqual(base["trackId"], "source-song-1")
        self.assertEqual(base["participants"], ["participant-1"])
        self.assertEqual(base["broadcastRevision"], 1)
        for forbidden in ("version", "queueRevision", "controlVersion", "epoch"):
            self.assertNotIn(forbidden, base)
        for lifecycle_copy in (source_push, controller_push):
            self.assertNotIn("deliveryId", lifecycle_copy["payload"])
            self.assertNotIn("effectiveAtServerMs", lifecycle_copy["payload"])
            self.assertNotIn("serverTimeMs", lifecycle_copy["payload"])
        execution = participant_push["payload"]
        self.assertIn("deliveryId", execution)
        self.assertGreaterEqual(
            execution["effectiveAtServerMs"] - execution["serverTimeMs"],
            250,
        )
        self.assertEqual(
            base["positionMs"],
            source_state["positionMs"]
            + int(
                (
                    execution["effectiveAtServerMs"]
                    - source_state["positionSampledAtServerMs"]
                )
                * source_state["playbackRate"]
            ),
        )
        self.assertEqual(
            {key: value for key, value in execution.items()
             if key not in {"deliveryId", "effectiveAtServerMs", "serverTimeMs"}},
            base,
        )
        self.assertFalse(
            any(
                message["action"].startswith("player.")
                or message["action"] == "queue.playItem"
                for message in source_messages
            )
        )
        self.assertEqual(db.EmoBroadcast.select().count(), 1)
        self.assertEqual(db.EmoBroadcastParticipant.select().count(), 1)
        self.assertEqual(db.EmoBroadcastDelivery.select().count(), 1)
        self.assertEqual(db.EmoPlaybackContext.select().count(), 2)

    def test_start_accepts_source_immediately_after_queue_sync(self):
        authority, participant, controller = self.connect_broadcast_devices()
        sampled_at_ms = int(time.time() * 1000)
        self.sync_source_queue(
            authority,
            ["source-song-1", "source-song-2"],
            current_index=0,
            position_ms=1100,
            sampled_at_ms=sampled_at_ms,
            request_id="source-queue-before-start",
        )
        queue_messages = self.get_messages(authority)
        self.get_ack(queue_messages, "source-queue-before-start")
        self.get_messages(participant)
        self.get_messages(controller)

        context = getPlaybackContextState("context-broadcast-source")
        source_state = getDevicePlaybackState(
            "context-broadcast-source",
            "authority-1",
        )
        self.assertEqual(
            source_state["appliedControlVersion"],
            context["controlVersion"],
        )
        self.assertEqual(source_state["trackId"], context["trackId"])
        self.assertEqual(source_state["positionMs"], 1100)
        self.assertEqual(
            source_state["positionSampledAtServerMs"],
            sampled_at_ms,
        )

        messages = self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        ack = self.get_ack(messages, "broadcast-start-1")
        persisted = emo_ws.getPersistentBroadcastState(
            ack["payload"]["broadcastId"]
        )
        self.assertEqual(
            persisted["snapshot"]["sourceControlVersion"],
            context["controlVersion"],
        )
        self.assertEqual(persisted["snapshot"]["trackId"], context["trackId"])

    def test_same_connection_noop_queue_sync_does_not_refresh_source_feedback(self):
        authority, participant, controller = self.connect_broadcast_devices()
        stale_at_ms = int(time.time() * 1000) - 2100
        self.set_persisted_source_device_state(
            serverUpdatedAtMs=stale_at_ms,
            positionSampledAtServerMs=stale_at_ms,
        )
        source_state_before = getDevicePlaybackState(
            "context-broadcast-source",
            "authority-1",
        )
        context = getPlaybackContextState("context-broadcast-source")

        sync_payload = self.sync_source_queue(
            authority,
            context["queueSongIds"],
            current_index=context["currentIndex"],
            position_ms=context["positionMs"],
            sampled_at_ms=int(time.time() * 1000),
            request_id="same-connection-noop-queue",
        )
        self.assertNotIn("baseControlVersion", sync_payload)
        self.get_ack(
            self.get_messages(authority),
            "same-connection-noop-queue",
        )
        self.get_messages(participant)
        self.get_messages(controller)

        self.assertEqual(
            getDevicePlaybackState(
                "context-broadcast-source",
                "authority-1",
            ),
            source_state_before,
        )
        error = self.get_error(
            self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-after-noop-queue",
                intent_id="intent-after-noop-queue",
                participants=["participant-1"],
            ),
            "broadcast-start-after-noop-queue",
        )
        self.assertEqual(error["payload"]["code"], "conflict")

    def _assert_start_accepts_nonplaying_context_state(self, state_name):
        authority, participant, controller = self.connect_broadcast_devices()
        context = self.set_source_context_state(state_name)
        source_state = getDevicePlaybackState(
            "context-broadcast-source",
            "authority-1",
        )
        self.assertEqual(context["state"], state_name)
        self.assertEqual(source_state["state"], "playing")
        self.assertEqual(
            source_state["appliedControlVersion"],
            context["controlVersion"],
        )

        messages = self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        ack = self.get_ack(messages, "broadcast-start-1")
        persisted = emo_ws.getPersistentBroadcastState(
            ack["payload"]["broadcastId"]
        )
        snapshot = persisted["snapshot"]

        self.assertEqual(snapshot["state"], source_state["state"])
        self.assertEqual(snapshot["queueSongIds"], context["queueSongIds"])
        self.assertEqual(snapshot["currentIndex"], context["currentIndex"])
        self.assertEqual(snapshot["trackId"], context["trackId"])
        self.assertEqual(snapshot["sourceVersion"], context["version"])
        self.assertEqual(
            snapshot["sourceQueueRevision"],
            context["queueRevision"],
        )
        self.assertEqual(
            snapshot["sourceControlVersion"],
            context["controlVersion"],
        )
        self.assertEqual(snapshot["sourceEpoch"], context["epoch"])
        self.assertEqual(db.EmoBroadcast.select().count(), 1)
        self.get_messages(authority)
        self.get_messages(participant)

    def test_start_accepts_playing_device_when_context_is_paused(self):
        self._assert_start_accepts_nonplaying_context_state("paused")

    def test_start_accepts_playing_device_when_context_is_stopped(self):
        self._assert_start_accepts_nonplaying_context_state("stopped")

    def test_start_rejects_paused_or_stopped_device_when_context_is_playing(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        context = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(context["state"], "playing")

        for client_seq, state_name in enumerate(
            ("paused", "stopped"),
            start=2,
        ):
            with self.subTest(state_name=state_name):
                self.update_source_playback(
                    authority,
                    client_seq,
                    int(time.time() * 1000),
                    state=state_name,
                )
                self.get_messages(authority)
                device_state = getDevicePlaybackState(
                    "context-broadcast-source",
                    "authority-1",
                )
                self.assertEqual(device_state["state"], state_name)
                self.assertEqual(
                    device_state["appliedControlVersion"],
                    context["controlVersion"],
                )

                request_id = "broadcast-start-device-%s" % state_name
                messages = self.start_strict_broadcast(
                    controller,
                    request_id=request_id,
                    intent_id="intent-device-%s" % state_name,
                    participants=["participant-1"],
                )
                error = self.get_error(messages, request_id)
                self.assertEqual(error["payload"]["code"], "conflict")
                self.assertEqual(db.EmoBroadcast.select().count(), 0)

    def test_start_rejects_each_stale_source_clock(self):
        authority, _participant, controller = self.connect_broadcast_devices()

        for index, stale_field in enumerate(
            ("serverUpdatedAtMs", "positionSampledAtServerMs"),
            start=1,
        ):
            with self.subTest(stale_field=stale_field):
                server_time_ms = int(time.time() * 1000)
                self.set_persisted_source_device_state(
                    **{
                        "serverUpdatedAtMs": server_time_ms,
                        "positionSampledAtServerMs": server_time_ms,
                        stale_field: server_time_ms - 2100,
                    }
                )
                request_id = "broadcast-start-stale-%d" % index
                messages = self.start_strict_broadcast(
                    controller,
                    request_id=request_id,
                    intent_id="intent-stale-%d" % index,
                    participants=["participant-1"],
                )
                error = self.get_error(messages, request_id)
                self.assertEqual(error["payload"]["code"], "conflict")
                self.assertEqual(db.EmoBroadcast.select().count(), 0)

                self.report_source_state(
                    authority,
                    sampled_at_ms=int(time.time() * 1000),
                    client_seq=index + 1,
                )
                self.get_messages(authority)

    def test_start_rejects_unsettled_or_mismatched_source_state(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        cases = ("applied", "track", "future-sample")

        for index, case_name in enumerate(cases, start=1):
            with self.subTest(case_name=case_name):
                if case_name == "applied":
                    changes = {"appliedControlVersion": 0}
                elif case_name == "track":
                    changes = {"trackId": "source-song-2"}
                else:
                    server_time_ms = int(time.time() * 1000)
                    changes = {
                        "serverUpdatedAtMs": server_time_ms,
                        "positionSampledAtServerMs": server_time_ms + 1000,
                    }
                self.set_persisted_source_device_state(**changes)
                request_id = "broadcast-start-%s" % case_name
                messages = self.start_strict_broadcast(
                    controller,
                    request_id=request_id,
                    intent_id="intent-%s" % case_name,
                    participants=["participant-1"],
                )
                error = self.get_error(messages, request_id)
                self.assertEqual(error["payload"]["code"], "conflict")
                self.assertEqual(db.EmoBroadcast.select().count(), 0)

                self.report_source_state(
                    authority,
                    sampled_at_ms=int(time.time() * 1000),
                    client_seq=index + 1,
                )
                self.get_messages(authority)

    def test_start_rejects_pending_source_control(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        context = getPlaybackContextState("context-broadcast-source")
        createPlaybackControlTransaction(
            "context-broadcast-source",
            "alice",
            context["epoch"],
            context["controlVersion"],
            "controller-1",
            "authority-1",
            "device:authority-1",
            "test-source-connection",
            1,
            "player.pause",
            {"state": "paused"},
            int(time.time() * 1000),
            15000,
        )

        messages = self.start_strict_broadcast(
            controller,
            request_id="broadcast-start-pending-control",
            intent_id="intent-pending-control",
            participants=["participant-1"],
        )
        error = self.get_error(
            messages,
            "broadcast-start-pending-control",
        )
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.get_messages(authority)

    def _additional_player(
        self, client_id: str, state: str = "paused"
    ) -> SocketIOTestClient:
        player = self.connect_device(
            "alice",
            "Alic3",
            client_id,
            "device:" + client_id,
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.ensure_playback_context(
            player,
            "context-create-" + client_id,
            playback_context_id="context-" + client_id,
            device_session_id="device:" + client_id,
            queue_song_ids=[client_id + "-song"],
            position_ms=0,
            state=state,
        )
        return player

    def test_start_skips_participant_with_pending_ordinary_control(self):
        authority, participant, controller = self.connect_broadcast_devices()
        participant_two = self._additional_player("participant-2")
        for client in (authority, participant, participant_two, controller):
            self.get_messages(client)

        context = getPlaybackContextState("context-participant-original")
        requester = get_state().get_current_physical_generation(
            "alice",
            "controller-1",
            "device:controller-1",
        )
        routed = get_state().get_current_physical_generation(
            "alice",
            "participant-1",
            "device:participant-1",
        )
        createPlaybackControlTransaction(
            context["playbackContextId"],
            "alice",
            context["epoch"],
            context["controlVersion"] + 1,
            requester["clientId"],
            routed["clientId"],
            routed["deviceSessionId"],
            routed["connectionNonce"],
            routed["connectionEpoch"],
            "player.pause",
            {"state": "paused"},
            int(time.time() * 1000),
            15000,
            requesting_device_session_id=requester["deviceSessionId"],
            requesting_connection_nonce=requester["connectionNonce"],
            requesting_connection_epoch=requester["connectionEpoch"],
        )

        messages = self.start_strict_broadcast(
            controller,
            request_id="broadcast-start-skip-pending-participant",
            intent_id="intent-skip-pending-participant",
            participants=["participant-1", "participant-2"],
        )
        ack = self.get_ack(
            messages,
            "broadcast-start-skip-pending-participant",
        )["payload"]
        self.assertEqual(ack["participants"], ["participant-2"])
        self.assertEqual(ack["skippedClientIds"], ["participant-1"])
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in self.get_messages(participant)
            )
        )
        self.assertEqual(
            len(
                [
                    message
                    for message in self.get_messages(participant_two)
                    if message["action"] == "broadcast.start"
                ]
            ),
            1,
        )
        db.EmoPlaybackControlTransaction.delete().where(
            db.EmoPlaybackControlTransaction.playback_context_id
            == "context-participant-original"
        ).execute()

    def test_start_rejects_pending_participant_when_skip_is_disabled(self):
        authority, participant, controller = self.connect_broadcast_devices()
        context = getPlaybackContextState("context-participant-original")
        requester = get_state().get_current_physical_generation(
            "alice",
            "controller-1",
            "device:controller-1",
        )
        routed = get_state().get_current_physical_generation(
            "alice",
            "participant-1",
            "device:participant-1",
        )
        createPlaybackControlTransaction(
            context["playbackContextId"],
            "alice",
            context["epoch"],
            context["controlVersion"] + 1,
            requester["clientId"],
            routed["clientId"],
            routed["deviceSessionId"],
            routed["connectionNonce"],
            routed["connectionEpoch"],
            "player.pause",
            {"state": "paused"},
            int(time.time() * 1000),
            15000,
            requesting_device_session_id=requester["deviceSessionId"],
            requesting_connection_nonce=requester["connectionNonce"],
            requesting_connection_epoch=requester["connectionEpoch"],
        )
        create_broadcast = emo_ws.createBroadcastState

        def reject_unavailable_participants(*args, **kwargs):
            kwargs["skip_unavailable_participants"] = False
            return create_broadcast(*args, **kwargs)

        with mock.patch.object(
            emo_ws,
            "createBroadcastState",
            side_effect=reject_unavailable_participants,
        ):
            messages = self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-reject-pending-participant",
                intent_id="intent-reject-pending-participant",
                participants=["participant-1"],
            )

        error = self.get_error(
            messages,
            "broadcast-start-reject-pending-participant",
        )
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in self.get_messages(participant)
            )
        )
        self.get_messages(authority)
        pending = db.EmoPlaybackControlTransaction.get(
            db.EmoPlaybackControlTransaction.playback_context_id
            == "context-participant-original"
        )
        self.assertEqual(pending.status, "pending")
        pending.delete_instance()

    def test_start_rejects_missing_requester_exact_generation_without_rows(self):
        authority, participant, controller = self.connect_broadcast_devices()
        state = get_state()
        real_generation = state.get_current_physical_generation
        real_emit = emo_ws._emit_message
        emitted_actions = []

        def reject_requester(user_name, client_id, device_session_id, **kwargs):
            if client_id == "controller-1" and kwargs.get("expected_sid"):
                return None
            return real_generation(
                user_name,
                client_id,
                device_session_id,
                **kwargs,
            )

        def record_emit(message, *args, **kwargs):
            emitted_actions.append(message.get("action"))
            return real_emit(message, *args, **kwargs)

        with mock.patch.object(
            state,
            "get_current_physical_generation",
            side_effect=reject_requester,
        ), mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=record_emit,
        ):
            messages = self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-stale-requester",
                intent_id="intent-stale-requester",
                participants=["participant-1"],
            )

        error = self.get_error(messages, "broadcast-start-stale-requester")
        self.assertEqual(error["payload"]["code"], "forbidden")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertEqual(db.EmoBroadcastIntentOutcome.select().count(), 0)
        self.assertNotIn("broadcast.start", emitted_actions)
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(participant), [])

    def _assert_reconnected_source_requires_fresh_feedback_after_queue_sync(
        self,
        queue_song_ids,
        request_suffix,
    ):
        authority, participant, controller = self.connect_broadcast_devices()
        context_before = getPlaybackContextState("context-broadcast-source")
        authority.disconnect(namespace="/emo")
        replacement = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        for client in (replacement, participant, controller):
            self.get_messages(client)

        sampled_at_ms = int(time.time() * 1000)
        sync_payload = self.sync_source_queue(
            replacement,
            queue_song_ids,
            current_index=0,
            position_ms=context_before["positionMs"],
            sampled_at_ms=sampled_at_ms,
            request_id="reconnected-source-queue-%s" % request_suffix,
        )
        self.assertNotIn("baseControlVersion", sync_payload)
        self.get_ack(
            self.get_messages(replacement),
            "reconnected-source-queue-%s" % request_suffix,
        )
        source_state = getDevicePlaybackState(
            "context-broadcast-source",
            "authority-1",
        )
        context = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(
            context["queueRevision"],
            context_before["queueRevision"] + 1,
        )
        self.assertEqual(
            context["controlVersion"],
            context_before["controlVersion"],
        )
        self.assertEqual(
            source_state["appliedControlVersion"],
            context_before["controlVersion"],
        )
        self.assertEqual(source_state["clientSeq"], 0)
        self.assertEqual(source_state["positionMs"], context_before["positionMs"])

        blocked = self.get_error(
            self.start_strict_broadcast(
                controller,
                request_id=(
                    "broadcast-start-before-fresh-feedback-%s" % request_suffix
                ),
                intent_id="intent-before-fresh-feedback-%s" % request_suffix,
                participants=["participant-1"],
            ),
            "broadcast-start-before-fresh-feedback-%s" % request_suffix,
        )
        self.assertEqual(blocked["payload"]["code"], "conflict")

        self.update_source_playback(
            replacement,
            1,
            int(time.time() * 1000),
            positionMs=context_before["positionMs"],
        )
        self.assertEqual(
            [message["action"] for message in self.get_messages(replacement)],
            ["playback.update"],
        )
        messages = self.start_strict_broadcast(
            controller,
            request_id="broadcast-start-after-fresh-feedback-%s" % request_suffix,
            intent_id="intent-after-fresh-feedback-%s" % request_suffix,
            participants=["participant-1"],
        )
        ack = self.get_ack(
            messages,
            "broadcast-start-after-fresh-feedback-%s" % request_suffix,
        )
        self.assertTrue(ack["payload"]["started"])

    def test_start_requires_new_source_feedback_even_if_old_sample_is_fresh(self) -> None:
        authority, participant, controller = self.connect_broadcast_devices()
        authority.disconnect(namespace="/emo")
        replacement = self._reconnect_broadcast_source()
        generation = get_state().get_current_physical_generation(
            "alice", "authority-1", "device:authority-1"
        )
        old = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.assertNotEqual(old["_connectionNonce"], generation["connectionNonce"])
        self.assertGreater(old["clientSeq"], 0)
        now_ms = emo_ws._server_time_ms()
        self.set_persisted_source_device_state(
            serverUpdatedAtMs=now_ms, positionSampledAtServerMs=now_ms
        )

        blocked = self.get_error(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]
        self.assertEqual(blocked["code"], "conflict")
        self.assertEqual(blocked["playbackContextId"], "context-broadcast-source")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertFalse(
            any(m["action"] == "broadcast.start" for m in self.get_messages(participant))
        )

        self.report_source_state(replacement)
        messages = self.start_strict_broadcast(
            controller, request_id="fresh-start", participants=["participant-1"]
        )
        self.assertTrue(self.get_ack(messages, "fresh-start")["payload"]["started"])

    def test_reconnected_source_requires_fresh_feedback_after_queue_sync(self):
        self._assert_reconnected_source_requires_fresh_feedback_after_queue_sync(
            ["source-song-1", "source-song-2", "source-song-3"],
            "content-only",
        )

    def test_reconnected_source_requires_fresh_feedback_after_noop_queue_sync(self):
        self._assert_reconnected_source_requires_fresh_feedback_after_queue_sync(
            ["source-song-1", "source-song-2"],
            "noop",
        )

    def test_strict_client_cannot_enter_legacy_broadcast_mutation_paths(self):
        authority, _participant, _controller = self.connect_broadcast_devices()
        self.get_messages(authority)
        authority.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.queue.sync",
                "requestId": "legacy-broadcast-queue-sync-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": "legacy-broadcast-1",
                    "queueSongIds": ["legacy-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                },
            },
            namespace="/emo",
        )
        self.assertEqual(
            self.get_error(
                self.get_messages(authority),
                "legacy-broadcast-queue-sync-1",
            )["payload"]["code"],
            "not_supported",
        )

        authority.emit(
            "message",
            {
                "type": "event",
                "action": "playback.update",
                "requestId": "legacy-broadcast-feedback-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": "legacy-broadcast-1",
                    "deviceSessionId": "device:authority-1",
                    "origin": "passive",
                    "state": "playing",
                    "trackId": "source-song-1",
                    "positionMs": 1000,
                    "positionSampledAtServerMs": int(time.time() * 1000),
                    "playbackRate": 1.0,
                    "clientSeq": 2,
                },
            },
            namespace="/emo",
        )
        self.assertEqual(
            self.get_error(
                self.get_messages(authority),
                "legacy-broadcast-feedback-1",
            )["payload"]["code"],
            "bad_request",
        )
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertEqual(
            db.EmoBroadcastFeedbackSettlement.select().count(),
            0,
        )

    def test_status_returns_persisted_anchor_and_frozen_pair(self):
        authority, participant, controller = self.connect_broadcast_devices()
        ack = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )
        self.get_messages(authority)
        self.get_messages(participant)
        broadcast_id = ack["payload"]["broadcastId"]
        controller.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": broadcast_id,
                },
            },
            namespace="/emo",
        )
        status = self.get_ack(
            self.get_messages(controller),
            "broadcast-status-1",
        )["payload"]
        persisted_snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)[
            "snapshot"
        ]
        self.assertIsInstance(status["serverTimeMs"], int)
        self.assertEqual(status["broadcast"], persisted_snapshot)
        self.assertNotIn("deliveryId", status["broadcast"])
        self.assertEqual(status["broadcast"]["broadcastRevision"], 1)
        self.assertEqual(len(status["participantStates"]), 1)
        participant_state = status["participantStates"][0]
        self.assertEqual(participant_state["clientId"], "participant-1")
        self.assertEqual(
            participant_state["deviceSessionId"],
            "device:participant-1",
        )
        self.assertEqual(participant_state["syncStatus"], "pending")
        self.assertTrue(participant_state["online"])

    def test_feedback_applied_confirms_only_requesting_participant(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)
        context_before = getPlaybackContextState("context-broadcast-source")
        snapshot_before = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )["snapshot"]
        request_payload = self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            positionMs=1234,
        )

        messages = self.get_messages(participant)
        confirmation = self._push(messages, "broadcast.feedback")
        self.assertFalse(
            any(message["action"] == "system.ack" for message in messages)
        )
        self.assertNotIn("requestId", confirmation)
        self.assertEqual(
            confirmation["payload"]["sourceClientId"],
            "participant-1",
        )
        for field_name in (
            "deliveryId",
            "executionStatus",
            "appliedBroadcastRevision",
            "queueIndex",
            "trackId",
            "state",
            "positionMs",
            "playbackRate",
            "clientSeq",
        ):
            self.assertEqual(
                confirmation["payload"][field_name],
                request_payload[field_name],
            )
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(controller), [])
        persisted_after = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(persisted_after["snapshot"], snapshot_before)
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            context_before,
        )

        controller.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-feedback-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                },
            },
            namespace="/emo",
        )
        status = self.get_ack(
            self.get_messages(controller),
            "broadcast-status-feedback-1",
        )["payload"]["participantStates"][0]
        self.assertEqual(status["syncStatus"], "applied")
        self.assertEqual(status["appliedBroadcastRevision"], 1)
        self.assertEqual(status["positionMs"], 1234)
        self.assertEqual(status["lastFeedbackClientSeq"], 1)
        self.assertEqual(
            status["appliedAtServerMs"],
            status["lastFeedbackAtServerMs"],
        )

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            request_id="broadcast-feedback-replay-1",
            positionMs=1234,
        )
        replay = self._push(
            self.get_messages(participant),
            "broadcast.feedback",
        )
        self.assertEqual(replay["payload"], confirmation["payload"])

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            request_id="broadcast-feedback-conflict-1",
            positionMs=1235,
        )
        conflict = self.get_error(
            self.get_messages(participant),
            "broadcast-feedback-conflict-1",
        )
        self.assertEqual(
            conflict["payload"]["code"],
            "client_sequence_conflict",
        )
        self.assertEqual(conflict["payload"]["currentClientSeq"], 1)

    def test_feedback_confirmation_emit_failure_replays_cached_result(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)

        with mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=RuntimeError("injected feedback confirmation failure"),
        ):
            request_payload = self.send_broadcast_feedback(
                participant,
                start_ack["broadcastId"],
                delivery,
                request_id="broadcast-feedback-emit-failure-1",
                positionMs=1234,
            )

        self.assertEqual(self.get_messages(participant), [])
        self.assertEqual(
            db.EmoBroadcastFeedbackSettlement.select().count(),
            1,
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(
            persisted["participantStates"][0]["appliedPositionMs"],
            1234,
        )

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            request_id="broadcast-feedback-emit-failure-1",
            positionMs=1234,
        )
        replay = self._push(
            self.get_messages(participant),
            "broadcast.feedback",
        )
        for field_name, field_value in request_payload.items():
            self.assertEqual(replay["payload"][field_name], field_value)
        self.assertEqual(
            db.EmoBroadcastFeedbackSettlement.select().count(),
            1,
        )

    def test_feedback_rejection_replays_one_private_resync(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)
        invalid_delivery = dict(
            delivery,
            broadcastRevision=2,
            deliveryId="unknown-delivery",
        )

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            invalid_delivery,
            request_id="broadcast-feedback-ahead-1",
        )

        messages = self.get_messages(participant)
        rejected = self._push(messages, "broadcast.feedback.rejected")
        resync = self._push(messages, "broadcast.resync")
        self.assertEqual(
            [
                message["action"]
                for message in messages
                if message["action"].startswith("broadcast.")
            ],
            ["broadcast.feedback.rejected", "broadcast.resync"],
        )
        self.assertNotIn("requestId", rejected)
        self.assertEqual(rejected["payload"]["errorCode"], "revision_ahead")
        self.assertEqual(rejected["payload"]["currentBroadcastRevision"], 1)
        self.assertEqual(resync["payload"]["broadcastRevision"], 1)
        self.assertNotEqual(
            resync["payload"]["deliveryId"],
            delivery["deliveryId"],
        )
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(controller), [])

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            invalid_delivery,
            request_id="broadcast-feedback-ahead-replay-1",
        )
        replay_messages = self.get_messages(participant)
        replay_rejected = self._push(
            replay_messages,
            "broadcast.feedback.rejected",
        )
        replay_resync = self._push(replay_messages, "broadcast.resync")
        self.assertEqual(replay_rejected["payload"], rejected["payload"])
        self.assertEqual(replay_resync["payload"], resync["payload"])
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 1)
        self.assertEqual(len(persisted["deliveries"]), 2)
        self.assertEqual(
            persisted["participantStates"][0]["targetDeliveryId"],
            resync["payload"]["deliveryId"],
        )

        controller.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-after-rejection-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                },
            },
            namespace="/emo",
        )
        self.get_ack(
            self.get_messages(controller),
            "broadcast-status-after-rejection-1",
        )
        self.assertEqual(
            len(
                emo_ws.getPersistentBroadcastState(
                    start_ack["broadcastId"]
                )["deliveries"]
            ),
            2,
        )

    def _ping_member(self, client: SocketIOTestClient, index: int) -> list:
        client.emit(
            "message",
            {"type": "system", "action": "system.ping",
             "requestId": f"warmup-{index}", "payload": {}},
            namespace="/emo",
        )
        messages = self.get_messages(client)
        self.assertEqual(messages[0]["action"], "system.pong")
        self.assertEqual(messages[0]["requestId"], f"warmup-{index}")
        return messages

    def test_ordinary_reconnect_gets_one_resync_before_context_mutation(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        initial_delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)
        before = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])

        participant.disconnect(namespace="/emo")
        self.get_messages(authority)
        self.get_messages(controller)
        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-participant-reconnect-1",
        )
        register_messages = self.register_device(
            reconnected,
            "register-participant-reconnect-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "effectiveAtPlayback": True,
                },
            },
        )

        self.get_ack(
            register_messages,
            "register-participant-reconnect-1",
        )
        self.assertFalse(any(m["action"].startswith("broadcast.") for m in register_messages))
        for index in (1, 2):
            self.assertEqual(len(self._ping_member(reconnected, index)), 1)
        self.assertEqual(
            len(emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])["deliveries"]), 1
        )
        warmed = self._ping_member(reconnected, 3)
        self.assertEqual([m["action"] for m in warmed], ["system.pong", "broadcast.resync"])
        resync = warmed[1]
        self.assertEqual(len(self._ping_member(reconnected, 4)), 1)
        self.assertEqual(resync["payload"]["broadcastRevision"], 1)
        self.assertNotEqual(
            resync["payload"]["deliveryId"],
            initial_delivery["deliveryId"],
        )
        self.assertIn("effectiveAtServerMs", resync["payload"])
        self.assertEqual(
            [
                message
                for message in self.get_messages(authority)
                if message["action"] == "broadcast.resync"
            ],
            [],
        )
        self.assertEqual(
            [
                message
                for message in self.get_messages(controller)
                if message["action"] == "broadcast.resync"
            ],
            [],
        )
        after = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(after["snapshot"], before["snapshot"])
        self.assertEqual(after["snapshot"]["broadcastRevision"], 1)
        self.assertEqual(len(after["deliveries"]), 2)

        reconnected.emit(
            "message",
            {
                "type": "command",
                "action": "playback.context.ensure",
                "requestId": "ordinary-ensure-after-resync-1",
                "payload": {
                    "deviceSessionId": "device:participant-1",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "state": "paused",
                },
            },
            namespace="/emo",
        )
        barrier = self.get_error(
            self.get_messages(reconnected),
            "ordinary-ensure-after-resync-1",
        )
        self.assertEqual(barrier["payload"]["code"], "conflict")
        self.assertEqual(
            len(
                emo_ws.getPersistentBroadcastState(
                    start_ack["broadcastId"]
                )["deliveries"]
            ),
            2,
        )

        self.send_broadcast_feedback(
            reconnected,
            start_ack["broadcastId"],
            initial_delivery,
            request_id="broadcast-feedback-old-attempt-1",
        )
        stale_messages = self.get_messages(reconnected)
        rejected = self._push(
            stale_messages,
            "broadcast.feedback.rejected",
        )
        replacement = self._push(stale_messages, "broadcast.resync")
        self.assertEqual(rejected["payload"]["errorCode"], "revision_unknown")
        self.assertEqual(rejected["payload"]["rejectedBroadcastRevision"], 1)
        self.assertNotEqual(
            replacement["payload"]["deliveryId"],
            resync["payload"]["deliveryId"],
        )
        current = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(
            current["participantStates"][0]["targetDeliveryId"],
            replacement["payload"]["deliveryId"],
        )
        current_deliveries = [
            delivery for delivery in current["deliveries"]
            if delivery["isCurrent"]
        ]
        self.assertEqual(len(current_deliveries), 1)
        self.assertEqual(
            current_deliveries[0]["deliveryId"],
            replacement["payload"]["deliveryId"],
        )

    def test_member_warmup_resync_uses_latest_seek_without_duplicate_push(self) -> None:
        authority, participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(controller, participants=["participant-1"])
        initial = self._push(self.get_messages(participant))["payload"]
        participant.disconnect(namespace="/emo")
        reconnected = self.connect_authenticated_client("alice", "Alic3", "auth-warmup")
        self.register_device(
            reconnected, "register-warmup",
            {"clientId": "participant-1", "deviceSessionId": "device:participant-1",
             "roles": ["player"], "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                                                   "effectiveAtPlayback": True}},
        )
        self.assertEqual(len(self._ping_member(reconnected, 1)), 1)
        self.update_source_playback(
            authority, 2, emo_ws._server_time_ms(), origin="localUser",
            executionStatus="committed", intentId="warmup-seek", epoch=1,
            observedControlVersion=1, queueIndex=0, positionMs=5500,
        )
        self._push(self.get_messages(controller), "broadcast.seek")
        self.assertFalse(any(
            m["action"].startswith("broadcast.") for m in self.get_messages(reconnected)
        ))
        self.assertEqual(len(self._ping_member(reconnected, 2)), 1)
        warmed = self._ping_member(reconnected, 3)
        self.assertEqual([m["action"] for m in warmed], ["system.pong", "broadcast.resync"])
        resync = warmed[1]["payload"]
        self.assertEqual(resync["broadcastId"], initial["broadcastId"])
        self.assertEqual(resync["broadcastRevision"], 2)
        self.assertGreaterEqual(resync["positionMs"], 5500)
        self.assertGreaterEqual(resync["effectiveAtServerMs"] - resync["serverTimeMs"], 250)
        self.assertEqual(len(self._ping_member(reconnected, 4)), 1)

    def test_source_disconnect_waits_then_fresh_update_resumes(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        context_before = getPlaybackContextState("context-broadcast-source")

        authority.disconnect(namespace="/emo")

        waiting = self._push(
            self.get_messages(participant),
            "broadcast.waiting",
        )
        observer_waiting = self._push(
            self.get_messages(controller),
            "broadcast.waiting",
        )
        self.assertEqual(waiting["payload"]["lifecycleState"], "waitingForSource")
        self.assertEqual(waiting["payload"]["state"], "paused")
        self.assertEqual(waiting["payload"]["broadcastRevision"], 2)
        self.assertEqual(
            observer_waiting["payload"]["broadcastRevision"],
            2,
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            context_before,
        )

        reconnected = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.assertFalse(
            any(
                message["action"] == "broadcast.resume"
                for message in self.get_messages(participant)
            )
        )
        self.sync_source_queue(
            reconnected,
            ["replacement-song"],
            current_index=0,
            position_ms=1100,
            request_id="source-queue-while-waiting-1",
        )
        blocked = self.get_error(
            self.get_messages(reconnected),
            "source-queue-while-waiting-1",
        )
        self.assertEqual(blocked["payload"]["code"], "conflict")
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])[
                "snapshot"
            ]["broadcastRevision"],
            2,
        )
        self.report_source_state(reconnected, client_seq=1)

        source_messages = self.get_messages(reconnected)
        source_resume = self._push(source_messages, "broadcast.resume")
        ordinary_resume = self._push(
            self.get_messages(participant),
            "broadcast.resume",
        )
        observer_resume = self._push(
            self.get_messages(controller),
            "broadcast.resume",
        )
        for message in (source_resume, ordinary_resume, observer_resume):
            self.assertEqual(message["payload"]["lifecycleState"], "active")
            self.assertEqual(message["payload"]["broadcastRevision"], 3)
            self.assertEqual(message["payload"]["state"], "playing")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["snapshot"]["lifecycleState"], "active")
        self.assertIsNone(persisted["authorityDisconnectDeadlineMs"])
        context_after = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(
            (
                context_after["epoch"],
                context_after["version"],
                context_after["queueRevision"],
                context_after["controlVersion"],
            ),
            (
                context_before["epoch"],
                context_before["version"],
                context_before["queueRevision"],
                context_before["controlVersion"],
            ),
        )

    def _reconnect_broadcast_source(self):
        return self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )

    def _stage_source_reconnect(self, index=1):
        authority, participant, controller = self.connect_broadcast_devices()
        broadcast_id = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]["broadcastId"]
        self.get_messages(participant)
        authority.disconnect(namespace="/emo")
        waiting = self._push(self.get_messages(participant), "broadcast.waiting")[
            "payload"
        ]
        original_deadline = emo_ws.getPersistentBroadcastState(broadcast_id)[
            "authorityDisconnectDeadlineMs"
        ]
        source = self._reconnect_broadcast_source()
        queue = waiting["queueSongIds"]
        before = getPlaybackContextState("context-broadcast-source")
        observation = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.sync_source_queue(
            source,
            queue,
            current_index=index,
            sampled_at_ms=int(time.time() * 1000) - 3000,
        )
        error = self.get_error(self.get_messages(source), "source-queue-sync-1")
        self.assertIn("not fresh", error["payload"]["message"])
        self.assertEqual(getPlaybackContextState("context-broadcast-source"), before)
        self.sync_source_queue(
            source,
            queue,
            current_index=index,
            position_ms=400,
            request_id="fresh-queue",
        )
        self.get_ack(self.get_messages(source), "fresh-queue")
        current = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(current["currentIndex"], index)
        control_delta = int(before["currentIndex"] != index)
        self.assertEqual(
            current["controlVersion"], before["controlVersion"] + control_delta
        )
        stored = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(stored["broadcastRevision"], waiting["broadcastRevision"] + 1)
        self.assertEqual(stored["trackId"], queue[index])
        self.assertEqual(stored["sourceQueueRevision"], current["queueRevision"])
        self.assertEqual(stored["sourceControlVersion"], current["controlVersion"])
        self.assertEqual(stored["lifecycleState"], "waitingForSource")
        self.assertEqual(stored["state"], "paused")
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(broadcast_id)[
                "authorityDisconnectDeadlineMs"
            ],
            original_deadline,
        )
        self._push(self.get_messages(participant), "broadcast.waiting")
        self.assertEqual(
            getDevicePlaybackState("context-broadcast-source", "authority-1"),
            observation,
        )
        return source, participant, broadcast_id, stored, original_deadline

    def _check_cross_track_reconnect(self, actual_state):
        source, participant, broadcast_id, stored, _ = self._stage_source_reconnect()
        queue = stored["queueSongIds"]
        version = stored["sourceControlVersion"]
        for seq, track, sampled, applied in (
            (1, queue[0], int(time.time() * 1000), version),
            (2, queue[1], int(time.time() * 1000) - 3000, version),
            (3, queue[1], int(time.time() * 1000), version - 1),
        ):
            self.update_source_playback(
                source,
                seq,
                sampled,
                state=actual_state,
                trackId=track,
                appliedControlVersion=applied,
            )
            self.get_error(self.get_messages(source), "source-update-%d" % seq)
            self.assertEqual(
                emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"], stored
            )
        sampled_at = int(time.time() * 1000)
        self.update_source_playback(
            source, 4, sampled_at, state=actual_state, trackId=queue[1], positionMs=1234
        )
        resumed = self._push(self.get_messages(participant), "broadcast.resume")[
            "payload"
        ]
        self.assertEqual(resumed["trackId"], queue[1])
        self.assertEqual(resumed["currentIndex"], 1)
        self.assertEqual(resumed["state"], actual_state)
        self.assertEqual(resumed["broadcastRevision"], stored["broadcastRevision"] + 1)
        self.assertEqual(resumed["sourceControlVersion"], version)
        self.assertEqual(resumed["lifecycleState"], "active")
        if actual_state == "paused":
            self.assertEqual(resumed["positionMs"], 1234)
        self.update_source_playback(
            source, 4, sampled_at, state=actual_state, trackId=queue[1], positionMs=1234
        )
        self.assertFalse(
            any(
                m["action"] == "broadcast.resume"
                for m in self.get_messages(participant)
            )
        )

    def test_reconnect_after_natural_next_resumes_actual_playing_track(self):
        self._check_cross_track_reconnect("playing")

    def test_reconnect_after_natural_next_resumes_actual_paused_track(self):
        self._check_cross_track_reconnect("paused")

    def test_two_concurrent_source_reports_create_one_resume_revision(self):
        source, participant, broadcast_id, waiting, _ = self._stage_source_reconnect()
        read_broadcast = emo_ws.findNonterminalBroadcastForContext
        both_read_waiting = threading.Barrier(2)

        def read_before_either_commit(*args):
            result = read_broadcast(*args)
            both_read_waiting.wait(timeout=5)
            return result

        def report(seq):
            self.update_source_playback(
                source, seq, int(time.time() * 1000), trackId=waiting["trackId"]
            )

        with mock.patch.object(
            emo_ws, "findNonterminalBroadcastForContext", read_before_either_commit
        ), ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(report, (1, 2)))
        resumes = [
            message for message in self.get_messages(participant)
            if message["action"] == "broadcast.resume"
        ]
        self.assertEqual(len(resumes), 1)
        committed = emo_ws.getPersistentBroadcastState(broadcast_id)
        self.assertEqual(
            committed["broadcastRevision"], waiting["broadcastRevision"] + 1
        )
        self.assertEqual(committed["snapshot"]["trackId"], waiting["trackId"])
        conflicts = [
            message
            for message in self.get_messages(source)
            if message["action"] == "system.error"
        ]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["payload"]["code"], "conflict")
        self.assertIs(conflicts[0]["payload"]["retryable"], True)
        self.assertIn(conflicts[0]["requestId"], {"source-update-1", "source-update-2"})
        report(3)
        self.assertEqual(
            getDevicePlaybackState("context-broadcast-source", "authority-1")[
                "clientSeq"
            ],
            3,
        )

    def test_position_only_sync_while_waiting_resumes_after_actual_feedback(self):
        source, participant, _, stored, _ = self._stage_source_reconnect(index=0)
        self.update_source_playback(
            source,
            1,
            int(time.time() * 1000),
            state="paused",
            trackId=stored["trackId"],
            positionMs=450,
        )
        resumed = self._push(self.get_messages(participant), "broadcast.resume")[
            "payload"
        ]
        self.assertEqual(resumed["positionMs"], 450)
        self.assertEqual(resumed["state"], "paused")
        self.assertEqual(
            resumed["sourceControlVersion"], stored["sourceControlVersion"]
        )

    def test_second_reconnect_must_confirm_the_staged_occurrence_on_its_own_connection(
        self,
    ):
        previous, participant, broadcast_id, stored, original_deadline = (
            self._stage_source_reconnect()
        )
        previous.disconnect(namespace="/emo")
        source = self._reconnect_broadcast_source()
        self.update_source_playback(
            source, 1, int(time.time() * 1000), trackId=stored["trackId"]
        )
        error = self.get_error(self.get_messages(source), "source-update-1")
        self.assertIn("confirmed on this connection", error["payload"]["message"])
        self.sync_source_queue(
            source,
            stored["queueSongIds"],
            current_index=1,
            request_id="confirm-own-queue",
        )
        self.get_ack(self.get_messages(source), "confirm-own-queue")
        waiting = self._push(self.get_messages(participant), "broadcast.waiting")[
            "payload"
        ]
        self.assertEqual(
            waiting["sourceQueueRevision"], stored["sourceQueueRevision"] + 1
        )
        self.assertEqual(
            waiting["sourceControlVersion"], stored["sourceControlVersion"]
        )
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(broadcast_id)[
                "authorityDisconnectDeadlineMs"
            ],
            original_deadline,
        )
        self.update_source_playback(
            source, 2, int(time.time() * 1000), trackId=stored["trackId"]
        )
        resumed = self._push(self.get_messages(participant), "broadcast.resume")[
            "payload"
        ]
        self.assertEqual(resumed["trackId"], stored["trackId"])
        self.assertEqual(resumed["broadcastRevision"], waiting["broadcastRevision"] + 1)

    def test_staged_queue_cannot_resume_after_original_disconnect_deadline(self):
        source, participant, broadcast_id, stored, deadline = (
            self._stage_source_reconnect()
        )
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=deadline):
            self.sync_source_queue(
                source,
                stored["queueSongIds"],
                current_index=0,
                sampled_at_ms=deadline,
                request_id="expired-queue",
            )
            error = self.get_error(self.get_messages(source), "expired-queue")
            self.assertIn("deadline expired", error["payload"]["message"])
            self.update_source_playback(source, 1, deadline, trackId=stored["trackId"])
            self.assertIn(
                "deadline expired",
                self.get_error(self.get_messages(source), "source-update-1")["payload"][
                    "message"
                ],
            )
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"], stored
        )
        mutations = emo_ws.sweepBroadcastAuthorityDisconnectDeadlines(deadline)
        self.assertEqual(len(mutations), 1)
        emo_ws._emit_r18_broadcast_projection(mutations[0])
        stop = self._push(self.get_messages(participant), "broadcast.stop")["payload"]
        self.update_source_playback(
            source, 2, int(time.time() * 1000), trackId=stored["trackId"]
        )
        # Actual playback may complete the staged cursor as a solo source.
        # No late report is allowed to revive the group.
        events = self.get_messages(source)
        self._push(events, "playback.update")
        self.assertFalse(any(m["action"] == "broadcast.resume" for m in events))
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"][
                "broadcastRevision"
            ],
            stop["broadcastRevision"],
        )

    def test_owner_and_ordinary_disconnect_do_not_change_lifecycle(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)

        controller.disconnect(namespace="/emo")
        participant.disconnect(namespace="/emo")

        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["lifecycleState"], "active")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 1)
        self.assertIsNone(persisted["authorityDisconnectDeadlineMs"])
        self.assertFalse(
            any(
                message["action"] in {
                    "broadcast.waiting",
                    "broadcast.stop",
                }
                for message in self.get_messages(authority)
            )
        )

    def test_different_source_device_session_cannot_resume_waiting(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        authority.disconnect(namespace="/emo")
        self.get_messages(participant)
        self.get_messages(controller)
        replacement = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-replacement",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )

        self.report_source_state(replacement, client_seq=1)

        error = self.get_error(
            self.get_messages(replacement),
            "source-state-1",
        )
        self.assertEqual(error["payload"]["code"], "forbidden")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["lifecycleState"], "waitingForSource")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)

    def test_source_disconnect_timeout_terminals_and_cannot_revive(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        authority.disconnect(namespace="/emo")
        self._push(self.get_messages(participant), "broadcast.waiting")
        self._push(self.get_messages(controller), "broadcast.waiting")
        waiting = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])

        terminal = emo_ws.sweepBroadcastAuthorityDisconnectDeadlines(
            waiting["authorityDisconnectDeadlineMs"]
        )
        self.assertEqual(len(terminal), 1)
        emo_ws._emit_r18_broadcast_projection(terminal[0])

        ordinary_stop = self._push(
            self.get_messages(participant),
            "broadcast.stop",
        )
        observer_stop = self._push(
            self.get_messages(controller),
            "broadcast.stop",
        )
        self.assertEqual(ordinary_stop["payload"]["broadcastRevision"], 3)
        self.assertEqual(observer_stop["payload"]["lifecycleState"], "stopped")
        reconnected = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-1",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.report_source_state(reconnected, client_seq=1)
        self.assertFalse(
            any(
                message["action"] == "broadcast.resume"
                for message in self.get_messages(reconnected)
            )
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["lifecycleState"], "stopped")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 3)

    def test_feedback_failed_then_applied_converges_status(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            execution_status="failed",
            errorCode="track_load_failed",
            errorMessage="Unable to load target",
        )
        failed = self._push(
            self.get_messages(participant),
            "broadcast.feedback",
        )
        self.assertEqual(failed["payload"]["executionStatus"], "failed")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        failed_state = persisted["participantStates"][0]
        self.assertEqual(failed_state["syncStatus"], "failed")
        self.assertEqual(failed_state["failedErrorCode"], "track_load_failed")
        controller.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-failed-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                },
            },
            namespace="/emo",
        )
        failed_status = self.get_ack(
            self.get_messages(controller),
            "broadcast-status-failed-1",
        )["payload"]["participantStates"][0]
        self.assertEqual(failed_status["syncStatus"], "failed")
        self.assertEqual(failed_status["failedBroadcastRevision"], 1)
        self.assertEqual(failed_status["errorCode"], "track_load_failed")
        self.assertEqual(
            failed_status["errorMessage"],
            "Unable to load target",
        )

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            delivery,
            request_id="broadcast-feedback-applied-2",
            client_seq=2,
            positionMs=1300,
        )
        applied = self._push(
            self.get_messages(participant),
            "broadcast.feedback",
        )
        self.assertEqual(applied["payload"]["executionStatus"], "applied")
        converged = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )["participantStates"][0]
        self.assertEqual(converged["syncStatus"], "applied")
        self.assertIsNone(converged["failedBroadcastRevision"])
        self.assertIsNone(converged["failedErrorCode"])

    def test_feedback_deadline_timeout_preserves_snapshot_and_deadline(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        before = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        participant_before = before["participantStates"][0]

        timed_out = emo_ws.sweepBroadcastFeedbackDeadlines(
            participant_before["feedbackDeadlineAtServerMs"]
        )

        self.assertEqual(len(timed_out), 1)
        after = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        participant_after = after["participantStates"][0]
        self.assertEqual(after["snapshot"], before["snapshot"])
        self.assertEqual(participant_after["syncStatus"], "timedOut")
        self.assertEqual(
            participant_after["timedOutBroadcastRevision"],
            participant_before["deadlineBroadcastRevision"],
        )
        self.assertEqual(
            participant_after["feedbackDeadlineAtServerMs"],
            participant_before["feedbackDeadlineAtServerMs"],
        )
        controller.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-timeout-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                },
            },
            namespace="/emo",
        )
        status = self.get_ack(
            self.get_messages(controller),
            "broadcast-status-timeout-1",
        )["payload"]["participantStates"][0]
        self.assertEqual(status["syncStatus"], "timedOut")
        self.assertEqual(status["errorCode"], "feedback_timeout")
        self.assertEqual(
            status["timedOutBroadcastRevision"],
            status["deadlineBroadcastRevision"],
        )

    def test_active_feedback_uses_flac_samples_at_the_end_of_the_track(self):
        _, participant, controller = self.connect_broadcast_devices()
        receipt = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(self.get_messages(participant))["payload"]
        path = Path(__file__).resolve().parents[1] / "assets/formats/silence.flac"
        # This real FLAC has 214272 samples at 44100 Hz (4858.775... ms).
        track = mock.Mock(duration=4, path=str(path))
        with mock.patch.object(
            db.Track, "get_or_none", return_value=track
        ), mock.patch.object(
            emo_ws,
            "getVerifiedTrackTailDurationMs",
            wraps=emo_ws.getVerifiedTrackTailDurationMs,
        ) as verify:
            self.send_broadcast_feedback(
                participant,
                receipt["broadcastId"],
                delivery,
                positionMs=4000,
            )
            self._push(self.get_messages(participant), "broadcast.feedback")
            verify.assert_not_called()
            self.send_broadcast_feedback(
                participant,
                receipt["broadcastId"],
                delivery,
                positionMs=4859,
                client_seq=2,
                request_id="at-eof",
            )
            accepted = self._push(self.get_messages(participant), "broadcast.feedback")
            self.assertEqual(accepted["payload"]["positionMs"], 4859)
            self.send_broadcast_feedback(
                participant,
                receipt["broadcastId"],
                delivery,
                client_seq=3,
                request_id="beyond-eof",
                positionMs=4860,
            )
            error = self.get_error(self.get_messages(participant), "beyond-eof")
            self.assertEqual(error["payload"]["code"], "bad_request")
            verify.reset_mock()
            self.send_broadcast_feedback(
                participant,
                receipt["broadcastId"],
                delivery,
                client_seq=4,
                request_id="beyond-catalog-second",
                positionMs=5001,
            )
            error = self.get_error(
                self.get_messages(participant), "beyond-catalog-second"
            )
            self.assertEqual(error["payload"]["code"], "bad_request")
            verify.assert_not_called()
        participant_state = emo_ws.getPersistentBroadcastState(
            receipt["broadcastId"], include_ledger=False
        )["participantStates"][0]
        self.assertEqual(participant_state["appliedPositionMs"], 4859)

    def test_terminal_transition_during_tail_check_preserves_the_terminal_boundary(
        self,
    ):
        _, participant, controller = self.connect_broadcast_devices()
        receipt = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]
        broadcast_id = receipt["broadcastId"]
        delivery = self._push(self.get_messages(participant))["payload"]

        def stop_broadcast():
            controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.stop",
                    "requestId": "stop-during-file-read",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": broadcast_id,
                    },
                },
                namespace="/emo",
            )

        def verify_after_stop(track_id, catalog_duration_ms):
            self.assertFalse(db.db.in_transaction())
            # A different thread must be able to acquire the broadcast lock.
            pool.submit(stop_broadcast).result(timeout=5)
            self.get_ack(self.get_messages(controller), "stop-during-file-read")
            return 192881

        with ThreadPoolExecutor(max_workers=1) as pool, mock.patch.object(
            emo_ws, "getTrackDurationMs", return_value=192000
        ), mock.patch.object(
            emo_ws, "getVerifiedTrackTailDurationMs", side_effect=verify_after_stop
        ) as verify:
            self.send_broadcast_feedback(
                participant, broadcast_id, delivery, positionMs=192148
            )
            verify.assert_called_once_with(delivery["trackId"], 192000)
        messages = self.get_messages(participant)
        self.assertEqual(
            self.get_error(messages, "broadcast-feedback-1")["payload"]["code"],
            "bad_request",
        )
        self.assertFalse(any(m["action"] == "broadcast.feedback" for m in messages))
        terminal = emo_ws.getPersistentBroadcastState(
            broadcast_id, include_ledger=False
        )
        self.assertEqual(terminal["lifecycleState"], "stopped")
        self.assertTrue(terminal["participantStates"][0]["restorePending"])

    def test_source_cannot_send_broadcast_feedback(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        delivery = self._push(
            self.get_messages(participant),
            "broadcast.start",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(controller)
        source_delivery = dict(delivery)
        self.send_broadcast_feedback(
            authority,
            start_ack["broadcastId"],
            source_delivery,
            request_id="broadcast-feedback-source-1",
            deviceSessionId="device:authority-1",
        )
        error = self.get_error(
            self.get_messages(authority),
            "broadcast-feedback-source-1",
        )
        self.assertEqual(error["payload"]["code"], "forbidden")

    def test_terminal_feedback_confirms_restore_and_releases_pair_fence(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        self.sync_source_queue(
            authority,
            [],
            position_ms=0,
            request_id="source-clear-terminal-feedback-1",
        )
        self.get_messages(authority)
        terminal_delivery = self._push(
            self.get_messages(participant),
            "broadcast.stop",
        )["payload"]
        self.get_messages(controller)

        self.send_broadcast_feedback(
            participant,
            start_ack["broadcastId"],
            terminal_delivery,
            request_id="broadcast-terminal-feedback-1",
            state="stopped",
            restoreCompleted=True,
        )

        confirmation = self._push(
            self.get_messages(participant),
            "broadcast.feedback",
        )
        self.assertEqual(confirmation["payload"]["state"], "stopped")
        self.assertTrue(confirmation["payload"]["restoreCompleted"])
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        participant_state = persisted["participantStates"][0]
        self.assertFalse(participant_state["restorePending"])
        self.assertTrue(participant_state["terminalConfirmed"])
        self.assertEqual(
            db.EmoBroadcastFence.select().where(
                (db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"])
                & (db.EmoBroadcastFence.role == "ordinary")
            ).count(),
            0,
        )

    def test_compact_restore_drains_when_broadcast_capability_is_false(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        self.sync_source_queue(
            authority,
            [],
            position_ms=0,
            request_id="source-clear-before-compaction-1",
        )
        self.get_messages(authority)
        self._push(self.get_messages(participant), "broadcast.stop")
        self.get_messages(controller)
        emo_ws.compactExpiredBroadcastStates(now_ms=9999999999999)
        self.assertIsNone(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        )
        participant.disconnect(namespace="/emo")
        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-compact-restore-1",
        )
        register_messages = self.register_device(
            reconnected,
            "register-compact-restore-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "effectiveAtPlayback": True,
                    "supportsBroadcast": False,
                },
            },
        )

        register_ack = self.get_ack(
            register_messages,
            "register-compact-restore-1",
        )
        self.assertFalse(
            register_ack["payload"]["negotiatedCapabilities"][
                "supportsBroadcast"
            ]
        )
        restore = self._push(register_messages, "broadcast.restore")
        reconnected.emit(
            "message",
            {
                "type": "event",
                "action": "broadcast.feedback",
                "requestId": "broadcast-feedback-compact-stale-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "deviceSessionId": "device:participant-1",
                    "deliveryId": "stale-compact-delivery",
                    "executionStatus": "applied",
                    "appliedBroadcastRevision": restore["payload"][
                        "terminalBroadcastRevision"
                    ],
                    "queueIndex": restore["payload"]["queueIndex"],
                    "trackId": restore["payload"]["trackId"],
                    "state": "stopped",
                    "positionMs": restore["payload"]["positionMs"],
                    "playbackRate": restore["payload"]["playbackRate"],
                    "restoreCompleted": True,
                    "clientSeq": 1,
                },
            },
            namespace="/emo",
        )
        rejection_messages = self.get_messages(reconnected)
        rejected = self._push(
            rejection_messages,
            "broadcast.feedback.rejected",
        )
        self.assertEqual(rejected["payload"]["errorCode"], "revision_unknown")
        replacement_restore = self._push(
            rejection_messages,
            "broadcast.restore",
        )
        self.assertNotEqual(
            replacement_restore["payload"]["deliveryId"],
            restore["payload"]["deliveryId"],
        )
        restore = replacement_restore
        reconnected.emit(
            "message",
            {
                "type": "state",
                "action": "broadcast.status",
                "requestId": "broadcast-status-compact-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                },
            },
            namespace="/emo",
        )
        status_messages = self.get_messages(reconnected)
        self.assertTrue(
            any(
                message["action"] == "system.ack"
                and message.get("requestId")
                == "broadcast-status-compact-1"
                for message in status_messages
            ),
            status_messages,
        )
        recovery = self.get_ack(
            status_messages,
            "broadcast-status-compact-1",
        )["payload"]["recovery"]
        self.assertEqual(recovery, restore["payload"])

        reconnected.emit(
            "message",
            {
                "type": "event",
                "action": "broadcast.feedback",
                "requestId": "broadcast-feedback-compact-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "deviceSessionId": "device:participant-1",
                    "deliveryId": restore["payload"]["deliveryId"],
                    "executionStatus": "applied",
                    "appliedBroadcastRevision": restore["payload"][
                        "terminalBroadcastRevision"
                    ],
                    "queueIndex": restore["payload"]["queueIndex"],
                    "trackId": restore["payload"]["trackId"],
                    "state": "stopped",
                    "positionMs": restore["payload"]["positionMs"],
                    "playbackRate": restore["payload"]["playbackRate"],
                    "restoreCompleted": True,
                    "clientSeq": 2,
                },
            },
            namespace="/emo",
        )
        confirmation = self._push(
            self.get_messages(reconnected),
            "broadcast.feedback",
        )
        self.assertTrue(confirmation["payload"]["restoreCompleted"])
        self.assertEqual(
            emo_ws.listTerminalRecoveries("alice"),
            [],
        )
        self.assertEqual(
            db.EmoBroadcastFence.select().where(
                (db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"])
                & (db.EmoBroadcastFence.role == "ordinary")
            ).count(),
            0,
        )

    def test_source_terminal_replay_clears_ui_without_feedback(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        self.sync_source_queue(
            authority,
            [],
            position_ms=0,
            request_id="source-clear-before-source-replay-1",
        )
        self.get_messages(authority)
        self.get_messages(participant)
        self.get_messages(controller)
        authority.disconnect(namespace="/emo")
        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-source-terminal-replay-1",
        )
        messages = self.register_device(
            reconnected,
            "register-source-terminal-replay-1",
            {
                "clientId": "authority-1",
                "deviceSessionId": "device:authority-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "effectiveAtPlayback": True,
                    "supportsBroadcast": False,
                },
            },
        )

        stop = self._push(messages, "broadcast.stop")
        self.assertEqual(stop["payload"]["broadcastId"], start_ack["broadcastId"])
        self.assertNotIn("deliveryId", stop["payload"])
        second_register = self.register_device(
            reconnected,
            "register-source-terminal-replay-2",
            {
                "clientId": "authority-1",
                "deviceSessionId": "device:authority-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "effectiveAtPlayback": True,
                    "supportsBroadcast": False,
                },
            },
        )
        self.assertFalse(
            any(message["action"] == "broadcast.stop" for message in second_register)
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertTrue(persisted["participantStates"][0]["restorePending"])
        self.assertEqual(
            db.EmoBroadcastFeedbackSettlement.select().count(),
            0,
        )

    def _restart_socketio(self):
        # Replace volatile state without invoking the normal disconnect handler.
        self.clients.clear()
        runtime = mock.patch.object(emo_ws, "state", WebSocketState())
        runtime.start()
        self.addCleanup(runtime.stop)
        emo_ws.init_socketio(self.app)

    def _restart_active_broadcast(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        original = self._push(self.get_messages(participant))["payload"]
        context_before = getPlaybackContextState("context-broadcast-source")
        self._restart_socketio()

        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(persisted["lifecycleState"], "waitingForSource")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(persisted["snapshot"]["state"], "paused")
        self.assertFalse(persisted["participantStates"][0]["restorePending"])
        self.assertEqual(persisted["snapshot"]["participants"], original["participants"])
        self.assertEqual(
            persisted["authorityDisconnectDeadlineMs"],
            persisted["snapshot"]["serverUpdatedAtMs"] + 120_000,
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            context_before,
        )
        return original, persisted

    def _register_restarted_member(self):
        member = self.connect_authenticated_client("alice", "Alic3")
        messages = self.register_device(member, "member", {
            "clientId": "participant-1",
            "deviceSessionId": "device:participant-1",
            "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True, "effectiveAtPlayback": True},
        })
        self.get_ack(messages, "member")
        return member, messages

    def test_restart_member_first_waits_for_actual_source_after_natural_next(self):
        original, persisted = self._restart_active_broadcast()
        self._restart_socketio()
        broadcast_id = original["broadcastId"]
        replayed = emo_ws.getPersistentBroadcastState(broadcast_id)
        self.assertEqual(replayed["snapshot"], persisted["snapshot"])
        self.assertEqual(
            replayed["authorityDisconnectDeadlineMs"],
            persisted["authorityDisconnectDeadlineMs"],
        )
        member, messages = self._register_restarted_member()
        paused = self._push(messages, "broadcast.resync")["payload"]
        self.assertEqual(paused["lifecycleState"], "waitingForSource")
        self.assertEqual(paused["state"], "paused")
        self.assertNotIn("effectiveAtServerMs", paused)
        self.assertNotEqual(paused["deliveryId"], original["deliveryId"])
        self.refresh_strict_clock_gate(member, "restart-member")
        source = self._reconnect_broadcast_source()
        queue = self.sync_source_queue(
            source, original["queueSongIds"], current_index=1, position_ms=1500,
        )
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self.assertEqual(
            [m["action"] for m in self.get_messages(member) if m["action"].startswith("broadcast.")],
            ["broadcast.waiting"],
        )
        # Test both sides of the queue boundary with a fixed 75 ms transit time.
        # The speed of the host must not decide which sample can resume the group.
        queue_at = queue["positionSampledAtServerMs"]
        sample = queue_at + 1
        received_at = sample + 75
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=received_at):
            for seq, stale_at in enumerate((received_at - 3000, queue_at - 1), 1):
                self.update_source_playback(source, seq, stale_at, trackId="source-song-2")
                error = self.get_error(self.get_messages(source), f"source-update-{seq}")["payload"]
                self.assertEqual(error["code"], "conflict")
                self.assertEqual(error["message"], "Source resume position sample is not fresh")
                self.assertEqual(self._broadcast_events(member), [])
                self.assertEqual(
                    emo_ws.getPersistentBroadcastState(broadcast_id)["lifecycleState"],
                    "waitingForSource",
                )
            self.update_source_playback(
                source, 3, sample, trackId="source-song-2", positionMs=4823, playbackRate=1.0,
            )
        source_events = self.get_messages(source)
        self.assertFalse(any(m["action"].startswith("player.") for m in source_events))
        notice = self._push(source_events, "broadcast.resume")["payload"]
        self.assertNotIn("deliveryId", notice)
        self.assertNotIn("effectiveAtServerMs", notice)
        resumed = self._push(self.get_messages(member), "broadcast.resume")["payload"]
        self.assertEqual(resumed["broadcastId"], broadcast_id)
        self.assertEqual(resumed["broadcastRevision"], 4)
        self.assertEqual(resumed["trackId"], "source-song-2")
        self.assertEqual(resumed["currentIndex"], 1)
        self.assertEqual(resumed["positionMs"], 4823 + resumed["effectiveAtServerMs"] - sample)
        self.assertEqual(resumed["positionMs"], notice["positionMs"])
        self.send_broadcast_feedback(member, broadcast_id, resumed)
        self._push(self.get_messages(member), "broadcast.feedback")
        active = emo_ws.getPersistentBroadcastState(broadcast_id)
        self.assertIsNone(active["authorityDisconnectDeadlineMs"])
        self.assertEqual(active["participantStates"][0]["syncStatus"], "applied")

    def test_restart_source_first_late_member_uses_fresh_position_after_warmup(self):
        original, _ = self._restart_active_broadcast()
        source = self._reconnect_broadcast_source()
        sample = int(time.time() * 1000)
        self.update_source_playback(source, 1, sample, positionMs=83000)
        notice = self._push(self.get_messages(source), "broadcast.resume")["payload"]
        self.assertEqual(notice["broadcastId"], original["broadcastId"])
        member, messages = self._register_restarted_member()
        self.assertFalse(any(m["action"].startswith("broadcast.") for m in messages))
        for index in (1, 2):
            self.assertEqual(len(self._ping_member(member, index)), 1)
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=sample + 8500):
            resync = self._push(self._ping_member(member, 3), "broadcast.resync")["payload"]
        self.assertEqual(resync["broadcastId"], original["broadcastId"])
        self.assertEqual(resync["broadcastRevision"], notice["broadcastRevision"])
        self.assertEqual(resync["state"], "playing")
        self.assertEqual(resync["positionMs"] + resync["effectiveAtServerMs"]
                         - resync["serverUpdatedAtMs"], 83000 + 8500 + 250)

    def test_restart_during_queue_sync_preserves_deadline_and_requires_new_proof(self):
        original, waiting = self._restart_active_broadcast()
        first = self._reconnect_broadcast_source()
        self.sync_source_queue(first, original["queueSongIds"], current_index=1)
        self.get_ack(self.get_messages(first), "source-queue-sync-1")
        self._restart_socketio()
        staged = emo_ws.getPersistentBroadcastState(original["broadcastId"])
        self.assertEqual(staged["authorityDisconnectDeadlineMs"],
                         waiting["authorityDisconnectDeadlineMs"])
        second = self._reconnect_broadcast_source()
        self.update_source_playback(second, 1, int(time.time() * 1000), trackId="source-song-2")
        self.get_error(self.get_messages(second), "source-update-1")
        self.sync_source_queue(second, original["queueSongIds"], current_index=1)
        self.get_ack(self.get_messages(second), "source-queue-sync-1")
        self.update_source_playback(second, 2, int(time.time() * 1000), trackId="source-song-2")
        resumed = self._push(self.get_messages(second), "broadcast.resume")["payload"]
        self.assertEqual(resumed["trackId"], "source-song-2")

    def test_restart_paused_source_stays_paused_and_stop_is_final(self):
        original, _ = self._restart_active_broadcast()
        source = self._reconnect_broadcast_source()
        self.update_source_playback(
            source, 1, int(time.time() * 1000), state="paused", positionMs=73_125,
        )
        notice = self._push(self.get_messages(source), "broadcast.resume")["payload"]
        self.assertEqual((notice["state"], notice["positionMs"]), ("paused", 73_125))
        self.assertEqual(notice["broadcastId"], original["broadcastId"])
        self._broadcast_command(source, original["broadcastId"], "broadcast.stop")
        self.get_ack(self.get_messages(source), "race-broadcast.stop")
        stopped = emo_ws.getPersistentBroadcastState(original["broadcastId"])
        self.assertEqual(stopped["lifecycleState"], "stopped")
        self._restart_socketio()
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(original["broadcastId"])["snapshot"],
            stopped["snapshot"],
        )

    def test_restart_reconciles_unconfirmed_pause_without_replaying_it(self):
        source, _, controller, broadcast_id = self._start_source_race()
        self._broadcast_command(controller, broadcast_id, "broadcast.pause", baseControlVersion=1)
        self._push(self.get_messages(source), "player.pause")
        self._restart_socketio()
        reconnected = self._reconnect_broadcast_source()
        self.update_source_playback(
            reconnected, 1, int(time.time() * 1000), appliedControlVersion=1,
            state="playing", positionMs=48000,
        )
        messages = self.get_messages(reconnected)
        self.assertFalse(any(m["action"] in {"system.error", "player.pause"} for m in messages),
                         [m["action"] for m in messages])
        resumed = self._push(messages, "broadcast.resume")["payload"]
        self.assertEqual(resumed["broadcastId"], broadcast_id)
        self.assertEqual(resumed["sourceControlVersion"], 3)
        self.assertEqual(resumed["state"], "playing")
        self.assertGreaterEqual(resumed["positionMs"], 48000)

    def test_restart_natural_completion_of_last_song_does_not_restart_it(self):
        original, _ = self._restart_active_broadcast()
        source = self._reconnect_broadcast_source()
        self.sync_source_queue(source, original["queueSongIds"], current_index=1)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self.update_source_playback(
            source, 1, int(time.time() * 1000), trackId="source-song-2",
            state="stopped", positionMs=0,
        )
        messages = self.get_messages(source)
        self.assertFalse(any(m["action"] == "system.error" for m in messages))
        resumed = self._push(messages, "broadcast.resume")["payload"]
        self.assertEqual((resumed["state"], resumed["positionMs"]), ("stopped", 0))
        self.assertEqual(resumed["sourceVersion"], getPlaybackContextState(
            "context-broadcast-source"
        )["version"])

    def test_restart_rejects_preconnection_sample_and_accepts_fresh_clock_skew(self):
        source, _, _, bid = self._start_source_race()
        sample = int(time.time() * 1000)
        self.report_source_state(source, sample, client_seq=2)
        self._push(self.get_messages(source), "playback.update")
        self._restart_socketio()
        current = self._reconnect_broadcast_source()
        # Even within the clock tolerance the last accepted body cannot be
        # reused. Keep the simulated registration independent of test speed.
        lookup = emo_ws.state.get_client_for_sid
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": (sample + 25) / 1000,
        }) as current_lookup:
            self.report_source_state(current, sample, client_seq=2)
            current_lookup.assert_called()
        events = self.get_messages(current)
        self.assertTrue(any(m["action"] == "system.error" for m in events))
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                         "waitingForSource")
        self.update_source_playback(current, 3, int(time.time() * 1000) - 30,
                                    state="paused", positionMs=4950)
        self._push(self.get_messages(current), "broadcast.resume")

    def test_restart_source_older_than_registration_fails_even_with_new_sequence(self):
        self._restart_active_broadcast()
        source = self._reconnect_broadcast_source()
        sid = emo_ws.state.get_sid_for_client("authority-1", user_name="alice")
        registered = int(emo_ws.state.get_client_for_sid(sid)["connectedAt"] * 1000)
        self.update_source_playback(source, 1, registered - 210)
        self.get_error(self.get_messages(source), "source-update-1")
        self.update_source_playback(source, 2, int(time.time() * 1000))
        self._push(self.get_messages(source), "broadcast.resume")

    def _replay_before_pause(self, skew, restart):
        source, _, _, bid = self._start_source_race()
        sample = int(time.time() * 1000)
        self.update_source_playback(source, 2, sample, positionMs=1520)
        self._push(self.get_messages(source), "playback.update")
        self.update_source_playback(source, 3, sample + 1, positionMs=7500, state="paused")
        self._push(self.get_messages(source), "playback.update")
        if restart:
            self._restart_socketio()
            self._restart_socketio()
        else:
            source.disconnect(namespace="/emo")
        source = self._reconnect_broadcast_source()
        if restart:
            self.sync_source_queue(source, ["source-song-1", "source-song-2"],
                                   current_index=0, position_ms=7500)
            self.get_ack(self.get_messages(source), "source-queue-sync-1")
        lookup = emo_ws.state.get_client_for_sid
        handler = emo_ws._handle_strict_v2_playback_update
        registered = sample + skew
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": registered / 1000,
        }), mock.patch.object(emo_ws, "_handle_strict_v2_playback_update", wraps=handler) as entry:
            self.update_source_playback(source, 2, sample, positionMs=1520)
            self.assertEqual(round(entry.call_args.args[1]["connectedAt"] * 1000), registered)
            self.get_error(self.get_messages(source), "source-update-2")
            self.update_source_playback(source, 3, sample + 1, positionMs=7500, state="paused")
            self.get_error(self.get_messages(source), "source-update-3")
            self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                             "waitingForSource")
            fresh = max(registered, int(time.time() * 1000))
            self.update_source_playback(source, 4, fresh, positionMs=7550, state="paused")
            resumed = self._push(self.get_messages(source), "broadcast.resume")["payload"]
            self.assertEqual((resumed["state"], resumed["positionMs"]), ("paused", 7550))

    def test_replay_play_before_pause_after_double_restart(self):
        self._replay_before_pause(60, True)

    def test_replay_play_before_pause_after_reconnect(self):
        self._replay_before_pause(84, False)

    def _replay_after_applied_pause(
        self, skew: int, requeue: bool, twice: bool, history: str = "group",
        *, pause_delta: int = 1, sample_offset: int = 40, lead: int = 0,
        old_sequences: tuple[int, int] = (2, 3), expired: bool = False,
    ) -> None:
        if history in ("solo", "previous"):
            source, _, controller = self.connect_broadcast_devices()
        else:
            source, _, _, bid = self._start_source_race()
        sample = int(time.time() * 1000)
        context = "context-broadcast-source"

        def report(seq, at, position, state):
            self.update_source_playback(source, seq, at, positionMs=position, state=state)
            return self.get_messages(source)

        earlier_seq, last_seq = old_sequences
        old = [(earlier_seq, sample + lead, 12400, "playing"),
               (last_seq, sample + lead + pause_delta, 7500, "paused")]
        # Exercise the actual pre-upgrade record layout at write time. Do
        # not clear history after the fact or reject the old request early.
        def group_only(previous, broadcast_id, resuming, registered_ms, payload,
                       fingerprint, now_ms, **kwargs):
            if broadcast_id is None:
                return None
            sampled = payload["positionSampledAtServerMs"]
            return {"broadcastId": broadcast_id, "resumed": resuming, "latestMs": sampled,
                    "recent": {fingerprint: sampled}}

        writer = nullcontext()
        if history == "legacy":
            writer = mock.patch.object(emo_store, "_broadcast_source_samples", return_value=None)
        elif history == "previous":
            # The intermediate release recorded only in-group fingerprints.
            writer = mock.patch.object(emo_store, "_broadcast_source_samples", side_effect=group_only)
        with writer, mock.patch.object(emo_ws, "_server_time_ms", return_value=sample) as clock:
            self._push(report(*old[0]), "playback.update")
            self.assertEqual(getDevicePlaybackState(context, "authority-1")["serverUpdatedAtMs"],
                             sample)
            if history in ("solo", "previous"):
                events = self.start_strict_broadcast(controller, participants=["participant-1"])
                bid = self.get_ack(events, "broadcast-start-1")["payload"]["broadcastId"]
                self.get_messages(source)
            if earlier_seq > last_seq:
                # A real source re-registration before upgrade can restart
                # the counter without changing the physical device session.
                clock.return_value = sample + 5
                source.disconnect(namespace="/emo")
                self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                                 "waitingForSource")
                clock.return_value = sample + 10
                source = self._reconnect_broadcast_source()
                lookup = emo_ws.state.get_client_for_sid
                with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
                    **lookup(sid), "connectedAt": (sample + 10) / 1000,
                }):
                    clock.return_value = sample + 12
                    replies = report(*old[1])
                    self._push(replies, "broadcast.resume")
            else:
                clock.return_value = sample + 1
                replies = report(*old[1])
            self._push(replies, "playback.update")
            prior = getDevicePlaybackState(context, "authority-1")
            self.assertEqual((prior["serverUpdatedAtMs"], prior["clientSeq"], prior["positionMs"]),
                             (clock.return_value, last_seq, 7500))
        self._restart_socketio()
        if twice:
            self._restart_socketio()
        source = self._reconnect_broadcast_source()
        member, _ = self._register_restarted_member()
        self.refresh_strict_clock_gate(member, "after-resume")
        self.get_messages(member)
        registered = sample + skew
        lookup = emo_ws.state.get_client_for_sid
        handler = emo_ws._handle_strict_v2_playback_update
        # Keep both old samples inside the general two-second freshness window.
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": registered / 1000,
        }), mock.patch.object(emo_ws, "_handle_strict_v2_playback_update", wraps=handler) as entry, \
                mock.patch.object(emo_ws, "_server_time_ms", return_value=registered + 50) as clock:
            fresh = registered - sample_offset
            if requeue:
                self.sync_source_queue(source, ["source-song-1", "source-song-2"],
                                       current_index=0, position_ms=8050, sampled_at_ms=fresh)
                self.get_ack(self.get_messages(source), "source-queue-sync-1")
                self.assertEqual([m["action"] for m in self._broadcast_events(member)],
                                 ["broadcast.waiting"])
            first = self._fresh_source_report(source, 1, fresh, 8050, "paused", prefix="initial")
            if history in ("legacy", "previous") and not expired:
                # A pause may also be an old forward seek. Never consume a
                # sequence on the new socket until it is attributable.
                rejected = self.get_error(first, "initial-1")["payload"]
                self.assertEqual(rejected["message"],
                                 "Source playback needs a post-registration sample")
                self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                                 "waitingForSource")
                self.assertEqual(getDevicePlaybackState(context, "authority-1"), prior)
                self.assertEqual(self._broadcast_events(member), [])
                clock.return_value += 1125
                fresh = clock.return_value - 90
                first = self._fresh_source_report(source, 1, fresh, 8050, "paused")
            self._push(first, "broadcast.resume")
            self.assertEqual(round(entry.call_args.args[1]["connectedAt"] * 1000), registered)
            resumed = self._push(self.get_messages(member), "broadcast.resume")["payload"]
            self.assertEqual((resumed["state"], resumed["positionMs"]), ("paused", 8050))
            self.send_broadcast_feedback(member, bid, resumed)
            self._push(self.get_messages(member), "broadcast.feedback")
            self.get_messages(source)
            # First arrival on this socket must be after applied. Otherwise
            # request idempotency could mask a missing playback replay check.
            for event in (old[0], old[0], old[1], old[1]):
                self.get_error(report(*event), "source-update-%d" % event[0])
                self.assertEqual(self._broadcast_events(member), [])
                state = emo_ws.getPersistentBroadcastState(bid)
                snap = state["snapshot"]
                self.assertEqual((snap["state"], snap["positionMs"]), ("paused", 8050))
                self.assertEqual(state["broadcastRevision"], resumed["broadcastRevision"])
                self.assertEqual(state["participantStates"][0]["syncStatus"], "applied")
                actual = getDevicePlaybackState(context, "authority-1")
                self.assertNotIn("_broadcastSamples", actual)
                self.assertEqual((actual["state"], actual["positionMs"], actual["clientSeq"]),
                                 ("paused", 8050, 1))
            # Equal timestamps, a small clock correction and a valid local command.
            # Reuse the *numbers* of the two rejected packets with new
            # request IDs and real new observations on this connection.
            for seq, at in ((2, fresh), (3, fresh - 5)):
                self._push(self._fresh_source_report(source, seq, at, 8050 + seq, "paused"),
                           "playback.update")
                self.assertEqual(getDevicePlaybackState(context, "authority-1")["clientSeq"], seq)
                self.assertEqual(self._broadcast_events(member), [])
            self._push(report(4, fresh, 8050, "playing"), "playback.update")
            self._push(self.get_messages(member), "broadcast.play")
            self._push(report(4, fresh, 8050, "playing"), "playback.update")
            self.assertEqual(self._broadcast_events(member), [])
            for seq, at in ((5, fresh - 5), (6, fresh + 10), (7, fresh + 20)):
                self._push(report(seq, at, 8050 + seq, "playing"), "playback.update")
            self.assertEqual(getDevicePlaybackState(context, "authority-1")["clientSeq"], 7)
            self.update_source_playback(
                source, 8, fresh + 20, origin="localUser", executionStatus="committed",
                epoch=1, intentId="pause-again", observedControlVersion=1,
                queueIndex=0, state="paused", positionMs=8200,
            )
            self._push(self.get_messages(source), "playback.update")
            self._push(self.get_messages(member), "broadcast.pause")

    def _fresh_source_report(self, source, seq, at, position, state, *, prefix="fresh"):
        source.emit("message", {
            "type": "event", "action": "playback.update", "requestId": f"{prefix}-{seq}",
            "payload": {
                "playbackContextId": "context-broadcast-source", "deviceSessionId": "device:authority-1",
                "origin": "passive", "appliedControlVersion": 1, "state": state,
                "trackId": "source-song-1", "positionMs": position,
                "positionSampledAtServerMs": at, "playbackRate": 1.0, "clientSeq": seq,
            },
        }, namespace="/emo")
        return self.get_messages(source)

    def test_after_resume_replay_60(self):
        self._replay_after_applied_pause(60, requeue=False, twice=False)

    def test_after_resume_replay_60_queue(self):
        self._replay_after_applied_pause(60, requeue=True, twice=True)

    def test_after_resume_replay_84(self):
        self._replay_after_applied_pause(84, requeue=False, twice=True)

    def test_after_resume_replay_84_queue(self):
        self._replay_after_applied_pause(84, requeue=True, twice=False)

    def test_after_resume_replay_210(self):
        self._replay_after_applied_pause(210, requeue=False, twice=False)

    def test_after_resume_replay_210_queue(self):
        self._replay_after_applied_pause(210, requeue=True, twice=True)

    def test_after_resume_replay_legacy_60(self):
        self._replay_after_applied_pause(60, requeue=False, twice=False, history="legacy")

    def test_after_resume_replay_legacy_84(self):
        self._replay_after_applied_pause(84, requeue=True, twice=True, history="legacy")

    def test_after_resume_replay_legacy_210(self):
        self._replay_after_applied_pause(210, requeue=False, twice=True, history="legacy")

    def test_legacy_play_exactly_at_fresh_pause(self):
        self._replay_after_applied_pause(40, False, False, "legacy", pause_delta=-5)

    def test_legacy_play_one_ms_after_fresh_pause(self):
        self._replay_after_applied_pause(39, True, True, "legacy", pause_delta=-5)

    def test_legacy_play_at_pause_with_sixty_ms_offset(self):
        self._replay_after_applied_pause(60, False, True, "legacy",
                                         pause_delta=-5, sample_offset=60)

    def test_legacy_group_only_history_missing_pre_group_play(self):
        self._replay_after_applied_pause(39, True, True, "previous", pause_delta=-5)

    def test_legacy_positive_clock_lead_after_registration(self):
        self._replay_after_applied_pause(39, False, False, "legacy", lead=40, sample_offset=-10)

    def test_legacy_positive_clock_lead_before_group_then_double_restart(self):
        self._replay_after_applied_pause(39, True, True, "previous", lead=40,
                                         pause_delta=-5, sample_offset=-10)

    def test_known_positive_clock_lead_allows_new_pause_immediately(self):
        self._replay_after_applied_pause(39, True, True, "group", lead=40, sample_offset=-10)

    def test_legacy_rebind_last_one_cannot_vouch_for_prior_two(self):
        self._replay_after_applied_pause(60, False, False, "legacy", old_sequences=(2, 1),
                                         pause_delta=11, sample_offset=-10)

    def test_legacy_rebind_last_two_cannot_vouch_for_prior_high_sequence(self):
        self._replay_after_applied_pause(84, True, True, "legacy", old_sequences=(970, 2),
                                         pause_delta=11, sample_offset=-10)

    def test_legacy_rebind_missing_solo_history_before_group(self):
        self._replay_after_applied_pause(84, True, True, "previous", old_sequences=(2, 1),
                                         pause_delta=11, sample_offset=-10)

    def test_legacy_rebind_expired_history_accepts_live_clock_offset(self):
        self._replay_after_applied_pause(1250, False, False, "legacy", old_sequences=(970, 2),
                                         pause_delta=11, expired=True)

    def test_rebind_complete_history_accepts_new_sequence_immediately(self):
        self._replay_after_applied_pause(60, True, True, "group", old_sequences=(2, 1),
                                         pause_delta=11, sample_offset=-10)

    def _legacy_live_report_during_clock_overlap(self, *, local):
        source, _, _, bid = self._start_source_race()
        context = "context-broadcast-source"
        t = int(time.time() * 1000)
        with mock.patch.object(emo_store, "_broadcast_source_samples", return_value=None), \
                mock.patch.object(emo_ws, "_server_time_ms", return_value=t):
            self.update_source_playback(source, 3, t + 40, positionMs=7500, state="paused")
            self._push(self.get_messages(source), "playback.update")
        self._restart_socketio()
        source = self._reconnect_broadcast_source()
        lookup = emo_ws.state.get_client_for_sid
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": (t + 39) / 1000,
        }), mock.patch.object(emo_ws, "_server_time_ms", return_value=t + 60) as clock:
            # A forged future version must never be enough to bypass the
            # queue ACK. The next real operation is still free to use seq 1.
            self.update_source_playback(source, 2, t + 49, appliedControlVersion=2)
            self.get_error(self.get_messages(source), "source-update-2")
            self.assertEqual(getDevicePlaybackState(context, "authority-1")["clientSeq"], 3)
            self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                             "waitingForSource")
            if local:
                self.update_source_playback(
                    source, 1, t + 49, origin="localUser", executionStatus="committed",
                    epoch=1, queueIndex=0, observedControlVersion=1, intentId="live-seek",
                    state="paused", positionMs=9600,
                )
            else:
                self.update_source_playback(source, 4, t + 49, state="paused", positionMs=9600)
                rejected = self.get_error(self.get_messages(source), "source-update-4")
                self.assertEqual(rejected["payload"]["message"],
                                 "Source playback needs a post-registration sample")
                self.assertEqual(getDevicePlaybackState(context, "authority-1")["clientSeq"], 3)
                clock.return_value += 1125
                self.update_source_playback(source, 5, clock.return_value - 90,
                                            state="paused", positionMs=9600)
            resume = self._push(self.get_messages(source), "broadcast.resume")["payload"]
            self.assertEqual((resume["state"], resume["positionMs"]), ("paused", 9600))
            actual = getDevicePlaybackState(context, "authority-1")
            self.assertEqual(actual["clientSeq"], 1 if local else 5)
            self.assertEqual(actual["appliedControlVersion"], 2 if local else 1)

    def test_legacy_higher_sequence_needs_fresh_sample_during_clock_overlap(self):
        self._legacy_live_report_during_clock_overlap(local=False)

    def test_legacy_allows_explicit_seek_during_clock_overlap(self):
        self._legacy_live_report_during_clock_overlap(local=True)

    def _forward_pause_replay(self, *, waiting, skew, lead=0):
        source, _, _, bid = self._start_source_race()
        context = "context-broadcast-source"
        sample = int(time.time() * 1000)

        def old_pause(seq, at, position):
            self.update_source_playback(source, seq, at, positionMs=position, state="paused")
            return self.get_messages(source)

        with mock.patch.object(emo_store, "_broadcast_source_samples", return_value=None), \
                mock.patch.object(emo_ws, "_server_time_ms", return_value=sample):
            self._push(old_pause(2, sample + lead, 12400), "playback.update")
            self._push(old_pause(3, sample + lead - 5, 7500), "playback.update")
        self._restart_socketio()
        source = self._reconnect_broadcast_source()
        member, _ = self._register_restarted_member()
        self.refresh_strict_clock_gate(member, "forward-pause")
        self.get_messages(member)
        registered = sample + skew
        lookup = emo_ws.state.get_client_for_sid
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": registered / 1000,
        }), mock.patch.object(emo_ws, "_server_time_ms", return_value=registered + 50) as clock:
            if not waiting:
                clock.return_value = sample + 1001
                self._push(self._fresh_source_report(source, 1, clock.return_value, 8050, "paused"),
                           "broadcast.resume")
                resume = self._push(self.get_messages(member), "broadcast.resume")["payload"]
                self.send_broadcast_feedback(member, bid, resume)
                self._push(self.get_messages(member), "broadcast.feedback")
                self.get_messages(source)
            before = getDevicePlaybackState(context, "authority-1")
            self.assertEqual((before["clientSeq"], before["positionMs"]),
                             (3, 7500) if waiting else (1, 8050))
            for _ in range(2):
                error = self.get_error(old_pause(2, sample + lead, 12400), "source-update-2")["payload"]
                self.assertEqual(error["message"], "Source playback needs a post-registration sample")
                self.assertEqual(self._broadcast_events(member), [])
                self.assertEqual(getDevicePlaybackState(context, "authority-1"), before)
                self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                                 "waitingForSource" if waiting else "active")
            seq = 1 if waiting else 2
            clock.return_value = sample + 1030
            replies = self._fresh_source_report(source, seq, clock.return_value, 9600, "playing")
            self._push(replies, "playback.update")
            self._push(self.get_messages(member), "broadcast.resume" if waiting else "broadcast.play")
            actual = getDevicePlaybackState(context, "authority-1")
            self.assertEqual((actual["state"], actual["positionMs"], actual["clientSeq"]),
                             ("playing", 9600, seq))

    def test_legacy_forward_pause_waiting_cannot_consume_sequence(self):
        self._forward_pause_replay(waiting=True, skew=60)

    def test_legacy_forward_pause_after_applied_cannot_consume_sequence(self):
        self._forward_pause_replay(waiting=False, skew=40)

    def test_legacy_forward_pause_positive_clock_lead_waiting(self):
        self._forward_pause_replay(waiting=True, skew=39, lead=40)

    def test_legacy_forward_pause_at_max_clock_lead_after_applied(self):
        self._forward_pause_replay(waiting=False, skew=39, lead=1000)

    def test_legacy_pause_cannot_stop_playback_after_resampling(self):
        source, _, _, bid = self._start_source_race()
        sample = int(time.time() * 1000)

        def report(seq, stamp, position, state):
            self.update_source_playback(source, seq, stamp, positionMs=position, state=state)
            return self.get_messages(source)

        with mock.patch.object(emo_store, "_broadcast_source_samples", return_value=None), \
                mock.patch.object(emo_ws, "_server_time_ms", return_value=sample):
            self._push(report(2, sample, 12400, "paused"), "playback.update")
            self._push(report(3, sample - 5, 7500, "playing"), "playback.update")
        self._restart_socketio()
        source = self._reconnect_broadcast_source()
        member, _ = self._register_restarted_member()
        self.refresh_strict_clock_gate(member, "reverse-replay")
        self.get_messages(member)
        registered = sample + 39
        lookup = emo_ws.state.get_client_for_sid
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": registered / 1000,
        }), mock.patch.object(emo_ws, "_server_time_ms", return_value=sample + 1010):
            # Use a distinct request ID on the new socket. Do not consume
            # sequence 2 or its request ID before the reverse replay.
            self._push(report(1, sample + 1010, 8050, "playing"), "broadcast.resume")
            resumed = self._push(self.get_messages(member), "broadcast.resume")["payload"]
            self.send_broadcast_feedback(member, bid, resumed)
            self._push(self.get_messages(member), "broadcast.feedback")
            self.get_messages(source)
            for _ in range(2):
                rejected = self.get_error(report(2, sample, 12400, "paused"), "source-update-2")
                self.assertEqual(rejected["payload"]["message"],
                                 "Source playback needs a post-registration sample")
                self.assertEqual(self._broadcast_events(member), [])
                state = emo_ws.getPersistentBroadcastState(bid)
                self.assertEqual(state["snapshot"]["state"], "playing")
                self.assertEqual(state["broadcastRevision"], resumed["broadcastRevision"])
                self.assertEqual(state["participantStates"][0]["syncStatus"], "applied")
            self._push(report(3, sample + 1010, 8050, "paused"), "playback.update")
            self._push(self.get_messages(member), "broadcast.pause")

    def test_after_resume_replay_solo_60(self):
        self._replay_after_applied_pause(60, requeue=False, twice=False, history="solo")

    def test_after_resume_replay_solo_84(self):
        self._replay_after_applied_pause(84, requeue=True, twice=True, history="solo")

    def test_after_resume_replay_solo_210(self):
        self._replay_after_applied_pause(210, requeue=True, twice=False, history="solo")

    def _waiting_replay_with_clock_rollback(
        self, history: str, *, seq: int = 2, skew: int = 60, twice: bool = False,
    ) -> None:
        if history == "solo":
            source, _, controller = self.connect_broadcast_devices()
        else:
            source, _, _, bid = self._start_source_race()
        if seq == 1:
            source.disconnect(namespace="/emo")
            source = self._reconnect_broadcast_source()
        sample = int(time.time() * 1000)

        def play():
            self.update_source_playback(source, seq, sample, positionMs=12400, state="playing")
            return self.get_messages(source)

        with (mock.patch.object(emo_store, "_broadcast_source_samples", return_value=None)
              if history == "legacy" else nullcontext()):
            self._push(play(), "playback.update")
            if history == "solo":
                events = self.start_strict_broadcast(controller, participants=["participant-1"])
                bid = self.get_ack(events, "broadcast-start-1")["payload"]["broadcastId"]
                self.get_messages(source)
            self.update_source_playback(source, seq + 1, sample - 5, positionMs=7500, state="paused")
            self._push(self.get_messages(source), "playback.update")
        self._restart_socketio()
        if twice:
            self._restart_socketio()
        source = self._reconnect_broadcast_source()
        registered = sample + skew
        lookup = emo_ws.state.get_client_for_sid
        with mock.patch.object(emo_ws.state, "get_client_for_sid", side_effect=lambda sid: {
            **lookup(sid), "connectedAt": registered / 1000,
        }), mock.patch.object(emo_ws, "_server_time_ms", return_value=registered + 50) as clock:
            error = self.get_error(play(), "source-update-%d" % seq)["payload"]
            self.assertEqual(error["code"], "conflict")
            self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                             "waitingForSource")
            if history == "legacy":
                clock.return_value += 1125
            # Use a new request ID. The rejected request is in the cache.
            self.update_source_playback(source, 2 if seq == 1 else 1, clock.return_value - 90,
                                        positionMs=8050, state="paused")
            resumed = self._push(self.get_messages(source), "broadcast.resume")["payload"]
            self.assertEqual((resumed["state"], resumed["positionMs"]), ("paused", 8050))

    def test_restart_rejects_known_play_when_last_pause_clock_moved_back(self):
        self._waiting_replay_with_clock_rollback("group")

    def test_restart_rejects_legacy_play_when_last_pause_clock_moved_back(self):
        self._waiting_replay_with_clock_rollback("legacy")

    def test_legacy_replayed_first_sequence_does_not_resume(self):
        self._waiting_replay_with_clock_rollback("legacy", seq=1)

    def test_legacy_replayed_first_sequence_after_two_restarts(self):
        self._waiting_replay_with_clock_rollback("legacy", seq=1, skew=84, twice=True)

    def test_restart_rejects_solo_play_when_last_pause_clock_moved_back(self):
        self._waiting_replay_with_clock_rollback("solo")

    def _late_source_pause(self, restart: bool, *, check_guards: bool = False) -> None:
        source, member, _, bid = self._start_source_race()
        if restart:
            self._restart_socketio()
            source = self._reconnect_broadcast_source()
            member, _ = self._register_restarted_member()
            self.refresh_strict_clock_gate(member, "late-pause")
        else:
            source.disconnect(namespace="/emo")
            source = self._reconnect_broadcast_source()
        self.get_messages(member)
        tick = int(time.time() * 1000) + 10
        seq = 0

        def send(state, sampled, lag, **extra):
            nonlocal seq
            seq += 1
            with mock.patch.object(emo_ws, "_server_time_ms", return_value=sampled + lag):
                self.update_source_playback(source, seq, sampled, state=state,
                                            positionMs=5000 + seq, **extra)
            return self.get_messages(source)

        self._push(send("playing", tick, 0), "broadcast.resume")
        self.get_messages(member)
        # Use a separate real connection for the negative matrix so that
        # the transport's burst limit cannot mask the validation result.
        delays = () if check_guards else (1999, 2000, 2001, 2180)
        for lag in delays:
            tick += 100
            with self.subTest(lag=lag):
                self._push(send("paused", tick, lag), "playback.update")
                paused = self._push(self.get_messages(member), "broadcast.pause")["payload"]
                self.assertEqual((paused["state"], paused["positionMs"]), ("paused", 5000 + seq))
                self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["snapshot"]["state"],
                                 "paused")
                tick += lag + 10
                self._push(send("playing", tick, 0), "playback.update")
                self._push(self.get_messages(member), "broadcast.play")
        if not check_guards:
            return
        # Age alone is never sufficient to prove a stationary fact. Old
        # observations, mismatched targets and stale progress must all fail.
        for state, at, extra in (
            ("paused", tick - 1, {}), ("stopped", tick - 101, {}),
            ("paused", tick + 1, {"trackId": "source-song-2"}),
            ("paused", tick + 1, {"appliedControlVersion": 2}),
            ("playing", tick + 1, {}),
        ):
            result = send(state, at, 2180, **extra)
            error = self.get_error(result, "source-update-%d" % seq)["payload"]
            self.assertEqual(error["code"], "conflict", error)
            self.assertEqual(error["message"], "Source playback position sample is not fresh")
            self.assertEqual(self._broadcast_events(member), [])
            self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["snapshot"]["state"],
                             "playing")
        # A later observation overtakes the held terminal on the wire.
        held = seq + 1
        seq = held
        self._push(send("playing", tick + 2400, 0), "playback.update")
        self.get_messages(member)
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=tick + 2500):
            self.update_source_playback(source, held, tick + 100, state="paused")
        error = self.get_error(self.get_messages(source), "source-update-%d" % held)["payload"]
        self.assertEqual(error["code"], "client_sequence_conflict", error)
        self.assertEqual(error["currentClientSeq"], seq)
        self.assertEqual(self._broadcast_events(member), [])
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["snapshot"]["state"],
                         "playing")

    def test_late_pause_after_server_restart(self):
        self._late_source_pause(True)

    def test_late_pause_after_source_reconnect(self):
        self._late_source_pause(False)

    def test_late_pause_guards_after_server_restart(self):
        self._late_source_pause(True, check_guards=True)

    def test_late_pause_guards_after_source_reconnect(self):
        self._late_source_pause(False, check_guards=True)

    def _reject_stale_solo_sample(self, accepted, requeue):
        source, _, _, bid = self._start_source_race()
        sample = int(time.time() * 1000)
        queue = ["source-song-1", "source-song-2"]

        def send_old():
            self.update_source_playback(source, 2, sample, trackId=queue[1],
                                        positionMs=12400, appliedControlVersion=1)
            return self.get_messages(source)

        if accepted:
            self._push(send_old(), "playback.update")
        self._restart_socketio()
        source = self._reconnect_broadcast_source()
        self.sync_source_queue(source, queue, current_index=1, position_ms=700)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self._broadcast_command(source, bid, "broadcast.stop")
        source.disconnect(namespace="/emo")
        source = self._reconnect_broadcast_source()

        def confirm():
            self.sync_source_queue(source, queue, current_index=1, position_ms=850)
            self.get_ack(self.get_messages(source), "source-queue-sync-1")

        if requeue:
            confirm()
        self.get_error(send_old(), "source-update-2")
        context = "context-broadcast-source"
        self.assertEqual(getDevicePlaybackState(context, "authority-1")["appliedControlVersion"], 1)
        if not requeue:
            confirm()
        self.update_source_playback(source, 3, int(time.time() * 1000),
                                    trackId=queue[1], positionMs=950, appliedControlVersion=1)
        self._push(self.get_messages(source), "playback.update")
        actual = getDevicePlaybackState(context, "authority-1")
        self.assertEqual((actual["appliedControlVersion"], actual["positionMs"]), (2, 950))
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"], "stopped")

    def test_solo_staged_rejects_replay_without_queue(self):
        self._reject_stale_solo_sample(True, False)

    def test_solo_staged_rejects_replay_after_queue(self):
        self._reject_stale_solo_sample(True, True)

    def test_solo_staged_rejects_delayed_without_queue(self):
        self._reject_stale_solo_sample(False, False)

    def test_solo_staged_rejects_delayed_after_queue(self):
        self._reject_stale_solo_sample(False, True)

    def _restart_after_gap_queue(self, index, state):
        source, _, controller, bid = self._start_source_race()
        self._broadcast_command(controller, bid, "broadcast.pause", baseControlVersion=1)
        self._push(self.get_messages(source), "player.pause")
        self._restart_socketio()
        source = self._reconnect_broadcast_source()
        context = "context-broadcast-source"
        queue = getPlaybackContextState(context)["queueSongIds"]
        self.sync_source_queue(source, queue, current_index=index, position_ms=4817)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self.assertEqual(getDevicePlaybackState(context, "authority-1")["appliedControlVersion"], 1)
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"], "waitingForSource")
        self.update_source_playback(source, 1, int(time.time() * 1000),
                                    appliedControlVersion=2, trackId=queue[index])
        self.get_error(self.get_messages(source), "source-update-1")
        self.update_source_playback(source, 2, int(time.time() * 1000),
                                    appliedControlVersion=1, trackId=queue[index],
                                    positionMs=5200, state=state)
        messages = self.get_messages(source)
        resumed = self._push(messages, "broadcast.resume")["payload"]
        self.assertFalse(any(m["action"].startswith("player.") for m in messages))
        self.assertEqual((resumed["state"], resumed["currentIndex"]), (state, index))
        self.assertEqual(getDevicePlaybackState(context, "authority-1")["appliedControlVersion"],
                         resumed["sourceControlVersion"])
        audit = db.EmoPlaybackControlReconciliation.get(
            db.EmoPlaybackControlReconciliation.playback_context_id == context
        )
        self.assertEqual(audit.from_applied_control_version, 1)

    def test_restart_gap_queue_first_same_track(self):
        self._restart_after_gap_queue(0, "playing")

    def test_restart_gap_queue_first_next_track_paused(self):
        self._restart_after_gap_queue(1, "paused")

    def test_restart_local_intent_between_queue_and_feedback(self):
        original, _ = self._restart_active_broadcast()
        source = self._reconnect_broadcast_source()
        self.sync_source_queue(source, original["queueSongIds"], current_index=0, position_ms=4817)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        params = dict(origin="localUser", executionStatus="committed", epoch=1, queueIndex=0,
                      state="paused", positionMs=8050)
        self.update_source_playback(source, 1, int(time.time() * 1000), intentId="wrong-item",
                                    observedControlVersion=1, **dict(params, queueIndex=1))
        self.get_error(self.get_messages(source), "source-update-1")
        sample = int(time.time() * 1000)
        for seq in (2, 3):
            self.update_source_playback(source, seq, sample, intentId="user-pause",
                                        observedControlVersion=1, **params)
            events = self.get_messages(source)
            resumes = [m["payload"] for m in events if m["action"] == "broadcast.resume"]
            self.assertEqual(len(resumes), int(seq == 2))
            if resumes:
                self.assertEqual((resumes[0]["state"], resumes[0]["positionMs"]), ("paused", 8050))
                self.assertEqual(resumes[0]["sourceControlVersion"], 2)

    def test_reconnect_local_intent_cannot_forge_an_earlier_control_version(self):
        source, _, bid, staged, _ = self._stage_source_reconnect()
        version = staged["sourceControlVersion"]
        self.assertEqual(version, 2)
        for seq, observed in ((1, version - 1), (2, version)):
            self.update_source_playback(
                source, seq, int(time.time() * 1000), origin="localUser",
                intentId="local-seek-%d" % seq, executionStatus="committed",
                epoch=1, queueIndex=1, trackId=staged["trackId"],
                observedControlVersion=observed, positionMs=8050,
            )
            events = self.get_messages(source)
            if seq == 1:
                self.get_error(events, "source-update-1")
                self.assertFalse(any(m["action"] == "broadcast.resume" for m in events))
                self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"],
                                 "waitingForSource")
                self.assertEqual(getPlaybackContextState("context-broadcast-source")[
                    "controlVersion"], version)
            else:
                result = self._push(events, "broadcast.resume")["payload"]
                actual = getDevicePlaybackState("context-broadcast-source", "authority-1")
                self.assertEqual((actual["state"], actual["positionMs"]), ("playing", 8050))
                self.assertEqual(result["state"], "playing")
                self.assertGreaterEqual(result["positionMs"], actual["positionMs"])

    def test_buffered_intent_must_match_connection_epoch_version_and_occurrence(self):
        source, member, bid, staged, _ = self._stage_source_reconnect()
        source.disconnect(namespace="/emo")
        source = self._reconnect_broadcast_source()
        params = dict(origin="localUser", executionStatus="committed", epoch=1,
                      queueIndex=1, trackId=staged["trackId"], state="paused",
                      positionMs=4800, observedControlVersion=2)

        def send(seq, **changes):
            self.update_source_playback(
                source, seq, int(time.time() * 1000), intentId="pause-%d" % seq,
                **dict(params, **changes),
            )
            return self.get_messages(source)

        error = self.get_error(send(1), "source-update-1")
        self.assertIn("confirmed on this connection", error["payload"]["message"])
        self.sync_source_queue(source, staged["queueSongIds"], current_index=1, position_ms=4800)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self.get_messages(member)
        for seq, mismatch in enumerate((
            {"epoch": 2}, {"observedControlVersion": 1}, {"queueIndex": 0},
            {"trackId": "source-song-1"}, {"deviceSessionId": "device:other"},
        ), start=2):
            self.get_error(send(seq, **mismatch), "source-update-%d" % seq)
            self.assertEqual(self._broadcast_events(member), [])
            current = emo_ws.getPersistentBroadcastState(bid)
            self.assertEqual(current["lifecycleState"], "waitingForSource")
            self.assertEqual(current["snapshot"]["sourceControlVersion"], 2)
        resumed = self._push(send(7), "broadcast.resume")["payload"]
        self.assertEqual((resumed["trackId"], resumed["state"], resumed["positionMs"]),
                         (staged["trackId"], "paused", 4800))

    def _finish_staged_queue_after_terminal(self, timeout):
        source, member, bid, staged, deadline = self._stage_source_reconnect()
        if timeout:
            for mutation in emo_ws.sweepBroadcastAuthorityDisconnectDeadlines(deadline):
                emo_ws._emit_r18_broadcast_projection(mutation)
        else:
            self._broadcast_command(source, bid, "broadcast.stop")
        stop = self._push(self.get_messages(member), "broadcast.stop")["payload"]
        self.send_broadcast_feedback(member, bid, stop, restoreCompleted=True, state="stopped")
        self._push(self.get_messages(member), "broadcast.feedback")
        source.disconnect(namespace="/emo")
        source = self._reconnect_broadcast_source()
        self.sync_source_queue(source, staged["queueSongIds"], current_index=1, position_ms=4800)
        self.get_ack(self.get_messages(source), "source-queue-sync-1")
        self.update_source_playback(source, 1, int(time.time() * 1000),
                                    trackId=staged["trackId"], appliedControlVersion=1,
                                    positionMs=5090)
        messages = self.get_messages(source)
        self._push(messages, "playback.update")
        self.assertFalse(any(m["action"] == "broadcast.resume" for m in messages))
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["lifecycleState"], "stopped")
        self.assertEqual(getDevicePlaybackState("context-broadcast-source", "authority-1")[
            "appliedControlVersion"], staged["sourceControlVersion"])
        controller = self.connect_device(
            "alice", "Alic3", "controller-new", "device:controller-new", ["controller"],
            capabilities={**STRICT_V2_CAPABILITIES, "supportsBroadcast": True},
        )
        self.refresh_strict_clock_gate(member, "member-after-stop")
        ack = self.get_ack(self.start_strict_broadcast(
            controller, request_id="new-start", intent_id="new-intent",
            participants=["participant-1"]), "new-start")
        self.assertNotEqual(ack["payload"]["broadcastId"], bid)

    def test_reconnect_stop_after_queue_before_first_fact(self):
        self._finish_staged_queue_after_terminal(False)

    def test_reconnect_expiry_after_queue_before_first_fact(self):
        self._finish_staged_queue_after_terminal(True)

    def _clock_crosses_resume_commit(self, playback_state):
        original, _ = self._restart_active_broadcast()
        member, _ = self._register_restarted_member()
        self._ping_member(member, 1)
        self._ping_member(member, 2)
        source = self._reconnect_broadcast_source()
        built = threading.Event()
        ping_ready = threading.Event()
        release = threading.Event()
        build = emo_ws._build_r18_broadcast_deliveries
        lock = emo_ws.broadcastMutationLock

        def hold(*args, **kwargs):
            rows = build(*args, **kwargs)
            if args[2] == "broadcast.resume":
                self.assertIsNone(rows[0]["connectionNonce"])
                built.set()
                self.assertTrue(release.wait(10))
            return rows

        def third_ping():
            try:
                return self._ping_member(member, 3)
            finally:
                ping_ready.set()

        def observe_lock(bid):
            if built.is_set():
                ping_ready.set()
            return lock(bid)

        with mock.patch.object(emo_ws, "_build_r18_broadcast_deliveries", hold), \
                mock.patch.object(emo_ws, "broadcastMutationLock", observe_lock), \
                ThreadPoolExecutor(2) as pool:
            updating = pool.submit(self.update_source_playback, source, 1,
                                   int(time.time() * 1000), state=playback_state, positionMs=47800)
            try:
                self.assertTrue(built.wait(5))
                third = pool.submit(third_ping)
                self.assertTrue(ping_ready.wait(5))
            finally:
                release.set()
            updating.result(timeout=5)
            messages = third.result(timeout=5) + self.get_messages(member)
        messages.extend(self._ping_member(member, 4))
        deliveries = [m["payload"] for m in messages
                      if m["action"] in ("broadcast.resume", "broadcast.resync")]
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["state"], playback_state)
        self.send_broadcast_feedback(member, original["broadcastId"], deliveries[0])
        self._push(self.get_messages(member), "broadcast.feedback")

    def test_restart_third_ping_during_resume_commit_paused(self):
        self._clock_crosses_resume_commit("paused")

    def test_restart_third_ping_during_resume_commit_playing(self):
        self._clock_crosses_resume_commit("playing")

    def test_missed_same_revision_only_retries_current_unapplied_delivery(self):
        original, _ = self._restart_active_broadcast()
        bid = original["broadcastId"]
        member, _ = self._register_restarted_member()
        self.refresh_strict_clock_gate(member, "original")
        source = self._reconnect_broadcast_source()
        self.update_source_playback(source, 1, int(time.time() * 1000), state="paused",
                                    positionMs=8200)
        first = self._push(self.get_messages(member), "broadcast.resume")["payload"]
        rev = first["broadcastRevision"]
        self.send_broadcast_feedback(member, bid, first)
        self._push(self.get_messages(member), "broadcast.feedback")

        def miss(target, seq):
            self.send_broadcast_feedback(
                member, bid, target, request_id="timeout-%d" % seq, client_seq=seq,
                execution_status="failed", errorCode="effective_at_missed",
                lastAppliedBroadcastRevision=rev,
            )
            return self.get_messages(member)

        # An already settled delivery cannot be made pending again.
        self.get_error(miss(first, 2), "timeout-2")
        member.disconnect(namespace="/emo")
        member, events = self._register_restarted_member()
        for ping in (1, 2, 3):
            events.extend(self._ping_member(member, ping))
        current = self._push(events, "broadcast.resync")["payload"]
        self.assertNotEqual(first["deliveryId"], current["deliveryId"])
        self.assertEqual(rev, current["broadcastRevision"])
        self.assertFalse(any(m["action"] == "broadcast.resync" for m in miss(first, 1)))
        replies = miss(current, 2)
        self._push(replies, "broadcast.feedback")
        retry = self._push(replies, "broadcast.resync")["payload"]
        self.assertNotEqual(retry["deliveryId"], current["deliveryId"])
        for target, seq in ((current, 2), (current, 3), (retry, 4), (retry, 4)):
            replies = miss(target, seq)
            self.assertFalse(any(m["action"] == "broadcast.resync" for m in replies))
            if target is retry:
                self._push(replies, "broadcast.feedback")
        emo_ws.sweepBroadcastFeedbackDeadlines(int(time.time() * 1000) + 10000)
        participant = emo_ws.getPersistentBroadcastState(bid)["participantStates"][0]
        self.assertEqual(participant["syncStatus"], "failed")
        self.assertEqual(participant["appliedBroadcastRevision"], rev)

    def test_restart_missed_resume_gets_one_fresh_private_resync(self):
        original, _ = self._restart_active_broadcast()
        bid = original["broadcastId"]
        member, _ = self._register_restarted_member()
        self.refresh_strict_clock_gate(member, "ready")
        source = self._reconnect_broadcast_source()
        self.update_source_playback(source, 1, int(time.time() * 1000), state="paused",
                                    positionMs=73000)
        delivery = self._push(self.get_messages(member), "broadcast.resume")["payload"]
        with mock.patch.object(emo_ws, "_server_time_ms",
                               return_value=delivery["effectiveAtServerMs"] + 1001):
            retry = None
            for seq, request in ((1, "miss"), (1, "miss"), (2, "stale")):
                self.send_broadcast_feedback(member, bid, delivery, request_id=request,
                                             client_seq=seq, execution_status="failed",
                                             errorCode="effective_at_missed")
                messages = self.get_messages(member)
                if retry is None:
                    retry = self._push(messages, "broadcast.resync")["payload"]
                    self.assertNotEqual(delivery["deliveryId"], retry["deliveryId"])
                    self.assertEqual(retry["broadcastRevision"], delivery["broadcastRevision"])
                    self.assertGreater(retry["effectiveAtServerMs"], delivery["effectiveAtServerMs"])
                    self.assertEqual((retry["state"], retry["positionMs"]), ("paused", 73000))
                else:
                    self.assertFalse(any(m["action"] == "broadcast.resync" for m in messages))
        self.send_broadcast_feedback(member, bid, retry, request_id="miss-again", client_seq=3,
                                     execution_status="failed", errorCode="effective_at_missed")
        events = self.get_messages(member)
        self._push(events, "broadcast.feedback")
        self.assertFalse(any(m["action"] == "broadcast.resync" for m in events))
        self.assertEqual(emo_ws.getPersistentBroadcastState(bid)["participantStates"][0][
            "syncStatus"], "failed")

    def test_terminal_emit_failures_replay_to_source_and_ordinary_on_reconnect(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        failed_sids = {
            get_state().get_sid_for_client("authority-1", user_name="alice"),
            get_state().get_sid_for_client("participant-1", user_name="alice"),
        }
        real_emit = emo_ws.socketio.emit

        def fail_initial_terminal(event, message, *args, **kwargs):
            if (
                kwargs.get("to") in failed_sids
                and message.get("action") == "broadcast.stop"
            ):
                raise RuntimeError("injected terminal projection failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_initial_terminal,
        ):
            controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.stop",
                    "requestId": "broadcast-stop-emit-failure-1",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": start_ack["broadcastId"],
                    },
                },
                namespace="/emo",
            )

        self.get_ack(
            self.get_messages(controller),
            "broadcast-stop-emit-failure-1",
        )
        self.assertTrue(authority.is_connected(namespace="/emo"))
        self.assertTrue(controller.is_connected(namespace="/emo"))
        self.assertEqual(self.get_messages(authority), [])
        self.assertFalse(participant.is_connected(namespace="/emo"))
        self.assertIsNone(
            get_state().get_sid_for_client(
                "participant-1",
                user_name="alice",
            )
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertTrue(persisted["participantStates"][0]["restorePending"])

        authority.disconnect(namespace="/emo")
        reconnected_authority = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-source-terminal-after-failure-1",
        )
        source_messages = self.register_device(
            reconnected_authority,
            "register-source-terminal-after-failure-1",
            {
                "clientId": "authority-1",
                "deviceSessionId": "device:authority-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )
        source_stop = self._push(source_messages, "broadcast.stop")
        self.assertNotIn("deliveryId", source_stop["payload"])

        reconnected_participant = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-ordinary-terminal-after-failure-1",
        )
        ordinary_messages = self.register_device(
            reconnected_participant,
            "register-ordinary-terminal-after-failure-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )
        ordinary_stop = self._push(ordinary_messages, "broadcast.stop")
        self.assertNotEqual(
            ordinary_stop["payload"]["deliveryId"],
            persisted["participantStates"][0]["targetDeliveryId"],
        )

    def test_full_terminal_registration_enqueue_failure_disconnects_before_mapping(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        participant.disconnect(namespace="/emo")
        failed_client = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-full-terminal-enqueue-failure-1",
        )
        emitted = []
        real_emit = emo_ws.socketio.emit

        def fail_terminal_replay(event, message, *args, **kwargs):
            emitted.append(message)
            if message.get("action") == "broadcast.stop":
                self.assertIsNone(
                    get_state().get_sid_for_client(
                        "participant-1",
                        user_name="alice",
                    )
                )
                self.assertIsNone(
                    get_state().get_client(
                        "participant-1",
                        user_name="alice",
                    )
                )
                raise RuntimeError("injected full terminal replay failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_terminal_replay,
        ):
            self.emit_participant_registration(
                failed_client,
                "register-full-terminal-enqueue-failure-1",
            )

        self.assertFalse(failed_client.is_connected(namespace="/emo"))
        self.assertEqual(
            [message["action"] for message in emitted],
            ["system.ack", "broadcast.stop"],
        )
        failed_stop = emitted[-1]
        self.assertIsInstance(failed_stop.get("connectionNonce"), str)
        self.assertTrue(failed_stop["connectionNonce"])
        self.assertEqual(failed_stop["connectionEpoch"], 1)
        self.assertIsNone(
            get_state().get_sid_for_client(
                "participant-1",
                user_name="alice",
            )
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertTrue(persisted["participantStates"][0]["restorePending"])
        self.assertEqual(
            persisted["participantStates"][0]["targetDeliveryId"],
            failed_stop["payload"]["deliveryId"],
        )

        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-full-terminal-retry-1",
        )
        messages = self.register_device(
            reconnected,
            "register-full-terminal-retry-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )
        register_ack = self.get_ack(
            messages,
            "register-full-terminal-retry-1",
        )
        replay = self._push(messages, "broadcast.stop")
        self.assertLess(messages.index(register_ack), messages.index(replay))
        self.assertNotEqual(
            replay["payload"]["deliveryId"],
            failed_stop["payload"]["deliveryId"],
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertTrue(persisted["participantStates"][0]["restorePending"])
        self.assertEqual(
            persisted["participantStates"][0]["targetDeliveryId"],
            replay["payload"]["deliveryId"],
        )

        self.send_broadcast_feedback(
            reconnected,
            start_ack["broadcastId"],
            replay["payload"],
            request_id="feedback-full-terminal-retry-1",
            state="stopped",
            restoreCompleted=True,
        )
        self._push(
            self.get_messages(reconnected),
            "broadcast.feedback",
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertFalse(persisted["participantStates"][0]["restorePending"])

    def test_terminal_replacement_enqueue_failure_preserves_old_mapping(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        old_sid = get_state().get_sid_for_client(
            "participant-1",
            user_name="alice",
        )
        replacement = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-terminal-replacement-failure-1",
        )
        attempted = []
        real_emit = emo_ws.socketio.emit

        def fail_replacement_terminal(event, message, *args, **kwargs):
            if message.get("action") == "broadcast.stop":
                attempted.append(message)
                self.assertEqual(
                    get_state().get_sid_for_client(
                        "participant-1",
                        user_name="alice",
                    ),
                    old_sid,
                )
                raise RuntimeError("injected replacement terminal failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_replacement_terminal,
        ):
            self.emit_participant_registration(
                replacement,
                "register-terminal-replacement-failure-1",
            )

        self.assertEqual(len(attempted), 1)
        self.assertFalse(replacement.is_connected(namespace="/emo"))
        self.assertTrue(participant.is_connected(namespace="/emo"))
        self.assertEqual(
            get_state().get_sid_for_client(
                "participant-1",
                user_name="alice",
            ),
            old_sid,
        )
        current_client = get_state().get_client(
            "participant-1",
            user_name="alice",
        )
        self.assertEqual(
            current_client["deviceSessionId"],
            "device:participant-1",
        )

    def test_compact_terminal_registration_enqueue_failure_disconnects_before_mapping(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        participant.disconnect(namespace="/emo")
        emo_ws.compactExpiredBroadcastStates(now_ms=9999999999999)
        self.assertIsNone(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        )
        failed_client = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-compact-terminal-enqueue-failure-1",
        )
        emitted = []
        real_emit = emo_ws.socketio.emit

        def fail_terminal_restore(event, message, *args, **kwargs):
            emitted.append(message)
            if message.get("action") == "broadcast.restore":
                self.assertIsNone(
                    get_state().get_sid_for_client(
                        "participant-1",
                        user_name="alice",
                    )
                )
                raise RuntimeError("injected compact terminal replay failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_terminal_restore,
        ):
            self.emit_participant_registration(
                failed_client,
                "register-compact-terminal-enqueue-failure-1",
            )

        self.assertFalse(failed_client.is_connected(namespace="/emo"))
        self.assertEqual(
            [message["action"] for message in emitted],
            ["system.ack", "broadcast.restore"],
        )
        failed_restore = emitted[-1]
        recovery = emo_ws.listTerminalRecoveries(
            "alice",
            "participant-1",
            "device:participant-1",
        )[0]
        self.assertEqual(
            recovery["currentDeliveryId"],
            failed_restore["payload"]["deliveryId"],
        )
        self.assertIsNone(
            get_state().get_sid_for_client(
                "participant-1",
                user_name="alice",
            )
        )

        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-compact-terminal-retry-1",
        )
        messages = self.register_device(
            reconnected,
            "register-compact-terminal-retry-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )
        replay = self._push(messages, "broadcast.restore")
        self.assertNotEqual(
            replay["payload"]["deliveryId"],
            failed_restore["payload"]["deliveryId"],
        )
        recovery = emo_ws.listTerminalRecoveries(
            "alice",
            "participant-1",
            "device:participant-1",
        )[0]
        self.assertEqual(
            recovery["currentDeliveryId"],
            replay["payload"]["deliveryId"],
        )

    def test_failed_full_terminal_delivery_compacts_to_restore_replay(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        participant.disconnect(namespace="/emo")
        failed_client = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-full-before-compaction-failure-1",
        )
        failed_delivery_ids = []
        real_emit = emo_ws.socketio.emit

        def fail_full_terminal(event, message, *args, **kwargs):
            if message.get("action") == "broadcast.stop":
                failed_delivery_ids.append(message["payload"]["deliveryId"])
                raise RuntimeError("injected full replay before compaction")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_full_terminal,
        ):
            self.emit_participant_registration(
                failed_client,
                "register-full-before-compaction-failure-1",
            )

        self.assertFalse(failed_client.is_connected(namespace="/emo"))
        self.assertEqual(len(failed_delivery_ids), 1)
        emo_ws.compactExpiredBroadcastStates(now_ms=9999999999999)
        self.assertIsNone(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        )

        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-restore-after-full-failure-1",
        )
        messages = self.register_device(
            reconnected,
            "register-restore-after-full-failure-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )
        restore = self._push(messages, "broadcast.restore")
        self.assertNotEqual(
            restore["payload"]["deliveryId"],
            failed_delivery_ids[0],
        )
        self.assertEqual(
            emo_ws.listTerminalRecoveries(
                "alice",
                "participant-1",
                "device:participant-1",
            )[0]["currentDeliveryId"],
            restore["payload"]["deliveryId"],
        )

    def test_manual_stop_is_persistent_atomic_and_idempotent(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        context_before = getPlaybackContextState("context-broadcast-source")
        stop_message = {
            "type": "command",
            "action": "broadcast.stop",
            "requestId": "broadcast-stop-manual-1",
            "payload": {
                "playbackContextId": "context-broadcast-source",
                "broadcastId": start_ack["broadcastId"],
            },
        }

        controller.emit("message", stop_message, namespace="/emo")

        self.get_ack(
            self.get_messages(controller),
            "broadcast-stop-manual-1",
        )
        self._push(self.get_messages(authority), "broadcast.stop")
        self._push(self.get_messages(participant), "broadcast.stop")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["lifecycleState"], "stopped")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            context_before,
        )

        replay_message = dict(stop_message, requestId="broadcast-stop-manual-2")
        controller.emit("message", replay_message, namespace="/emo")
        replay_messages = self.get_messages(controller)
        self.get_ack(replay_messages, "broadcast-stop-manual-2")
        self.assertFalse(
            any(
                message["action"] == "broadcast.stop"
                for message in replay_messages
            )
        )
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(participant), [])
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])[
                "snapshot"
            ]["broadcastRevision"],
            2,
        )

    def test_compact_repeated_stop_replays_ack_only_to_owner_or_source_pair(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        stop_payload = {
            "playbackContextId": "context-broadcast-source",
            "broadcastId": start_ack["broadcastId"],
        }
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.stop",
                "requestId": "broadcast-stop-before-compact-1",
                "payload": stop_payload,
            },
            namespace="/emo",
        )
        self.get_ack(
            self.get_messages(controller),
            "broadcast-stop-before-compact-1",
        )
        self._push(self.get_messages(authority), "broadcast.stop")
        self._push(self.get_messages(participant), "broadcast.stop")
        emo_ws.compactExpiredBroadcastStates(now_ms=9999999999999)
        self.assertIsNone(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        )

        for client, request_id in (
            (controller, "broadcast-stop-compact-owner-1"),
            (authority, "broadcast-stop-compact-source-1"),
        ):
            client.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.stop",
                    "requestId": request_id,
                    "payload": stop_payload,
                },
                namespace="/emo",
            )
            ack = self.get_ack(self.get_messages(client), request_id)
            self.assertEqual(ack["payload"], {"action": "broadcast.stop"})

        participant.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.stop",
                "requestId": "broadcast-stop-compact-ordinary-1",
                "payload": stop_payload,
            },
            namespace="/emo",
        )
        self.assertEqual(
            self.get_error(
                self.get_messages(participant),
                "broadcast-stop-compact-ordinary-1",
            )["payload"]["code"],
            "forbidden",
        )
        self.assertEqual(self.get_messages(participant), [])

        different_source_pair = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-replacement",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.get_messages(different_source_pair)
        different_source_pair.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.stop",
                "requestId": "broadcast-stop-compact-wrong-source-pair-1",
                "payload": stop_payload,
            },
            namespace="/emo",
        )
        self.assertEqual(
            self.get_error(
                self.get_messages(different_source_pair),
                "broadcast-stop-compact-wrong-source-pair-1",
            )["payload"]["code"],
            "forbidden",
        )
        outcome = emo_ws.getBroadcastIntentOutcome(
            "alice",
            "context-broadcast-source",
            "controller-1",
            "intent-1",
        )
        self.assertEqual(outcome["terminalBroadcastRevision"], 2)
        self.assertEqual(outcome["authorityClientId"], "authority-1")
        self.assertEqual(
            outcome["authorityDeviceSessionId"],
            "device:authority-1",
        )
        self.assertIsNone(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        )

    def test_full_terminal_replays_stop_before_ordinary_mutation(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        self.sync_source_queue(
            authority,
            [],
            position_ms=0,
            request_id="source-clear-before-full-replay-1",
        )
        self.get_messages(authority)
        first_stop = self._push(
            self.get_messages(participant),
            "broadcast.stop",
        )
        self.get_messages(controller)
        participant.disconnect(namespace="/emo")
        reconnected = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-full-terminal-replay-1",
        )
        messages = self.register_device(
            reconnected,
            "register-full-terminal-replay-1",
            {
                "clientId": "participant-1",
                "deviceSessionId": "device:participant-1",
                "roles": ["player"],
                "capabilities": {
                    CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                    "supportsBroadcast": False,
                },
            },
        )

        register_ack = self.get_ack(
            messages,
            "register-full-terminal-replay-1",
        )
        replay = self._push(messages, "broadcast.stop")
        self.assertLess(messages.index(register_ack), messages.index(replay))
        self.assertNotEqual(
            replay["payload"]["deliveryId"],
            first_stop["payload"]["deliveryId"],
        )
        reconnected.emit(
            "message",
            {
                "type": "command",
                "action": "playback.context.ensure",
                "requestId": "ordinary-ensure-before-full-restore-1",
                "payload": {
                    "deviceSessionId": "device:participant-1",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "state": "paused",
                },
            },
            namespace="/emo",
        )
        blocked = self.get_error(
            self.get_messages(reconnected),
            "ordinary-ensure-before-full-restore-1",
        )
        self.assertEqual(blocked["payload"]["code"], "restore_in_progress")

    def test_old_start_snapshot_fields_are_rejected(self):
        authority, _participant, _controller = self.connect_broadcast_devices()
        messages = self.start_strict_broadcast(
            authority,
            queueSongIds=["old-song"],
            currentIndex=0,
            positionMs=0,
            autoPlay=True,
        )
        error = self.get_error(messages, "broadcast-start-1")
        self.assertEqual(error["payload"]["code"], "bad_request")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)

    def test_source_must_have_fresh_playing_settled_device_state(self):
        authority, _participant, _controller = self.connect_broadcast_devices()
        db.EmoDevicePlaybackState.delete().execute()
        messages = self.start_strict_broadcast(authority)
        error = self.get_error(messages, "broadcast-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)

    def test_no_eligible_ordinary_rejects_without_creating_broadcast(self):
        authority, participant, controller = self.connect_broadcast_devices()
        state = get_state()
        sid = state.get_sid_for_client("participant-1", user_name="alice")
        with state._lock:
            state._sessions[sid]["clockPingCount"] = 2
        messages = self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        error = self.get_error(messages, "broadcast-start-1")
        self.assertEqual(error["payload"]["code"], "bad_request")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertEqual(db.EmoBroadcastParticipant.select().count(), 0)
        participant_messages = self.get_messages(participant)
        authority_messages = self.get_messages(authority)
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in participant_messages
            )
        )
        self.assertFalse(
            any(message["action"] == "broadcast.start"
                for message in authority_messages)
        )

    def test_recovery_slot_exhaustion_returns_rate_limited_without_rows(self):
        authority, participant, controller = self.connect_broadcast_devices()
        for index in range(256):
            db.EmoBroadcastFence.create(
                resource_key="occupied-slot:%d" % index,
                broadcast_id="old-broadcast:%d" % index,
                user_name="alice",
                role="ordinary",
                phase="restorePending",
                recovery_slot_reserved=1,
            )
        self.refresh_strict_clock_gate(authority, "recovery-authority-clock")
        self.refresh_strict_clock_gate(participant, "recovery-participant-clock")
        self.report_source_state(authority, client_seq=2)
        messages = self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        error = self.get_error(messages, "broadcast-start-1")
        self.assertEqual(
            error["payload"]["code"],
            "rate_limited",
            error,
        )
        self.assertGreater(error["payload"]["retryAfterMs"], 0)
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertEqual(db.EmoBroadcastParticipant.select().count(), 0)

    def test_same_intent_replays_ack_across_controller_reconnect_without_push(self):
        authority, participant, controller = self.connect_broadcast_devices()
        first = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]
        self.get_messages(authority)
        self.get_messages(participant)
        controller.disconnect(namespace="/emo")
        replacement = self.connect_device(
            "alice",
            "Alic3",
            "controller-1",
            "device:controller-1",
            ["controller"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "canPlay": False,
                "canPause": False,
                "canSeek": False,
            },
        )
        replay = self.get_ack(
            self.start_strict_broadcast(
                replacement,
                request_id="broadcast-start-replay",
                participants=["participant-1"],
            ),
            "broadcast-start-replay",
        )["payload"]
        self.assertEqual(replay, first)
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(participant), [])
        self.assertEqual(db.EmoBroadcast.select().count(), 1)

    def test_same_intent_with_different_participants_conflicts(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(controller, participants=["participant-1"])
        self.get_messages(authority)
        messages = self.start_strict_broadcast(
            controller,
            request_id="broadcast-start-conflict",
        )
        error = self.get_error(messages, "broadcast-start-conflict")
        self.assertEqual(error["payload"]["code"], "conflict")

    def test_authority_replacement_first_rejects_without_broadcast_emit(self):
        _authority, participant, controller = self.connect_broadcast_devices()
        replacement = self.connect_device(
            "alice",
            "Alic3",
            "authority-1",
            "device:authority-replacement-first",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        for client in (replacement, participant, controller):
            self.get_messages(client)

        real_emit = emo_ws._emit_message
        emitted_actions = []

        def record_emit(message, *args, **kwargs):
            emitted_actions.append(message.get("action"))
            return real_emit(message, *args, **kwargs)

        with mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=record_emit,
        ):
            messages = self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-authority-replaced-first",
                intent_id="intent-authority-replaced-first",
                participants=["participant-1"],
            )

        error = self.get_error(
            messages,
            "broadcast-start-authority-replaced-first",
        )
        self.assertEqual(error["payload"]["code"], "authority_offline")
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertNotIn("broadcast.start", emitted_actions)
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in self.get_messages(replacement)
            )
        )
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in self.get_messages(participant)
            )
        )

    def test_broadcast_start_holds_authority_generation_through_exact_emit(self):
        authority, participant, controller = self.connect_broadcast_devices()
        replacement = self.connect_authenticated_client(
            "alice",
            "Alic3",
            request_id="auth-broadcast-authority-replacement",
        )
        old_authority_sid = get_state().get_sid_for_client(
            "authority-1",
            user_name="alice",
        )
        replacement_trying = threading.Event()
        replacement_entered = threading.Event()
        start_results = []
        start_errors = []
        replacement_messages = []
        replacement_errors = []
        emitted_targets = []
        entered_before_old_emit = []
        real_lifecycle = emo_ws.strictPhysicalGenerationLockSet
        real_emit = emo_ws._emit_message
        replacement_thread = None

        def observed_lifecycle(keys):
            @contextmanager
            def observed():
                is_replacement = (
                    threading.current_thread() is replacement_thread
                )
                if is_replacement:
                    replacement_trying.set()
                with real_lifecycle(keys):
                    if is_replacement:
                        replacement_entered.set()
                    yield

            return observed()

        def register_replacement():
            try:
                replacement_messages.extend(
                    self.register_device(
                        replacement,
                        "register-broadcast-authority-replacement",
                        {
                            "clientId": "authority-1",
                            "deviceSessionId": (
                                "device:authority-control-first"
                            ),
                            "roles": ["player"],
                            "capabilities": {
                                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                                "effectiveAtPlayback": True,
                            },
                        },
                    )
                )
            except BaseException as exc:  # pragma: no cover - asserted below
                replacement_errors.append(exc)

        replacement_thread = threading.Thread(target=register_replacement)

        def emit_and_start_replacement(message, *args, **kwargs):
            target_sid = args[0] if args else None
            if message.get("action") == "broadcast.start":
                emitted_targets.append(target_sid)
            if (
                message.get("action") == "broadcast.start"
                and target_sid == old_authority_sid
            ):
                replacement_thread.start()
                if not replacement_trying.wait(2):
                    raise RuntimeError(
                        "replacement did not reach generation lifecycle lock"
                    )
                entered_before_old_emit.append(
                    replacement_entered.is_set()
                )
            return real_emit(message, *args, **kwargs)

        def run_start():
            try:
                start_results.extend(
                    self.start_strict_broadcast(
                        controller,
                        request_id="broadcast-start-control-first",
                        intent_id="intent-control-first",
                        participants=["participant-1"],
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
            side_effect=emit_and_start_replacement,
        ):
            start_thread.start()
            start_thread.join(5)
            if replacement_thread.ident is not None:
                replacement_thread.join(5)

        self.assertFalse(start_thread.is_alive())
        self.assertIsNotNone(replacement_thread.ident)
        self.assertFalse(replacement_thread.is_alive())
        self.assertEqual(start_errors, [])
        self.assertEqual(replacement_errors, [])
        self.assertEqual(entered_before_old_emit, [False])
        self.assertTrue(replacement_entered.is_set())
        self.get_ack(start_results, "broadcast-start-control-first")
        new_authority_sid = get_state().get_sid_for_client(
            "authority-1",
            user_name="alice",
        )
        self.assertNotEqual(new_authority_sid, old_authority_sid)
        self.assertEqual(emitted_targets.count(old_authority_sid), 1)
        self.assertEqual(emitted_targets.count(new_authority_sid), 0)
        self.assertFalse(
            any(
                message["action"] == "broadcast.start"
                for message in replacement_messages
            )
        )
        self.assertEqual(
            len(
                [
                    message
                    for message in self.get_messages(participant)
                    if message["action"] == "broadcast.start"
                ]
            ),
            1,
        )

    def test_broadcast_start_never_redirects_participant_to_replacement_sid(self):
        authority, participant, controller = self.connect_broadcast_devices()
        state = get_state()
        authority_generation = state.get_current_physical_generation(
            "alice",
            "authority-1",
            "device:authority-1",
        )
        participant_generation = state.get_current_physical_generation(
            "alice",
            "participant-1",
            "device:participant-1",
        )
        owner_generation = state.get_current_physical_generation(
            "alice",
            "controller-1",
            "device:controller-1",
        )
        with mock.patch.object(emo_ws, "_run_post_commit_push"):
            start_messages = self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-before-participant-replacement",
                intent_id="intent-before-participant-replacement",
                participants=["participant-1"],
            )
        start_ack = self.get_ack(
            start_messages,
            "broadcast-start-before-participant-replacement",
        )["payload"]
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        replacement = self.connect_device(
            "alice",
            "Alic3",
            "participant-1",
            "device:participant-replacement",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.get_messages(replacement)
        new_participant_sid = state.get_sid_for_client(
            "participant-1",
            user_name="alice",
        )
        emitted_targets = []

        def record_emit(message, target_sid):
            emitted_targets.append((message["action"], target_sid))

        with mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=record_emit,
        ):
            emo_ws._emit_r18_broadcast_start(
                persisted,
                authority_generation,
                {
                    ("participant-1", "device:participant-1"):
                    participant_generation,
                },
                owner_generation,
            )

        self.assertFalse(
            any(
                action == "broadcast.start"
                and target_sid == new_participant_sid
                for action, target_sid in emitted_targets
            )
        )
        self.assertFalse(
            state.matches_current_physical_generation(
                participant_generation["userName"],
                participant_generation["clientId"],
                participant_generation["deviceSessionId"],
                participant_generation["sid"],
                participant_generation["connectionNonce"],
                participant_generation["connectionEpoch"],
            )
        )

    def test_broadcast_start_emit_holds_only_generation_locks(self):
        authority, participant, controller = self.connect_broadcast_devices()
        active = {
            "generation": 0,
            "context": 0,
            "pair": 0,
            "resource": 0,
            "database": 0,
            "mutation": 0,
        }
        observations = []
        state = get_state()

        def observed_scope(real_scope, name):
            def factory(*args, **kwargs):
                @contextmanager
                def observed():
                    with real_scope(*args, **kwargs):
                        active[name] += 1
                        try:
                            yield
                        finally:
                            active[name] -= 1

                return observed()

            return factory

        real_emit = emo_ws._emit_message

        def record_emit(message, *args, **kwargs):
            if message.get("action") == "broadcast.start":
                observation = dict(active)
                observation["state"] = bool(
                    getattr(state._lock, "_is_owned", lambda: False)()
                )
                observations.append(observation)
            return real_emit(message, *args, **kwargs)

        with mock.patch.object(
            emo_ws,
            "strictPhysicalGenerationLockSet",
            side_effect=observed_scope(
                emo_ws.strictPhysicalGenerationLockSet,
                "generation",
            ),
        ), mock.patch.object(
            emo_broadcast_store,
            "strictPlaybackContextLockSet",
            side_effect=observed_scope(
                emo_broadcast_store.strictPlaybackContextLockSet,
                "context",
            ),
        ), mock.patch.object(
            emo_broadcast_store,
            "strictAuthorityPairLockSet",
            side_effect=observed_scope(
                emo_broadcast_store.strictAuthorityPairLockSet,
                "pair",
            ),
        ), mock.patch.object(
            emo_broadcast_store,
            "broadcastResourceLock",
            side_effect=observed_scope(
                emo_broadcast_store.broadcastResourceLock,
                "resource",
            ),
        ), mock.patch.object(
            emo_broadcast_store,
            "broadcastTransaction",
            side_effect=observed_scope(
                emo_broadcast_store.broadcastTransaction,
                "database",
            ),
        ), mock.patch.object(
            emo_ws,
            "broadcastMutationLock",
            side_effect=observed_scope(
                emo_ws.broadcastMutationLock,
                "mutation",
            ),
        ), mock.patch.object(
            emo_ws,
            "_emit_message",
            side_effect=record_emit,
        ):
            messages = self.start_strict_broadcast(
                controller,
                request_id="broadcast-start-lock-boundary",
                intent_id="intent-lock-boundary",
                participants=["participant-1"],
            )

        self.get_ack(messages, "broadcast-start-lock-boundary")
        self.assertEqual(len(observations), 3)
        for observation in observations:
            self.assertEqual(observation["generation"], 1)
            for name in (
                "context",
                "pair",
                "resource",
                "database",
                "mutation",
                "state",
            ):
                self.assertEqual(observation[name], 0, observation)
        self.get_messages(authority)
        self.get_messages(participant)

    def test_source_change_before_store_commit_rejects_without_partial_rows(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        create_broadcast = emo_ws.createBroadcastState

        def mutate_source_before_create(*args, **kwargs):
            db.EmoPlaybackContext.update(version=2).where(
                db.EmoPlaybackContext.playback_context_id
                == "context-broadcast-source"
            ).execute()
            return create_broadcast(*args, **kwargs)

        with mock.patch.object(
            emo_ws,
            "createBroadcastState",
            side_effect=mutate_source_before_create,
        ):
            messages = self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            )
        error = self.get_error(messages, "broadcast-start-1")
        self.assertEqual(error["payload"]["code"], "conflict")
        for model in (
            db.EmoBroadcast,
            db.EmoBroadcastParticipant,
            db.EmoBroadcastFence,
            db.EmoBroadcastRevision,
            db.EmoBroadcastDelivery,
        ):
            self.assertEqual(model.select().count(), 0, model.__name__)

    def test_ordinary_context_mutation_store_paths_hit_one_barrier(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        self.get_messages(authority)
        context_id = "context-participant-original"
        before = getPlaybackContextState(context_id)
        mutation_functions = (
            createPlaybackControlTransaction,
            settlePlaybackControlTransaction,
            applyStrictPlaybackUpdate,
            createPlaybackPrepareTransaction,
            settlePlaybackPrepareTransaction,
            savePlaybackLocalIntent,
            createStrictPlaybackContextState,
            closeStrictPlaybackContextState,
            mutateStrictPlaybackContextQueue,
            mutateStrictPlaybackContextControl,
            createStrictPlaybackHandoff,
            terminateStrictPlaybackHandoff,
            commitStrictPlaybackHandoff,
        )
        for mutation in mutation_functions:
            with self.subTest(mutation=mutation.__name__):
                with self.assertRaises(PlaybackContextBroadcastBarrierError):
                    mutation(context_id)
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            ensureStrictPlaybackContextState(
                "alice",
                "participant-1",
                "device:participant-1",
                ["original-song-1"],
                0,
                500,
                "paused",
            )
        self.assertEqual(getPlaybackContextState(context_id), before)

    def test_ordinary_queue_sync_returns_canonical_conflict_without_push(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        for client in (authority, participant, controller):
            self.get_messages(client)
        before = getPlaybackContextState("context-participant-original")
        participant.emit(
            "message",
            {
                "type": "state",
                "action": "queue.context.sync",
                "requestId": "ordinary-queue-blocked-1",
                "payload": {
                    "playbackContextId": "context-participant-original",
                    "deviceSessionId": "device:participant-1",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "positionSampledAtServerMs": int(time.time() * 1000),
                    "baseQueueRevision": before["queueRevision"],
                    "baseControlVersion": before["controlVersion"],
                },
            },
            namespace="/emo",
        )
        error = self.get_error(
            self.get_messages(participant),
            "ordinary-queue-blocked-1",
        )
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual(
            error["payload"]["currentVersion"],
            before["version"],
        )
        self.assertEqual(
            error["payload"]["currentQueueRevision"],
            before["queueRevision"],
        )
        self.assertEqual(
            error["payload"]["currentControlVersion"],
            before["controlVersion"],
        )
        self.assertEqual(
            getPlaybackContextState("context-participant-original"),
            before,
        )
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_source_noop_ensure_allowed_but_close_and_handoff_are_blocked(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        before = getPlaybackContextState("context-broadcast-source")
        ensured = ensureStrictPlaybackContextState(
            "alice",
            "authority-1",
            "device:authority-1",
            ["source-song-1", "source-song-2"],
            0,
            before["positionMs"],
            before["state"],
        )
        self.assertFalse(ensured.mutated)
        self.assertEqual(ensured.canonical_context, before)
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            closeStrictPlaybackContextState(
                "context-broadcast-source",
                "alice",
            )
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            createStrictPlaybackHandoff(
                "context-broadcast-source",
                {
                    "userName": "alice",
                    "sourceClientId": "authority-1",
                    "sourceDeviceSessionId": "device:authority-1",
                    "sourceConnectionNonce": "authority-nonce-1",
                    "sourceConnectionEpoch": 1,
                    "targetClientId": "participant-1",
                    "targetDeviceSessionId": "device:participant-1",
                    "targetConnectionNonce": "participant-nonce-1",
                    "targetConnectionEpoch": 1,
                },
                "device:participant-1",
            )
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            ensureStrictPlaybackContextState(
                "alice",
                "authority-1",
                "device:authority-rebound",
                ["source-song-1", "source-song-2"],
                0,
                before["positionMs"],
                before["state"],
            )
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            createStrictPlaybackContextState(
                "context-second-source-binding",
                "alice",
                "authority-1",
                "device:authority-1",
                ["source-song-1"],
                0,
                0,
                "playing",
            )
        self.report_source_state(authority, client_seq=2)
        self.assertEqual(
            getDevicePlaybackState(
                "context-broadcast-source",
                "authority-1",
            )["clientSeq"],
            2,
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source")["lifecycle"],
            "active",
        )

    def test_handoff_target_pair_cannot_cross_ordinary_barrier(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        self.start_strict_broadcast(
            controller,
            participants=["participant-1"],
        )
        self.get_messages(authority)
        source_result = createStrictPlaybackContextState(
            "context-handoff-other-source",
            "alice",
            "other-source",
            "device:other-source",
            ["other-song"],
            0,
            0,
            "playing",
        )
        handoff = {
            "handoffId": "handoff-blocked-target",
            "userName": "alice",
            "sourceClientId": "other-source",
            "sourceDeviceSessionId": "device:other-source",
            "sourceConnectionNonce": "other-source-nonce",
            "sourceConnectionEpoch": 1,
            "targetClientId": "participant-1",
            "targetDeviceSessionId": "device:participant-1",
            "targetConnectionNonce": "participant-nonce-1",
            "targetConnectionEpoch": 1,
            "baseControlVersion": source_result.canonical_context[
                "controlVersion"
            ],
        }
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            createStrictPlaybackHandoff(
                "context-handoff-other-source",
                handoff,
                "device:participant-1",
            )
        db.EmoPlaybackHandoff.create(
            handoff_id="handoff-complete-blocked-target",
            playback_context_id="context-handoff-other-source",
            user_name="alice",
            source_client_id="other-source",
            source_device_session_id="device:other-source",
            source_connection_nonce="other-source-nonce",
            source_connection_epoch=1,
            target_client_id="participant-1",
            target_device_session_id="device:participant-1",
            target_connection_nonce="participant-nonce-1",
            target_connection_epoch=1,
            status="committing",
            base_control_version=source_result.canonical_context[
                "controlVersion"
            ],
            snapshot_json="{}",
        )
        with self.assertRaises(PlaybackContextBroadcastBarrierError):
            completeStrictPlaybackHandoff(
                "context-handoff-other-source",
                "handoff-complete-blocked-target",
                "alice",
                "participant-1",
                "device:participant-1",
                position_ms=0,
                queue_index=0,
                track_id="song-1",
                state="playing",
                position_sampled_at_server_ms=1000,
                playback_rate=1.0,
                applied_control_version=2,
                client_seq=1,
                server_received_at_ms=1000,
                expected_source_client_id="other-source",
                expected_source_device_session_id="device:other-source",
                expected_source_connection_nonce="other-source-nonce",
                expected_source_connection_epoch=1,
                expected_target_connection_nonce="participant-nonce-1",
                expected_target_connection_epoch=1,
            )
        unchanged_source = getPlaybackContextState(
            "context-handoff-other-source"
        )
        self.assertEqual(unchanged_source["authorityClientId"], "other-source")

    def test_cross_profile_occupancy_matrix_preserves_source_and_blocks_target(self) -> None:
        _, _, controller = self.connect_broadcast_devices()
        other = self._additional_player("other")
        source = getPlaybackContextState("context-broadcast-source")
        self.create_raced_handoff("active-handoff")
        # The Handoff source is fenced even when the proposed Broadcast
        # recipient is unrelated to the Handoff target.
        for status in ("preparing", "committed"):
            with self.subTest(status=status):
                db.EmoPlaybackHandoff.update(status=status).where(
                    db.EmoPlaybackHandoff.handoff_id == "active-handoff"
                ).execute()
                messages = self.start_strict_broadcast(
                    controller,
                    request_id=status,
                    intent_id=status,
                    participants=["other"],
                )
                error = self.get_error(messages, status)["payload"]
                self.assertEqual(error["code"], "conflict")
                self.assertEqual(error["playbackContextId"], "context-broadcast-source")
                for field in ("Epoch", "Version", "ControlVersion", "QueueRevision"):
                    self.assertEqual(
                        error["current" + field], source[field[0].lower() + field[1:]]
                    )
                self.assertEqual(getPlaybackContextState("context-broadcast-source"), source)
                self.assertEqual(getPlaybackHandoff("active-handoff")["status"], status)
                self.assertEqual(db.EmoBroadcast.select().count(), 0)
                self.assertEqual(db.EmoBroadcastFence.select().count(), 0)
                self.assertFalse(
                    any(m["action"] == "broadcast.start" for m in self.get_messages(other))
                )

    def test_broadcast_start_rejects_handoff_target_before_persisting_rows(self) -> None:
        _, target, controller = self.connect_broadcast_devices()
        other = self._additional_player("other", state="playing")
        eligible = self._additional_player("eligible")
        self.report_strict_playback_context(
            other, "other-playing", "context-other", "device:other"
        )
        self.create_raced_handoff("another-handoff")
        before = getPlaybackContextState("context-participant-original")
        messages = self.start_strict_broadcast(
            controller,
            playbackContextId="context-other",
            participants=["participant-1"],
        )
        self.assertEqual(
            self.get_error(messages, "broadcast-start-1")["payload"]["code"], "bad_request"
        )
        self.assertEqual(db.EmoBroadcast.select().count(), 0)
        self.assertEqual(db.EmoBroadcastFence.select().count(), 0)

        messages = self.start_strict_broadcast(
            controller,
            request_id="mixed-start",
            intent_id="mixed-intent",
            playbackContextId="context-other",
            participants=["participant-1", "eligible"],
        )
        ack = self.get_ack(messages, "mixed-start")["payload"]
        self.assertEqual(ack["participants"], ["eligible"])
        self.assertEqual(ack["skippedClientIds"], ["participant-1"])
        self.assertEqual(
            self._push(self.get_messages(eligible))["payload"]["participants"], ["eligible"]
        )
        self.assertFalse(
            any(m["action"] == "broadcast.start" for m in self.get_messages(target))
        )
        self.assertEqual(getPlaybackContextState("context-participant-original"), before)
        self.assertEqual(getPlaybackHandoff("another-handoff")["status"], "preparing")

    def test_restore_pending_ensure_is_cached_without_side_effects(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        terminal_snapshot = dict(
            persisted["snapshot"],
            lifecycleState="stopped",
            broadcastRevision=2,
        )
        terminalBroadcastState(
            start_ack["broadcastId"],
            terminal_snapshot,
            {
                "action": "broadcast.stop",
                "broadcastId": start_ack["broadcastId"],
            },
        )
        for client in (authority, participant, controller):
            self.get_messages(client)
        before = getPlaybackContextState("context-participant-original")
        request_message = {
            "type": "command",
            "action": "playback.context.ensure",
            "requestId": "restore-pending-ensure-1",
            "payload": {
                "deviceSessionId": "device:participant-1",
                "queueSongIds": ["replacement-song"],
                "currentIndex": 0,
                "positionMs": 0,
                "state": "paused",
            },
        }
        participant.emit("message", request_message, namespace="/emo")
        first = self.get_error(
            self.get_messages(participant),
            "restore-pending-ensure-1",
        )
        participant.emit("message", request_message, namespace="/emo")
        replay = self.get_error(
            self.get_messages(participant),
            "restore-pending-ensure-1",
        )
        self.assertEqual(first["payload"], replay["payload"])
        self.assertEqual(first["payload"]["code"], "restore_in_progress")
        self.assertTrue(first["payload"]["retryable"])
        self.assertEqual(
            first["payload"]["playbackContextId"],
            "context-participant-original",
        )
        self.assertEqual(
            {
                key: first["payload"][key]
                for key in (
                    "currentEpoch",
                    "currentVersion",
                    "currentQueueRevision",
                    "currentControlVersion",
                )
            },
            {
                "currentEpoch": before["epoch"],
                "currentVersion": before["version"],
                "currentQueueRevision": before["queueRevision"],
                "currentControlVersion": before["controlVersion"],
            },
        )
        self.assertEqual(
            getPlaybackContextState("context-participant-original"),
            before,
        )

    def test_restore_pending_blocks_full_write_matrix_with_four_cursors(self):
        authority, participant, controller = self.connect_broadcast_devices(
            participant_roles=["player", "controller"],
        )
        self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        before = getPlaybackContextState("context-participant-original")
        sampled_at_ms = int(time.time() * 1000)
        common_control = {
            "playbackContextId": "context-participant-original",
            "baseControlVersion": before["controlVersion"],
        }
        requests = [
            (
                "command",
                "playback.context.ensure",
                {
                    "deviceSessionId": "device:participant-1",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "state": "paused",
                },
            ),
            (
                "command",
                "playback.context.prepare",
                {
                    "playbackContextId": "context-participant-original",
                    "intentId": "restore-blocked-prepare",
                    "baseControlVersion": before["controlVersion"],
                },
            ),
            (
                "command",
                "playback.context.close",
                {
                    "playbackContextId": "context-participant-original",
                    "expectedEpoch": before["epoch"],
                    "baseVersion": before["version"],
                },
            ),
            (
                "state",
                "queue.context.sync",
                {
                    "playbackContextId": "context-participant-original",
                    "deviceSessionId": "device:participant-1",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "positionSampledAtServerMs": sampled_at_ms,
                    "baseQueueRevision": before["queueRevision"],
                    "baseControlVersion": before["controlVersion"],
                },
            ),
            (
                "command",
                "queue.playItem",
                dict(
                    common_control,
                    queueIndex=0,
                    baseQueueRevision=before["queueRevision"],
                ),
            ),
            ("command", "player.play", dict(common_control)),
            ("command", "player.pause", dict(common_control)),
            (
                "command",
                "player.seek",
                dict(common_control, positionMs=0),
            ),
            ("command", "player.next", dict(common_control)),
            ("command", "player.prev", dict(common_control)),
            (
                "event",
                "playback.update",
                {
                    "playbackContextId": "context-participant-original",
                    "deviceSessionId": "device:participant-1",
                    "origin": "passive",
                    "appliedControlVersion": before["controlVersion"],
                    "state": "paused",
                    "trackId": "original-song-1",
                    "positionMs": before["positionMs"],
                    "positionSampledAtServerMs": sampled_at_ms,
                    "playbackRate": 1.0,
                    "clientSeq": 1,
                },
            ),
            (
                "event",
                "playback.context.prepared",
                {
                    "playbackContextId": "context-participant-original",
                    "deviceSessionId": "device:participant-1",
                    "intentId": "restore-blocked-prepared",
                    "ready": True,
                },
            ),
            (
                "command",
                "follow.start",
                {
                    "sourcePlaybackContextId": "context-broadcast-source",
                    "deviceSessionId": "device:participant-1",
                },
            ),
            (
                "command",
                "broadcast.start",
                {
                    "playbackContextId": "context-participant-original",
                    "intentId": "restore-blocked-broadcast",
                    "participants": ["authority-1"],
                },
            ),
            (
                "command",
                "playback.handoff.start",
                {
                    "playbackContextId": "context-participant-original",
                    "targetClientId": "authority-1",
                    "targetDeviceSessionId": "device:authority-1",
                    "baseControlVersion": before["controlVersion"],
                },
            ),
        ]
        counts_before = {
            model: model.select().count()
            for model in (
                db.EmoPlaybackControlTransaction,
                db.EmoPlaybackPrepareTransaction,
                db.EmoPlaybackHandoff,
                db.EmoBroadcastFence,
            )
        }

        for index, (message_type, action, payload) in enumerate(requests):
            with self.subTest(action=action):
                request_id = "restore-matrix-%d" % index
                participant.emit(
                    "message",
                    {
                        "type": message_type,
                        "action": action,
                        "requestId": request_id,
                        "payload": payload,
                    },
                    namespace="/emo",
                )
                messages = self.get_messages(participant)
                error = self.get_error(messages, request_id)
                self.assertEqual(error["payload"]["code"], "restore_in_progress")
                self.assertTrue(error["payload"]["retryable"])
                self.assertEqual(
                    error["payload"]["playbackContextId"],
                    "context-participant-original",
                )
                self.assertEqual(
                    {
                        name: error["payload"][name]
                        for name in (
                            "currentEpoch",
                            "currentVersion",
                            "currentQueueRevision",
                            "currentControlVersion",
                        )
                    },
                    {
                        "currentEpoch": before["epoch"],
                        "currentVersion": before["version"],
                        "currentQueueRevision": before["queueRevision"],
                        "currentControlVersion": before["controlVersion"],
                    },
                )
                self.assertEqual(
                    getPlaybackContextState("context-participant-original"),
                    before,
                )

        for model, count in counts_before.items():
            self.assertEqual(model.select().count(), count, model.__name__)
        self.assertEqual(self.get_messages(authority), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_restore_pending_negative_prepared_matches_only(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        restore_fence_count = (
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count()
        )
        before = getPlaybackContextState("context-participant-original")
        generation = get_state().get_current_physical_generation(
            "alice",
            "participant-1",
            "device:participant-1",
        )
        db.EmoPlaybackPrepareTransaction.create(
            playback_context_id="context-participant-original",
            user_name="alice",
            epoch=before["epoch"],
            intent_id="raced-prepare-intent",
            requesting_client_id="controller-1",
            authority_client_id="participant-1",
            authority_device_session_id="device:participant-1",
            routed_connection_nonce=generation["connectionNonce"],
            routed_connection_epoch=generation["connectionEpoch"],
            request_fingerprint="a" * 64,
            control_version=before["controlVersion"],
            status="preparing",
            deadline_at_ms=int(time.time() * 1000) + 10000,
        )

        def send(intent_id, request_id):
            participant.emit(
                "message",
                {
                    "type": "event",
                    "action": "playback.context.prepared",
                    "requestId": request_id,
                    "payload": {
                        "playbackContextId": "context-participant-original",
                        "deviceSessionId": "device:participant-1",
                        "intentId": intent_id,
                        "ready": False,
                        "errorCode": "restore_in_progress",
                    },
                },
                namespace="/emo",
            )
            return self.get_messages(participant)

        mismatched = send(
            "different-prepare-intent",
            "restore-negative-prepared-mismatch",
        )
        self.assertEqual(
            self.get_error(
                mismatched,
                "restore-negative-prepared-mismatch",
            )["payload"]["code"],
            "conflict",
        )
        self.assertEqual(
            getPlaybackPrepareTransaction(
                "context-participant-original",
                before["epoch"],
                "raced-prepare-intent",
            )["status"],
            "preparing",
        )

        matched = send(
            "raced-prepare-intent",
            "restore-negative-prepared-match",
        )
        confirmation = self._push(
            matched,
            "playback.context.prepared",
        )
        self.assertFalse(confirmation["payload"]["ready"])
        self.assertEqual(
            confirmation["payload"]["errorCode"],
            "restore_in_progress",
        )
        prepared = getPlaybackPrepareTransaction(
            "context-participant-original",
            before["epoch"],
            "raced-prepare-intent",
        )
        self.assertEqual(prepared["status"], "failed")
        self.assertEqual(prepared["errorCode"], "restore_in_progress")
        self.assertEqual(
            getPlaybackContextState("context-participant-original"),
            before,
        )
        self.assertEqual(
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count(),
            restore_fence_count,
        )

    def test_restore_pending_negative_ready_matches_only(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        restore_fence_count = (
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count()
        )
        before = getPlaybackContextState("context-broadcast-source")
        self.create_raced_handoff(
            "raced-ready-handoff",
            prepare_id="raced-ready-prepare",
        )

        def send(prepare_id, request_id, ready, error_code=None):
            payload = {
                "playbackContextId": "context-broadcast-source",
                "prepareId": prepare_id,
                "handoffId": "raced-ready-handoff",
                "deviceSessionId": "device:participant-1",
                "ready": ready,
            }
            if error_code is not None:
                payload["errorCode"] = error_code
            participant.emit(
                "message",
                {
                    "type": "event",
                    "action": "playback.ready",
                    "requestId": request_id,
                    "payload": payload,
                },
                namespace="/emo",
            )
            return self.get_messages(participant)

        positive = send(
            "raced-ready-prepare",
            "restore-positive-ready-blocked",
            True,
        )
        positive_error = self.get_error(
            positive,
            "restore-positive-ready-blocked",
        )
        self.assertEqual(
            positive_error["payload"]["code"],
            "restore_in_progress",
        )
        self.assertEqual(
            getPlaybackHandoff("raced-ready-handoff")["status"],
            "preparing",
        )

        mismatched = send(
            "different-ready-prepare",
            "restore-negative-ready-mismatch",
            False,
            "restore_in_progress",
        )
        self.assertEqual(
            self.get_error(
                mismatched,
                "restore-negative-ready-mismatch",
            )["payload"]["code"],
            "not_found",
        )
        self.assertEqual(
            getPlaybackHandoff("raced-ready-handoff")["status"],
            "preparing",
        )

        matched = send(
            "raced-ready-prepare",
            "restore-negative-ready-match",
            False,
            "restore_in_progress",
        )
        status = self._push(matched, "playback.handoff.status")
        self.assertEqual(status["payload"]["status"], "failed")
        handoff = getPlaybackHandoff("raced-ready-handoff")
        self.assertEqual(handoff["status"], "failed")
        self.assertEqual(handoff["errorCode"], "restore_in_progress")
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before,
        )
        self.assertEqual(
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count(),
            restore_fence_count,
        )

        failed_handoff = self.create_raced_handoff(
            "raced-commit-failed-handoff",
            status="committing",
            prepare_id="raced-commit-failed-prepare",
        )
        participant.emit(
            "message",
            {
                "type": "command",
                "action": "playback.handoff.cancel",
                "requestId": "restore-handoff-commit-failed-allowed",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "handoffId": failed_handoff["handoffId"],
                    "reason": "commit_failed",
                    "errorCode": "commit_failed",
                    "errorMessage": "commit_failed",
                },
            },
            namespace="/emo",
        )
        failed_messages = self.get_messages(participant)
        self.get_ack(
            failed_messages,
            "restore-handoff-commit-failed-allowed",
        )
        failed_status = self._push(
            failed_messages,
            "playback.handoff.status",
        )
        self.assertEqual(failed_status["payload"]["status"], "failed")
        self.assertEqual(failed_status["payload"]["errorCode"], "commit_failed")
        persisted_failure = getPlaybackHandoff(failed_handoff["handoffId"])
        self.assertEqual(persisted_failure["status"], "failed")
        self.assertEqual(persisted_failure["errorCode"], "commit_failed")
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before,
        )
        self.assertEqual(
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count(),
            restore_fence_count,
        )

    def test_restore_pending_blocks_complete_but_allows_handoff_cancel(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.terminalize_broadcast_with_restore_pending(
            authority,
            participant,
            controller,
        )
        restore_fence_count = (
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count()
        )
        before = getPlaybackContextState("context-broadcast-source")
        handoff = self.create_raced_handoff(
            "raced-complete-handoff",
            status="committing",
            prepare_id="raced-complete-prepare",
        )
        sampled_at_ms = int(time.time() * 1000)
        participant.emit(
            "message",
            {
                "type": "event",
                "action": "playback.handoff.complete",
                "requestId": "restore-complete-blocked",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "handoffId": "raced-complete-handoff",
                    "deviceSessionId": "device:participant-1",
                    "queueIndex": 0,
                    "trackId": "source-song-1",
                    "state": "playing",
                    "positionMs": 1000,
                    "positionSampledAtServerMs": sampled_at_ms,
                    "playbackRate": 1.0,
                    "appliedControlVersion": handoff["controlVersion"],
                    "clientSeq": 1,
                },
            },
            namespace="/emo",
        )
        blocked = self.get_error(
            self.get_messages(participant),
            "restore-complete-blocked",
        )
        self.assertEqual(blocked["payload"]["code"], "restore_in_progress")
        self.assertEqual(
            getPlaybackHandoff("raced-complete-handoff")["status"],
            "committing",
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before,
        )

        participant.emit(
            "message",
            {
                "type": "command",
                "action": "playback.handoff.cancel",
                "requestId": "restore-handoff-cancel-allowed",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "handoffId": "raced-complete-handoff",
                },
            },
            namespace="/emo",
        )
        cancel_messages = self.get_messages(participant)
        self.get_ack(cancel_messages, "restore-handoff-cancel-allowed")
        self.assertEqual(
            getPlaybackHandoff("raced-complete-handoff")["status"],
            "cancelled",
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before,
        )
        self.assertEqual(
            db.EmoBroadcastFence.select()
            .where(
                (db.EmoBroadcastFence.client_id == "participant-1")
                & (db.EmoBroadcastFence.phase == "restorePending")
            )
            .count(),
            restore_fence_count,
        )

    def test_restore_pending_closed_context_uses_tombstone_four_cursors(self):
        participant = self.connect_device(
            "alice",
            "Alic3",
            "closed-participant",
            "device:closed-participant",
            ["player"],
            capabilities={
                CAPABILITY_PLAYBACK_CONTEXT_V2: True,
                "effectiveAtPlayback": True,
            },
        )
        self.ensure_playback_context(
            participant,
            "create-closed-restore-context",
            playback_context_id="closed-restore-context",
            device_session_id="device:closed-participant",
            queue_song_ids=["closed-song"],
            position_ms=25,
            state="paused",
        )
        self.get_messages(participant)
        closeStrictPlaybackContextState(
            "closed-restore-context",
            "alice",
            expected_epoch=1,
            base_version=1,
            requesting_client_id="closed-participant",
            requesting_device_session_id="device:closed-participant",
        )
        tombstone = getPlaybackContextCloseTombstone(
            "closed-restore-context",
            "alice",
        )
        db.EmoBroadcastFence.create(
            resource_key="restore-closed-pair-fence",
            broadcast_id="broadcast-closed-restore",
            user_name="alice",
            role="ordinary",
            phase="restorePending",
            playback_context_id="closed-restore-context",
            client_id="closed-participant",
            device_session_id="device:closed-participant",
        )

        participant.emit(
            "message",
            {
                "type": "command",
                "action": "playback.context.ensure",
                "requestId": "restore-closed-ensure",
                "payload": {
                    "deviceSessionId": "device:closed-participant",
                    "queueSongIds": ["replacement-song"],
                    "currentIndex": 0,
                    "positionMs": 0,
                    "state": "paused",
                },
            },
            namespace="/emo",
        )
        error = self.get_error(
            self.get_messages(participant),
            "restore-closed-ensure",
        )
        self.assertEqual(error["payload"]["code"], "restore_in_progress")
        self.assertEqual(
            {
                name: error["payload"][name]
                for name in (
                    "currentEpoch",
                    "currentVersion",
                    "currentQueueRevision",
                    "currentControlVersion",
                )
            },
            {
                "currentEpoch": tombstone["finalEpoch"],
                "currentVersion": tombstone["finalVersion"],
                "currentQueueRevision": tombstone["finalQueueRevision"],
                "currentControlVersion": tombstone["finalControlVersion"],
            },
        )

    def test_broadcast_pause_atomically_targets_source_and_ordinary(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.pause",
                "requestId": "broadcast-pause-r18-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        controller_messages = self.get_messages(controller)
        self.assertFalse(
            [
                message
                for message in controller_messages
                if message["action"] == "system.error"
            ],
            controller_messages,
        )
        self.get_ack(controller_messages, "broadcast-pause-r18-1")
        observer = self._push(controller_messages, "broadcast.pause")
        source_messages = self.get_messages(authority)
        ordinary_messages = self.get_messages(participant)
        source_command = self._push(source_messages, "player.pause")
        ordinary = self._push(ordinary_messages, "broadcast.pause")
        self.assertFalse(
            any(
                message["action"] == "broadcast.pause"
                for message in source_messages
            )
        )
        self.assertNotIn("deliveryId", observer["payload"])
        self.assertIn("deliveryId", ordinary["payload"])
        for field_name in ("effectiveAtServerMs", "serverTimeMs"):
            self.assertEqual(
                source_command["payload"][field_name],
                ordinary["payload"][field_name],
            )
            self.assertEqual(
                observer["payload"][field_name],
                ordinary["payload"][field_name],
            )
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        context = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(persisted["snapshot"]["state"], "paused")
        self.assertEqual(
            persisted["snapshot"]["sourceControlVersion"],
            context["controlVersion"],
        )
        self.assertEqual(context["controlVersion"], 2)
        self.assertEqual(
            persisted["snapshot"]["serverUpdatedAtMs"],
            ordinary["payload"]["effectiveAtServerMs"],
        )
        transaction = db.EmoPlaybackControlTransaction.get()
        accepted_target = json.loads(transaction.accepted_target_json)
        self.assertEqual(
            accepted_target["effectiveAtServerMs"],
            ordinary["payload"]["effectiveAtServerMs"],
        )
        serialized = emo_ws.getPlaybackControlTransaction(
            "context-broadcast-source",
            context["epoch"],
            context["controlVersion"],
        )
        state = get_state()
        requester_generation = state.get_current_physical_generation(
            "alice",
            "controller-1",
            "device:controller-1",
        )
        authority_generation = state.get_current_physical_generation(
            "alice",
            "authority-1",
            "device:authority-1",
        )
        self.assertEqual(
            (
                serialized["requestingClientId"],
                serialized["requestingDeviceSessionId"],
                serialized["requestingConnectionNonce"],
                serialized["requestingConnectionEpoch"],
            ),
            (
                requester_generation["clientId"],
                requester_generation["deviceSessionId"],
                requester_generation["connectionNonce"],
                requester_generation["connectionEpoch"],
            ),
        )
        self.assertEqual(
            (
                serialized["authorityClientId"],
                serialized["authorityDeviceSessionId"],
                serialized["routedConnectionNonce"],
                serialized["routedConnectionEpoch"],
            ),
            (
                authority_generation["clientId"],
                authority_generation["deviceSessionId"],
                authority_generation["connectionNonce"],
                authority_generation["connectionEpoch"],
            ),
        )
        self.assertEqual(
            serialized["effectiveAtServerMs"],
            source_command["payload"]["effectiveAtServerMs"],
        )
        self.assertGreaterEqual(
            serialized["executionEligibleAtMs"],
            serialized["effectiveAtServerMs"],
        )
        self.assertEqual(
            serialized["watchdogDeadlineAtMs"],
            serialized["executionEligibleAtMs"]
            + serialized["executionTimeoutMs"]
            + 2000,
        )

    def test_broadcast_source_dependency_enqueues_once_then_activates(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        context = getPlaybackContextState("context-broadcast-source")
        state = get_state()
        requester_generation = state.get_current_physical_generation(
            "alice",
            "controller-1",
            "device:controller-1",
        )
        authority_generation = state.get_current_physical_generation(
            "alice",
            "authority-1",
            "device:authority-1",
        )
        createPlaybackControlTransaction(
            "context-broadcast-source",
            "alice",
            context["epoch"],
            context["controlVersion"],
            requester_generation["clientId"],
            authority_generation["clientId"],
            authority_generation["deviceSessionId"],
            authority_generation["connectionNonce"],
            authority_generation["connectionEpoch"],
            "player.next",
            {
                "state": "playing",
                "trackId": "source-song-2",
                "positionMs": 0,
                "queueIndex": 1,
            },
            int(time.time() * 1000),
            15000,
            requesting_device_session_id=requester_generation[
                "deviceSessionId"
            ],
            requesting_connection_nonce=requester_generation[
                "connectionNonce"
            ],
            requesting_connection_epoch=requester_generation[
                "connectionEpoch"
            ],
        )

        with mock.patch.object(emo_ws, "_start_control_watchdog") as watchdog:
            controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.pause",
                    "requestId": "broadcast-pause-dependent-1",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": start_ack["broadcastId"],
                        "baseControlVersion": 1,
                    },
                },
                namespace="/emo",
            )
            controller_messages = self.get_messages(controller)
            self.get_ack(
                controller_messages,
                "broadcast-pause-dependent-1",
            )
            source_commands = [
                message
                for message in self.get_messages(authority)
                if message["action"] == "player.pause"
            ]
            self.assertEqual(len(source_commands), 1)
            self.assertEqual(
                source_commands[0]["payload"]["dependsOnControlVersion"],
                1,
            )
            dependent = emo_ws.getPlaybackControlTransaction(
                "context-broadcast-source",
                context["epoch"],
                2,
            )
            self.assertNotIn("executionEligibleAtMs", dependent)
            self.assertNotIn("watchdogDeadlineAtMs", dependent)
            watchdog.assert_not_called()

            terminal_at_ms = dependent["effectiveAtServerMs"] + 1500
            settlement = settlePlaybackControlTransaction(
                "context-broadcast-source",
                context["epoch"],
                1,
                "committed",
                terminal_at_ms,
                applied_control_version=1,
            )
            self.assertEqual(
                len(settlement.execution_eligible_transactions),
                1,
            )
            with mock.patch.object(emo_ws, "_emit_message") as emit:
                activated = emo_ws._activate_execution_eligible_control_transaction(
                    settlement.execution_eligible_transactions[0],
                    getPlaybackContextState("context-broadcast-source"),
                )
            self.assertTrue(activated)
            emit.assert_not_called()

        eligible = emo_ws.getPlaybackControlTransaction(
            "context-broadcast-source",
            context["epoch"],
            2,
        )
        self.assertEqual(eligible["executionEligibleAtMs"], terminal_at_ms)
        self.assertGreater(
            eligible["executionEligibleAtMs"]
            - eligible["effectiveAtServerMs"],
            1000,
        )
        self.assertEqual(
            eligible["watchdogDeadlineAtMs"],
            eligible["executionEligibleAtMs"]
            + eligible["executionTimeoutMs"]
            + 2000,
        )
        watchdog.assert_called_once()

    def test_broadcast_source_effective_at_miss_uses_remote_failed_feedback(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.pause",
                "requestId": "broadcast-pause-late-source-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        self.get_ack(
            self.get_messages(controller),
            "broadcast-pause-late-source-1",
        )
        source_command = self._push(
            self.get_messages(authority),
            "player.pause",
        )
        self.get_messages(participant)
        self.get_messages(controller)
        late_at_ms = source_command["payload"]["effectiveAtServerMs"] + 1001

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=late_at_ms,
        ):
            self.update_source_playback(
                authority,
                2,
                late_at_ms,
                origin="remoteCommand",
                executionStatus="failed",
                commandControlVersion=2,
                appliedControlVersion=1,
                errorCode="effective_at_missed",
                state="playing",
                trackId="source-song-1",
                positionMs=1000,
            )

        transaction = emo_ws.getPlaybackControlTransaction(
            "context-broadcast-source",
            1,
            2,
        )
        self.assertEqual(transaction["status"], "failed")
        self.assertEqual(transaction["errorCode"], "effective_at_missed")
        self.assertGreater(
            late_at_ms - transaction["effectiveAtServerMs"],
            1000,
        )
        all_messages = []
        for client in (authority, participant, controller):
            all_messages.extend(self.get_messages(client))
        self.assertTrue(
            any(message["action"] == "playback.update" for message in all_messages)
        )
        self.assertFalse(
            any(
                message["action"] == "playback.control.settled"
                for message in all_messages
            )
        )

    def test_broadcast_play_item_advances_source_and_broadcast_cursors_once(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.playItem",
                "requestId": "broadcast-play-item-r18-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "queueIndex": 1,
                    "baseQueueRevision": 1,
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        controller_messages = self.get_messages(controller)
        self.assertFalse(
            [
                message
                for message in controller_messages
                if message["action"] == "system.error"
            ],
            controller_messages,
        )
        self.get_ack(
            controller_messages,
            "broadcast-play-item-r18-1",
        )
        source = self._push(
            self.get_messages(authority),
            "queue.playItem",
        )
        ordinary = self._push(
            self.get_messages(participant),
            "broadcast.playItem",
        )
        context = getPlaybackContextState("context-broadcast-source")
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(context["currentIndex"], 1)
        self.assertEqual(context["queueRevision"], 2)
        self.assertEqual(context["controlVersion"], 2)
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(persisted["snapshot"]["sourceQueueRevision"], 2)
        self.assertEqual(persisted["snapshot"]["sourceControlVersion"], 2)
        self.assertEqual(persisted["snapshot"]["trackId"], "source-song-2")
        self.assertEqual(
            source["payload"]["effectiveAtServerMs"],
            ordinary["payload"]["effectiveAtServerMs"],
        )

    def test_broadcast_projection_emit_failure_does_not_block_ack_or_observer(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        participant_sid = get_state().get_sid_for_client(
            "participant-1",
            user_name="alice",
        )
        real_emit = emo_ws.socketio.emit

        def fail_participant_projection(event, message, *args, **kwargs):
            if (
                kwargs.get("to") == participant_sid
                and message.get("action") == "broadcast.pause"
            ):
                raise RuntimeError("injected participant projection failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_participant_projection,
        ):
            controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.pause",
                    "requestId": "broadcast-pause-fanout-failure-1",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": start_ack["broadcastId"],
                        "baseControlVersion": 1,
                    },
                },
                namespace="/emo",
            )

        controller_messages = self.get_messages(controller)
        self.get_ack(
            controller_messages,
            "broadcast-pause-fanout-failure-1",
        )
        self._push(controller_messages, "broadcast.pause")
        self._push(self.get_messages(authority), "player.pause")
        self.assertFalse(
            any(
                message["action"] == "broadcast.pause"
                for message in self.get_messages(participant)
            )
        )
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)

    def test_broadcast_source_emit_failure_persists_failed_transaction(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        authority_sid = get_state().get_sid_for_client(
            "authority-1",
            user_name="alice",
        )
        real_emit = emo_ws.socketio.emit

        def fail_source_command(event, message, *args, **kwargs):
            if (
                kwargs.get("to") == authority_sid
                and message.get("action") == "player.pause"
            ):
                raise RuntimeError("injected source command failure")
            return real_emit(event, message, *args, **kwargs)

        with mock.patch.object(
            emo_ws.socketio,
            "emit",
            side_effect=fail_source_command,
        ):
            controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.pause",
                    "requestId": "broadcast-pause-source-failure-1",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": start_ack["broadcastId"],
                        "baseControlVersion": 1,
                    },
                },
                namespace="/emo",
            )

        error = self.get_error(
            self.get_messages(controller),
            "broadcast-pause-source-failure-1",
        )
        self.assertEqual(error["payload"]["code"], "internal_error")
        transaction = db.EmoPlaybackControlTransaction.get()
        self.assertEqual(transaction.status, "failed")
        self.assertEqual(transaction.error_code, "execution_unknown")
        persisted = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(persisted["snapshot"]["state"], "paused")
        self.assertFalse(
            any(
                message["action"] == "broadcast.pause"
                for message in self.get_messages(participant)
            )
        )

    def test_stale_broadcast_control_changes_no_context_or_revision(self):
        authority, _participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, controller):
            self.get_messages(client)
        before_context = getPlaybackContextState("context-broadcast-source")
        before_broadcast = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.seek",
                "requestId": "broadcast-seek-stale-r18-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "positionMs": 5000,
                    "baseControlVersion": 2,
                },
            },
            namespace="/emo",
        )
        error = self.get_error(
            self.get_messages(controller),
            "broadcast-seek-stale-r18-1",
        )
        self.assertEqual(error["payload"]["code"], "stale_version")
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before_context,
        )
        after_broadcast = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(
            after_broadcast["snapshot"],
            before_broadcast["snapshot"],
        )
        self.assertEqual(self.get_messages(authority), [])

    def test_source_queue_sync_derives_one_broadcast_queue_sync(self):
        authority, participant, controller = self.connect_broadcast_devices(
            source_context_state="paused",
        )
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        before = getPlaybackContextState("context-broadcast-source")
        sampled_at_ms = int(time.time() * 1000)

        self.sync_source_queue(
            authority,
            ["source-song-1", "source-song-2"],
            current_index=1,
            position_ms=100,
            sampled_at_ms=sampled_at_ms,
        )

        source_messages = self.get_messages(authority)
        self.get_ack(source_messages, "source-queue-sync-1")
        self.assertFalse(
            any(
                message["action"] == "broadcast.queue.sync"
                for message in source_messages
            )
        )
        ordinary = self._push(
            self.get_messages(participant),
            "broadcast.queue.sync",
        )
        observer = self._push(
            self.get_messages(controller),
            "broadcast.queue.sync",
        )
        context = getPlaybackContextState("context-broadcast-source")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(context["version"], before["version"] + 1)
        self.assertEqual(
            context["queueRevision"],
            before["queueRevision"] + 1,
        )
        self.assertEqual(
            context["controlVersion"],
            before["controlVersion"] + 1,
        )
        self.assertEqual(context["currentIndex"], 1)
        self.assertEqual(context["trackId"], "source-song-2")
        self.assertEqual(context["state"], "paused")
        self.assertEqual(ordinary["payload"]["state"], "playing")
        self.assertEqual(
            ordinary["payload"]["positionMs"],
            100 + ordinary["payload"]["effectiveAtServerMs"] - sampled_at_ms,
        )
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertEqual(persisted["revisions"][-1]["action"], "queue.sync")
        self.assertEqual(
            persisted["snapshot"]["sourceQueueRevision"],
            context["queueRevision"],
        )
        self.assertIn("deliveryId", ordinary["payload"])
        self.assertNotIn("deliveryId", observer["payload"])
        for field_name in ("effectiveAtServerMs", "serverTimeMs"):
            self.assertEqual(
                ordinary["payload"][field_name],
                observer["payload"][field_name],
            )
        self.assertEqual(
            persisted["snapshot"]["serverUpdatedAtMs"],
            ordinary["payload"]["effectiveAtServerMs"],
        )

    def test_source_queue_sync_preserves_reported_pause(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )
        self.update_source_playback(
            authority, 2, int(time.time() * 1000), state="paused",
        )
        self._push(self.get_messages(participant), "broadcast.pause")

        self.sync_source_queue(
            authority, ["source-song-1", "source-song-2"], current_index=1,
        )
        self.get_ack(self.get_messages(authority), "source-queue-sync-1")
        target = self._push(
            self.get_messages(participant), "broadcast.queue.sync",
        )["payload"]
        self.assertEqual(target["trackId"], "source-song-2")
        self.assertEqual(target["state"], "paused")
        self.assertEqual(target["positionMs"], 0)

    def _start_source_race(self):
        authority, participant, controller = self.connect_broadcast_devices()
        receipt = self.get_ack(
            self.start_strict_broadcast(controller, participants=["participant-1"]),
            "broadcast-start-1",
        )["payload"]
        for device in (authority, participant, controller):
            self.get_messages(device)
        return authority, participant, controller, receipt["broadcastId"]

    def _broadcast_events(self, client):
        return [
            message
            for message in self.get_messages(client)
            if message["action"].startswith("broadcast.")
        ]

    def _commit_while_source_request_waits(
        self, delayed_request, competing_request,
        discovery="findNonterminalBroadcastForContext",
    ):
        # Both requests run through the Socket.IO handlers. Hold only the first
        # result of discovery, before it enters the mutation critical section.
        read_broadcast = getattr(emo_ws, discovery)
        discovered = threading.Event()
        release = threading.Event()

        def hold_first_discovery(*args, **kwargs):
            result = read_broadcast(*args, **kwargs)
            if not discovered.is_set():
                discovered.set()
                self.assertTrue(release.wait(timeout=5))
            return result

        with mock.patch.object(
            emo_ws, discovery, hold_first_discovery
        ), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(delayed_request)
            try:
                self.assertTrue(discovered.wait(timeout=5))
                competing_request()
            finally:
                release.set()
            pending.result(timeout=5)

    def _broadcast_command(self, client, broadcast_id, action, **fields):
        client.emit(
            "message",
            {
                "type": "command",
                "action": action,
                "requestId": "race-" + action,
                "payload": {
                    "broadcastId": broadcast_id,
                    "playbackContextId": "context-broadcast-source",
                    **fields,
                },
            },
            namespace="/emo",
        )

    def test_pause_after_concurrent_progress_commits_next_revision_and_new_position(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        now_ms = int(time.time() * 1000)
        with mock.patch.object(emo_ws, "_server_time_ms", return_value=now_ms):
            self._commit_while_source_request_waits(
                lambda: self._broadcast_command(
                    controller, broadcast_id, "broadcast.pause", baseControlVersion=1,
                ),
                lambda: self.update_source_playback(authority, 2, now_ms, positionMs=5000),
                discovery="getPersistentBroadcastState",
            )
        messages = self.get_messages(controller)
        self.assertFalse([m["payload"] for m in messages if m["action"] == "system.error"])
        self.get_ack(messages, "race-broadcast.pause")
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.progress", "broadcast.pause"])
        progress, pause = (m["payload"] for m in events)
        self.assertEqual((progress["sourceControlVersion"], pause["sourceControlVersion"]), (1, 2))
        self.assertEqual(pause["broadcastRevision"], progress["broadcastRevision"] + 1)
        self.assertEqual(pause["positionMs"], 5250)
        source = self._push(self.get_messages(authority), "player.pause")["payload"]
        self.assertEqual(source["positionMs"], pause["positionMs"])
        self.assertEqual(db.EmoPlaybackControlTransaction.select().count(), 1)

    def test_concurrent_stop_cannot_be_revived_by_pause(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self._broadcast_command(
                controller, broadcast_id, "broadcast.pause", baseControlVersion=1,
            ),
            lambda: self._broadcast_command(authority, broadcast_id, "broadcast.stop"),
            discovery="getPersistentBroadcastState",
        )
        error = self.get_error(self.get_messages(controller), "race-broadcast.pause")
        self.assertEqual(error["payload"]["code"], "conflict")
        self.assertEqual([m["action"] for m in self._broadcast_events(participant)], ["broadcast.stop"])
        self.assertEqual(emo_ws.getPersistentBroadcastState(broadcast_id)["lifecycleState"], "stopped")
        self.assertFalse(db.EmoPlaybackControlTransaction.select().exists())

    def test_pause_after_source_advances_rejects_old_control_version(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self._broadcast_command(
                controller, broadcast_id, "broadcast.pause", baseControlVersion=1,
            ),
            lambda: self.sync_source_queue(
                authority, ["source-song-1", "source-song-2"], current_index=1,
            ),
            discovery="getPersistentBroadcastState",
        )
        error = self.get_error(self.get_messages(controller), "race-broadcast.pause")["payload"]
        self.assertEqual((error["code"], error["currentControlVersion"]), ("stale_version", 2))
        self.assertEqual([m["action"] for m in self._broadcast_events(participant)], ["broadcast.queue.sync"])
        self.assertFalse(db.EmoPlaybackControlTransaction.select().exists())

    def test_play_item_after_queue_replacement_rejects_old_queue_revision(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self._broadcast_command(
                controller, broadcast_id, "broadcast.playItem",
                baseControlVersion=1, baseQueueRevision=1, queueIndex=1,
            ),
            lambda: self.sync_source_queue(
                authority, ["source-song-1", "replacement"], current_index=0,
            ),
            discovery="getPersistentBroadcastState",
        )
        error = self.get_error(self.get_messages(controller), "race-broadcast.playItem")["payload"]
        self.assertEqual((error["code"], error["currentQueueRevision"]), ("stale_version", 2))
        self.assertEqual([m["action"] for m in self._broadcast_events(participant)], ["broadcast.queue.sync"])
        self.assertFalse(db.EmoPlaybackControlTransaction.select().exists())

    def test_queue_projection_after_concurrent_source_pause_uses_current_revision(self):
        authority, participant, _, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self.sync_source_queue(
                authority, ["source-song-1", "source-song-2"], current_index=1
            ),
            lambda: self.update_source_playback(
                authority, 2, int(time.time() * 1000), state="paused"
            ),
        )
        events = self._broadcast_events(participant)
        self.assertEqual(
            [m["action"] for m in events], ["broadcast.pause", "broadcast.queue.sync"]
        )
        self.get_ack(self.get_messages(authority), "source-queue-sync-1")
        pause, advance = (m["payload"] for m in events)
        self.assertEqual(pause["trackId"], "source-song-1")
        self.assertEqual(advance["trackId"], "source-song-2")
        self.assertEqual(advance["state"], "paused")
        self.assertEqual(advance["broadcastRevision"], pause["broadcastRevision"] + 1)
        current = getPlaybackContextState("context-broadcast-source")
        snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(current["currentIndex"], snapshot["currentIndex"])
        self.assertEqual(snapshot["sourceQueueRevision"], current["queueRevision"])
        self.assertEqual(snapshot["sourceControlVersion"], current["controlVersion"])

    def test_playback_projection_after_concurrent_source_pause_uses_current_state(self):
        authority, participant, _, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self.update_source_playback(authority, 3, int(time.time() * 1000)),
            lambda: self.update_source_playback(
                authority, 2, int(time.time() * 1000), state="paused"
            ),
        )
        events = self._broadcast_events(participant)
        self.assertEqual(
            [m["action"] for m in events], ["broadcast.pause", "broadcast.play"]
        )
        self.assertEqual(
            events[1]["payload"]["broadcastRevision"],
            events[0]["payload"]["broadcastRevision"] + 1,
        )
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]["state"],
            "playing",
        )
        device = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.assertEqual(device["clientSeq"], 3)

    def test_source_playback_does_not_revive_a_concurrently_stopped_broadcast(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self.update_source_playback(
                authority, 2, int(time.time() * 1000), state="paused"
            ),
            lambda: controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.stop",
                    "requestId": "competing-stop",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": broadcast_id,
                    },
                },
                namespace="/emo",
            ),
        )
        self.get_ack(self.get_messages(controller), "competing-stop")
        error = self.get_error(self.get_messages(authority), "source-update-2")[
            "payload"
        ]
        self.assertEqual(error["code"], "conflict")
        self.assertIs(error["retryable"], True)
        self.assertEqual(
            getDevicePlaybackState("context-broadcast-source", "authority-1")[
                "clientSeq"
            ],
            1,
        )
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.stop"])
        terminal = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(terminal["lifecycleState"], "stopped")
        self.assertEqual(
            terminal["broadcastRevision"], events[0]["payload"]["broadcastRevision"]
        )

    def test_queue_projection_still_rejects_a_concurrently_stale_base_control(self):
        authority, participant, _, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self.sync_source_queue(
                authority, ["source-song-1", "source-song-2"], current_index=1
            ),
            lambda: self.update_source_playback(
                authority,
                2,
                int(time.time() * 1000),
                origin="localUser",
                executionStatus="committed",
                intentId="interleaved-seek",
                epoch=1,
                observedControlVersion=1,
                queueIndex=0,
                positionMs=5000,
            ),
        )
        error = self.get_error(self.get_messages(authority), "source-queue-sync-1")[
            "payload"
        ]
        self.assertEqual(error["code"], "stale_version")
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.seek"])
        snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(snapshot["currentIndex"], 0)
        self.assertEqual(snapshot["sourceControlVersion"], 2)

    def test_queue_projection_still_rejects_a_concurrently_stale_base_queue(self):
        authority, participant, _, broadcast_id = self._start_source_race()
        old_queue = ["source-song-1", "source-song-2"]
        new_queue = old_queue + ["source-song-3"]
        self._commit_while_source_request_waits(
            lambda: self.sync_source_queue(
                authority, old_queue, current_index=1, request_id="losing-queue"
            ),
            lambda: self.sync_source_queue(
                authority, new_queue, current_index=0, request_id="winning-queue"
            ),
        )
        replies = self.get_messages(authority)
        self.get_ack(replies, "winning-queue")
        error = self.get_error(replies, "losing-queue")["payload"]
        self.assertEqual(error["code"], "stale_version")
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.queue.sync"])
        snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(snapshot["queueSongIds"], new_queue)
        self.assertEqual(snapshot["currentIndex"], 0)
        self.assertEqual(snapshot["sourceQueueRevision"], 2)
        self.assertEqual(snapshot["sourceControlVersion"], 1)

    def test_new_broadcast_rejects_a_pre_start_source_request_until_retried(self):
        authority, participant, controller = self.connect_broadcast_devices()
        self._commit_while_source_request_waits(
            lambda: self.update_source_playback(
                authority, 2, int(time.time() * 1000), state="paused"
            ),
            lambda: self.start_strict_broadcast(
                controller, participants=["participant-1"]
            ),
        )
        error = self.get_error(self.get_messages(authority), "source-update-2")[
            "payload"
        ]
        self.assertEqual(error["code"], "conflict")
        self.assertIs(error["retryable"], True)
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.start"])
        self.assertEqual(events[0]["payload"]["state"], "playing")
        device = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.assertEqual(device["clientSeq"], 1)

        self.update_source_playback(
            authority, 3, int(time.time() * 1000), state="paused"
        )
        pause = self._push(self.get_messages(participant), "broadcast.pause")["payload"]
        self.assertEqual(pause["broadcastId"], events[0]["payload"]["broadcastId"])
        self.assertEqual(
            pause["broadcastRevision"], events[0]["payload"]["broadcastRevision"] + 1
        )

    def test_pending_pause_keeps_older_passive_version_as_device_observation(self):
        authority, participant, controller, broadcast_id = self._start_source_race()
        self._commit_while_source_request_waits(
            lambda: self.update_source_playback(
                authority, 2, int(time.time() * 1000), appliedControlVersion=1
            ),
            lambda: controller.emit(
                "message",
                {
                    "type": "command",
                    "action": "broadcast.pause",
                    "requestId": "competing-pause",
                    "payload": {
                        "playbackContextId": "context-broadcast-source",
                        "broadcastId": broadcast_id,
                        "baseControlVersion": 1,
                    },
                },
                namespace="/emo",
            ),
        )
        self.get_ack(self.get_messages(controller), "competing-pause")
        events = self._broadcast_events(participant)
        self.assertEqual([m["action"] for m in events], ["broadcast.pause"])
        device = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.assertEqual(device["clientSeq"], 2)
        self.assertEqual(device["appliedControlVersion"], 1)
        self.assertEqual(device["state"], "playing")
        snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(snapshot["state"], "paused")
        self.assertEqual(
            snapshot["broadcastRevision"], events[0]["payload"]["broadcastRevision"]
        )
        self.assertEqual(snapshot["sourceControlVersion"], 2)

    def test_passive_observation_of_previous_track_keeps_current_broadcast(self):
        authority, participant, _, broadcast_id = self._start_source_race()
        self.sync_source_queue(
            authority, ["source-song-1", "source-song-2"], current_index=1
        )
        self.get_ack(self.get_messages(authority), "source-queue-sync-1")
        target = self._push(self.get_messages(participant), "broadcast.queue.sync")[
            "payload"
        ]
        self.assertEqual(target["trackId"], "source-song-2")
        self.update_source_playback(
            authority,
            2,
            int(time.time() * 1000),
            trackId="source-song-1",
            state="paused",
            appliedControlVersion=target["sourceControlVersion"],
        )
        device = getDevicePlaybackState("context-broadcast-source", "authority-1")
        self.assertEqual(device["clientSeq"], 2)
        self.assertEqual(device["trackId"], "source-song-1")
        self.assertEqual(device["state"], "paused")
        self.assertEqual(self._broadcast_events(participant), [])
        snapshot = emo_ws.getPersistentBroadcastState(broadcast_id)["snapshot"]
        self.assertEqual(snapshot["trackId"], "source-song-2")
        self.assertEqual(snapshot["broadcastRevision"], target["broadcastRevision"])
        self.assertEqual(snapshot["state"], target["state"])

    def test_source_queue_clear_atomically_terminals_with_pre_idle_snapshot(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        before_context = getPlaybackContextState("context-broadcast-source")
        before_broadcast = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )

        self.sync_source_queue(
            authority,
            [],
            position_ms=0,
            request_id="source-queue-clear-1",
        )

        source_messages = self.get_messages(authority)
        self.get_ack(source_messages, "source-queue-clear-1")
        source_stop = self._push(source_messages, "broadcast.stop")
        ordinary_messages = self.get_messages(participant)
        ordinary_stop = self._push(ordinary_messages, "broadcast.stop")
        observer_messages = self.get_messages(controller)
        observer_stop = self._push(observer_messages, "broadcast.stop")
        for messages in (source_messages, ordinary_messages, observer_messages):
            self.assertFalse(
                any(
                    message["action"] == "broadcast.queue.sync"
                    for message in messages
                )
            )
        self.assertNotIn("deliveryId", source_stop["payload"])
        self.assertIn("deliveryId", ordinary_stop["payload"])
        self.assertNotIn("deliveryId", observer_stop["payload"])
        for stop in (source_stop, ordinary_stop, observer_stop):
            self.assertNotIn("effectiveAtServerMs", stop["payload"])
            self.assertNotIn("serverTimeMs", stop["payload"])

        context = getPlaybackContextState("context-broadcast-source")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        terminal_snapshot = persisted["snapshot"]
        self.assertEqual(context["queueSongIds"], [])
        self.assertEqual(context["state"], "idle")
        self.assertEqual(context["version"], before_context["version"] + 1)
        self.assertEqual(
            context["queueRevision"],
            before_context["queueRevision"] + 1,
        )
        self.assertEqual(
            context["controlVersion"],
            before_context["controlVersion"] + 1,
        )
        self.assertEqual(terminal_snapshot["lifecycleState"], "stopped")
        self.assertEqual(terminal_snapshot["broadcastRevision"], 2)
        self.assertEqual(
            terminal_snapshot["queueSongIds"],
            before_broadcast["snapshot"]["queueSongIds"],
        )
        for field_name in (
            "sourceVersion",
            "sourceQueueRevision",
            "sourceControlVersion",
        ):
            self.assertEqual(
                terminal_snapshot[field_name],
                before_broadcast["snapshot"][field_name],
            )
        source_fences = db.EmoBroadcastFence.select().where(
            (db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"])
            & (db.EmoBroadcastFence.role == "source")
        )
        ordinary_fences = list(
            db.EmoBroadcastFence.select().where(
                (db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"])
                & (db.EmoBroadcastFence.role == "ordinary")
            )
        )
        participant_state = db.EmoBroadcastParticipant.get(
            db.EmoBroadcastParticipant.broadcast_id == start_ack["broadcastId"]
        )
        self.assertEqual(source_fences.count(), 0)
        self.assertTrue(ordinary_fences)
        self.assertEqual(
            {fence.phase for fence in ordinary_fences},
            {"restorePending"},
        )
        self.assertEqual(participant_state.restore_pending, 1)

    def test_same_track_drift_corrects_at_most_once_per_second(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        before_context = getPlaybackContextState("context-broadcast-source")
        base_ms = int(time.time() * 1000)

        with mock.patch.object(emo_ws, "_server_time_ms", return_value=base_ms):
            self.update_source_playback(
                authority,
                2,
                base_ms,
                positionMs=1100,
            )
        first = self._push(
            self.get_messages(participant),
            "broadcast.progress",
        )
        self._push(self.get_messages(controller), "broadcast.progress")
        self.get_messages(authority)
        self.assertEqual(first["payload"]["broadcastRevision"], 2)
        self.assertEqual(first["payload"]["positionMs"], 1350)

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=base_ms + 500,
        ):
            self.update_source_playback(
                authority,
                3,
                base_ms + 500,
                positionMs=5600,
            )
        self.get_messages(authority)
        self.assertFalse(
            any(
                message["action"] == "broadcast.progress"
                for message in self.get_messages(participant)
            )
        )
        self.assertFalse(
            any(
                message["action"] == "broadcast.progress"
                for message in self.get_messages(controller)
            )
        )
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])[
                "snapshot"
            ]["broadcastRevision"],
            2,
        )

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=base_ms + 1000,
        ):
            self.update_source_playback(
                authority,
                4,
                base_ms + 1000,
                positionMs=6100,
            )
        second = self._push(
            self.get_messages(participant),
            "broadcast.progress",
        )
        self._push(self.get_messages(controller), "broadcast.progress")
        self.assertEqual(second["payload"]["broadcastRevision"], 3)
        self.assertEqual(second["payload"]["positionMs"], 6350)
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before_context,
        )

    def test_continuous_progress_coalesces_only_mirror_deliveries(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start = self.start_strict_broadcast(controller, participants=["participant-1"])
        broadcast_id = self.get_ack(start, "broadcast-start-1")["payload"]["broadcastId"]
        delivery = self._push(self.get_messages(participant), "broadcast.start")["payload"]
        self.send_broadcast_feedback(participant, broadcast_id, delivery)
        self._push(self.get_messages(participant), "broadcast.feedback")
        before_context = getPlaybackContextState("context-broadcast-source")
        base_ms = int(time.time() * 1000)
        now_ms = base_ms
        delivered_at = []
        with mock.patch.object(
            emo_ws, "_server_time_ms", side_effect=lambda: now_ms
        ), mock.patch.object(
            emo_ws.strict_v2_safety, "_time_fn", side_effect=lambda: now_ms / 1000
        ):
            for second in range(65):
                now_ms = base_ms + second * 1000
                # Jitter within the stable band; the mirror still gets the latest sample.
                position_ms = 1100 + second * 1000 + (second % 5) * 20
                self.update_source_playback(
                    authority, second + 2, now_ms - 100, positionMs=position_ms
                )
                observed = getDevicePlaybackState("context-broadcast-source", "authority-1")
                self.assertEqual(
                    (observed["clientSeq"], observed["positionMs"]),
                    (second + 2, position_ms),
                )
                self.get_messages(authority)
                self.get_messages(controller)
                for message in self.get_messages(participant):
                    if message["action"] != "broadcast.progress":
                        continue
                    delivered_at.append(second)
                    delivery = message["payload"]
                    self.assertEqual(delivery["positionMs"], position_ms + 350)
                    self.send_broadcast_feedback(
                        participant,
                        broadcast_id,
                        delivery,
                        request_id=f"progress-feedback-{second}",
                        client_seq=len(delivered_at) + 1,
                    )
                    self._push(self.get_messages(participant), "broadcast.feedback")
            self.assertEqual(getPlaybackContextState("context-broadcast-source"), before_context)
            now_ms += 100
            self.update_source_playback(
                authority, 67, now_ms, state="paused", positionMs=position_ms
            )
            self._push(self.get_messages(participant), "broadcast.pause")

        self.assertEqual(delivered_at, list(range(0, 65, 3)))
        persisted = emo_ws.getPersistentBroadcastState(broadcast_id)
        self.assertEqual(
            [revision["action"] for revision in persisted["revisions"]],
            ["start"] + ["progress"] * len(delivered_at) + ["pause"],
        )
        self.assertEqual(
            db.EmoBroadcastFeedbackSettlement.select().where(
                db.EmoBroadcastFeedbackSettlement.broadcast_id == broadcast_id
            ).count(),
            len(delivered_at) + 1,
        )

    def test_last_track_natural_terminal_derives_one_broadcast_pause(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)

        self.sync_source_queue(
            authority,
            ["source-song-1", "source-song-2"],
            current_index=1,
            position_ms=500,
            request_id="natural-terminal-last-index",
        )
        for client in (authority, participant, controller):
            self.get_messages(client)
        before = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(before["currentIndex"], 1)
        self.assertEqual(before["trackId"], "source-song-2")
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])[
                "snapshot"
            ]["broadcastRevision"],
            2,
        )

        sampled_at_ms = int(time.time() * 1000)
        self.update_source_playback(
            authority,
            2,
            sampled_at_ms,
            state="stopped",
            trackId="source-song-2",
            positionMs=0,
        )
        source_messages = self.get_messages(authority)
        participant_messages = self.get_messages(participant)
        controller_messages = self.get_messages(controller)
        self.assertTrue(
            any(
                message["action"] == "playback.update"
                for message in source_messages
            )
        )
        participant_pause = self._push(participant_messages, "broadcast.pause")
        controller_pause = self._push(controller_messages, "broadcast.pause")
        for pause in (participant_pause, controller_pause):
            self.assertEqual(pause["payload"]["broadcastRevision"], 3)
            self.assertEqual(pause["payload"]["state"], "stopped")
            self.assertEqual(pause["payload"]["currentIndex"], 1)
            self.assertEqual(pause["payload"]["trackId"], "source-song-2")
            self.assertEqual(pause["payload"]["positionMs"], 0)

        after = getPlaybackContextState("context-broadcast-source")
        self.assertEqual(after["version"], before["version"] + 1)
        self.assertEqual(after["queueRevision"], before["queueRevision"])
        self.assertEqual(after["controlVersion"], before["controlVersion"])
        self.assertEqual(after["state"], "stopped")
        self.assertEqual(after["positionMs"], 0)

        self.update_source_playback(
            authority,
            2,
            sampled_at_ms,
            state="stopped",
            trackId="source-song-2",
            positionMs=0,
        )
        self.get_messages(authority)
        for client in (participant, controller):
            self.assertFalse(
                any(
                    message["action"] == "broadcast.pause"
                    for message in self.get_messages(client)
                )
            )

        self.update_source_playback(
            authority,
            3,
            sampled_at_ms + 1,
            state="stopped",
            trackId="source-song-2",
            positionMs=0,
        )
        self.get_messages(authority)
        for client in (participant, controller):
            self.assertFalse(
                any(
                    message["action"] == "broadcast.pause"
                    for message in self.get_messages(client)
                )
            )
        self.assertEqual(
            emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])[
                "snapshot"
            ]["broadcastRevision"],
            3,
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            after,
        )

    def test_source_updates_use_deterministic_broadcast_actions(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        base_ms = int(time.time() * 1000)

        with mock.patch.object(emo_ws, "_server_time_ms", return_value=base_ms):
            self.update_source_playback(
                authority,
                2,
                base_ms,
                origin="localUser",
                executionStatus="committed",
                intentId="source-local-seek-1",
                epoch=1,
                observedControlVersion=1,
                queueIndex=0,
                positionMs=5000,
            )
        self._push(self.get_messages(participant), "broadcast.seek")
        self._push(self.get_messages(controller), "broadcast.seek")
        self.get_messages(authority)

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=base_ms + 1000,
        ):
            self.update_source_playback(
                authority,
                3,
                base_ms + 1000,
                positionMs=6000,
                playbackRate=1.25,
            )
        self._push(self.get_messages(participant), "broadcast.state.sync")
        self._push(self.get_messages(controller), "broadcast.state.sync")
        self.get_messages(authority)

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=base_ms + 1100,
        ):
            self.update_source_playback(
                authority,
                4,
                base_ms + 1100,
                state="paused",
                positionMs=6100,
                playbackRate=1.25,
            )
        self._push(self.get_messages(participant), "broadcast.pause")
        self._push(self.get_messages(controller), "broadcast.pause")
        self.get_messages(authority)

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=base_ms + 1200,
        ):
            self.update_source_playback(
                authority,
                5,
                base_ms + 1200,
                state="stopped",
                positionMs=6100,
                playbackRate=1.25,
            )
        self._push(self.get_messages(participant), "broadcast.state.sync")
        self._push(self.get_messages(controller), "broadcast.state.sync")
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 5)
        self.assertEqual(
            [revision["action"] for revision in persisted["revisions"]],
            ["start", "seek", "state.sync", "pause", "state.sync"],
        )

    def test_equivalent_remote_commit_does_not_repeat_broadcast_revision(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        controller.emit(
            "message",
            {
                "type": "command",
                "action": "broadcast.pause",
                "requestId": "broadcast-pause-equivalent-1",
                "payload": {
                    "playbackContextId": "context-broadcast-source",
                    "broadcastId": start_ack["broadcastId"],
                    "baseControlVersion": 1,
                },
            },
            namespace="/emo",
        )
        self.get_ack(
            self.get_messages(controller),
            "broadcast-pause-equivalent-1",
        )
        source_command = self._push(
            self.get_messages(authority),
            "player.pause",
        )
        self._push(self.get_messages(participant), "broadcast.pause")
        for client in (authority, participant, controller):
            self.get_messages(client)
        sampled_at_ms = source_command["payload"]["effectiveAtServerMs"]

        with mock.patch.object(
            emo_ws,
            "_server_time_ms",
            return_value=sampled_at_ms,
        ):
            self.update_source_playback(
                authority,
                2,
                sampled_at_ms,
                origin="remoteCommand",
                executionStatus="committed",
                commandControlVersion=2,
                appliedControlVersion=2,
                state="paused",
                trackId="source-song-1",
                positionMs=source_command["payload"]["positionMs"],
            )

        transaction = db.EmoPlaybackControlTransaction.get(
            db.EmoPlaybackControlTransaction.command_control_version == 2
        )
        persisted = emo_ws.getPersistentBroadcastState(start_ack["broadcastId"])
        self.assertEqual(transaction.status, "committed")
        self.assertEqual(persisted["snapshot"]["broadcastRevision"], 2)
        self.assertFalse(
            any(
                message["action"].startswith("broadcast.")
                for message in self.get_messages(authority)
            )
        )
        self.assertEqual(self.get_messages(participant), [])
        self.assertEqual(self.get_messages(controller), [])

    def test_terminal_hook_failure_rolls_back_context_and_broadcast(self):
        authority, participant, controller = self.connect_broadcast_devices()
        start_ack = self.get_ack(
            self.start_strict_broadcast(
                controller,
                participants=["participant-1"],
            ),
            "broadcast-start-1",
        )["payload"]
        for client in (authority, participant, controller):
            self.get_messages(client)
        before_context = getPlaybackContextState("context-broadcast-source")
        before_broadcast = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        before_fences = db.EmoBroadcastFence.select().where(
            db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"]
        ).count()
        before_deliveries = db.EmoBroadcastDelivery.select().where(
            db.EmoBroadcastDelivery.broadcast_id == start_ack["broadcastId"]
        ).count()
        real_terminal = emo_ws.terminalBroadcastStateInTransaction

        def fail_after_terminal(*args, **kwargs):
            real_terminal(*args, **kwargs)
            raise RuntimeError("injected terminal transaction failure")

        with mock.patch.object(
            emo_ws,
            "terminalBroadcastStateInTransaction",
            side_effect=fail_after_terminal,
        ):
            self.sync_source_queue(
                authority,
                [],
                position_ms=0,
                request_id="source-queue-clear-failure-1",
            )

        error = self.get_error(
            self.get_messages(authority),
            "source-queue-clear-failure-1",
        )
        self.assertEqual(error["payload"]["code"], "internal_error")
        after_broadcast = emo_ws.getPersistentBroadcastState(
            start_ack["broadcastId"]
        )
        self.assertEqual(
            getPlaybackContextState("context-broadcast-source"),
            before_context,
        )
        self.assertEqual(after_broadcast["snapshot"], before_broadcast["snapshot"])
        self.assertEqual(
            db.EmoBroadcastFence.select().where(
                db.EmoBroadcastFence.broadcast_id == start_ack["broadcastId"]
            ).count(),
            before_fences,
        )
        self.assertEqual(
            db.EmoBroadcastDelivery.select().where(
                db.EmoBroadcastDelivery.broadcast_id == start_ack["broadcastId"]
            ).count(),
            before_deliveries,
        )
        self.assertEqual(self.get_messages(participant), [])
        self.assertEqual(self.get_messages(controller), [])


if __name__ == "__main__":
    unittest.main()
