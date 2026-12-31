import concurrent.futures
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from jsonschema import Draft202012Validator

from supysonic import db
from supysonic.db import release_database
from supysonic.emo import legacy_ws as emo_ws
from supysonic.emo.broadcast_store import (
  abandonBroadcastRecovery,
  broadcastRecoveryAbandonFingerprint,
  createBroadcastState,
  terminalBroadcastState,
)
from supysonic.emo.strict_v2_contract import validate_strict_output
from supysonic.emo.strict_v2_safety import strict_v2_safety
from supysonic.emo.protocol_metadata import (
  get_strict_v2_metadata,
  get_strict_v2_registration_descriptor,
)
from supysonic.emo.legacy_ws import (
  CAPABILITY_PLAYBACK_CONTEXT_V2,
  _build_message,
  init_socketio,
  socketio,
)
from supysonic.emo.ws_store import (
  getDevicePlaybackState,
  getPlaybackContextState,
)
from supysonic.emo.ws_state import get_state
from supysonic.managers.user import UserManager
from tests.base.legacy_emo import create_application

from tests.testbase import TestConfig, remove_test_database


STRICT_V2_CAPABILITIES = {
  "playbackContextV2": True,
  "playbackPrepare": False,
  "effectiveAtPlayback": False,
  "canPlay": True,
  "canPause": True,
  "canSeek": True,
  "canSetVolume": True,
  "supportsFollow": True,
  "supportsBroadcast": True,
  "remoteVolumeControl": True,
}


class EmoWebSocketTestCase(unittest.TestCase):
  def setUp(self):
    self.__db = tempfile.mkstemp()
    self.__dir = tempfile.mkdtemp()
    self.config = TestConfig(False, False)
    self.config.BASE["database_uri"] = "sqlite:///" + self.__db[1]
    self.config.WEBAPP["cache_dir"] = self.__dir
    self.config.WEBAPP["mount_emosonic"] = True
    self.config.WEBAPP["emo_strict_v2_core_enabled"] = True
    self.config.WEBAPP["emo_strict_v2_follow_enabled"] = True
    self.config.WEBAPP["emo_strict_v2_handoff_enabled"] = True
    self.config.WEBAPP["emo_strict_v2_broadcast_enabled"] = True

    self.strict_conformance_patcher = mock.patch(
      "supysonic.emo.strict_v2_readiness.get_code_conformance_readiness",
      return_value={
        "core": True,
        "follow": True,
        "handoff": True,
        "broadcast": True,
      },
    )
    self.strict_conformance_patcher.start()

    self.app = create_application(self.config)
    self.http_client = self.app.test_client()

    UserManager.add("alice", "Alic3", admin=True)
    UserManager.add("bob", "B0b")

    state = get_state()
    state._sessions.clear()
    state._client_to_sid.clear()
    state._clients.clear()
    state._follow_relationships.clear()
    state._pending_prepares.clear()
    state._playback_contexts.clear()
    state._device_playback_states.clear()
    state._handoffs.clear()
    state._handoff_request_index.clear()
    state.departure_offers.clear()
    state._playback_context_subscriptions.clear()

    self.clients = []

  def tearDown(self):
    for client in self.clients:
      client.disconnect(namespace="/emo")
    release_database()
    shutil.rmtree(self.__dir)
    os.close(self.__db[0])
    remove_test_database(self.__db[1])
    self.strict_conformance_patcher.stop()

  def connect_authenticated_client(self, user_name, password, request_id="auth-1"):
    client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
    self.clients.append(client)

    client.emit(
      "message",
      {
        "type": "auth",
        "action": "auth.login",
        "requestId": request_id,
        "payload": {"u": user_name, "p": password},
      },
      namespace="/emo",
    )
    auth_messages = self.get_messages(client)
    auth_ack = self.get_ack(auth_messages, request_id)
    self.assertEqual(auth_ack["payload"]["action"], "auth.login")
    return client

  def test_socketio_initialization_logs_strict_v2_static_metadata(self):
    metadata = {
      "protocolVersion": "2.12.0",
      "schemaHash": "a" * 64,
      "serverBuildCommit": "b" * 40,
    }

    with mock.patch.object(socketio, "init_app") as init_app:
      with mock.patch("supysonic.emo.legacy_ws.get_strict_v2_metadata", return_value=metadata):
        with self.assertLogs("supysonic.emo.legacy_ws", level="WARNING") as logs:
          init_socketio(self.app)

    init_app.assert_called_once_with(
      self.app,
      path="/emo/ws",
      cors_allowed_origins=None,
      max_http_buffer_size=256 * 1024,
      ping_interval=25,
      ping_timeout=20,
    )
    self.assertEqual(
      logs.output,
      [
        "WARNING:supysonic.emo.legacy_ws:"
        "emo event=strict_v2_registration_metadata "
        "protocol_version=2.12.0 "
        f"schema_hash={'a' * 64} "
        f"server_build_commit={'b' * 40}",
      ],
    )

  def test_socketio_startup_recovery_precedes_profile_restore_and_watchdog(self):
    events = []

    def record(name, result=None):
      def callback(*_args, **_kwargs):
        events.append(name)
        return result

      return callback

    self.app.config["WEBAPP"]["emo_strict_watchdog_sweep_in_tests"] = True
    with mock.patch.object(
      strict_v2_safety,
      "configure",
      side_effect=record("configure"),
    ), mock.patch.object(
      strict_v2_safety,
      "begin_startup_recovery",
      side_effect=record("gate-begin"),
    ), mock.patch.object(
      strict_v2_safety,
      "complete_startup_recovery",
      side_effect=record("gate-complete"),
    ), mock.patch.object(
      strict_v2_safety,
      "fail_startup_recovery",
      side_effect=record("gate-fail"),
    ), mock.patch.object(
      socketio,
      "init_app",
      side_effect=record("socketio-init"),
    ), mock.patch.object(
      emo_ws.strict_request_cache,
      "clear_all",
      side_effect=record("request-cache"),
    ), mock.patch.object(
      emo_ws,
      "_reset_control_watchdog_runtime",
      side_effect=record("watchdog-reset", 9),
    ), mock.patch.object(
      emo_ws,
      "recoverPendingPlaybackControlsForStartup",
      side_effect=record(
        "core-recovery",
        {"recoveredTransactions": [], "mutated": False},
      ),
    ), mock.patch.object(
      emo_ws.state,
      "restore_strict_playback_contexts",
      side_effect=record("context-restore"),
    ), mock.patch.object(
      emo_ws,
      "listPlaybackContexts",
      return_value=[],
    ), mock.patch.object(
      emo_ws,
      "recoverFollowSafetyLeasesForStartup",
      side_effect=record("follow-recovery", []),
    ), mock.patch.object(
      emo_ws,
      "failActivePlaybackHandoffsForRestart",
      side_effect=record("handoff-recovery", []),
    ), mock.patch.object(
      emo_ws,
      "recoverBroadcastsForRestart",
      side_effect=record("durable-broadcast-recovery", []),
    ), mock.patch.object(
      emo_ws,
      "_sweep_permanent_device_decommissions",
      side_effect=record("decommission-sweep", 0),
    ), mock.patch.object(
      emo_ws,
      "get_strict_v2_metadata",
      side_effect=record(
        "metadata",
        {
          "protocolVersion": "2.12.0",
          "schemaHash": "a" * 64,
          "serverBuildCommit": "b" * 40,
        },
      ),
    ), mock.patch.object(
      socketio,
      "start_background_task",
      side_effect=record("watchdog-start"),
    ):
      init_socketio(self.app)

    self.assertEqual(
      events,
      [
        "configure",
        "gate-begin",
        "socketio-init",
        "request-cache",
        "watchdog-reset",
        "core-recovery",
        "context-restore",
        "follow-recovery",
        "handoff-recovery",
        "durable-broadcast-recovery",
        "decommission-sweep",
        "metadata",
        "watchdog-start",
        "gate-complete",
      ],
    )

  def test_socketio_startup_recovery_failure_blocks_later_recovery_and_watchdog(self):
    strict_v2_safety.configure(self.app.config["WEBAPP"])
    try:
      with mock.patch.object(socketio, "init_app"), mock.patch.object(
        emo_ws,
        "recoverPendingPlaybackControlsForStartup",
        side_effect=RuntimeError("injected Core recovery failure"),
      ), mock.patch.object(
        emo_ws.state,
        "restore_strict_playback_contexts",
      ) as restore_contexts, mock.patch.object(
        emo_ws,
        "failActivePlaybackHandoffsForRestart",
      ) as recover_handoffs, mock.patch.object(
        emo_ws,
        "recoverBroadcastsForRestart",
      ) as recover_durable_broadcasts, mock.patch.object(
        socketio,
        "start_background_task",
      ) as start_watchdog:
        with self.assertRaisesRegex(
          RuntimeError,
          "injected Core recovery failure",
        ):
          init_socketio(self.app)

      self.assertEqual(strict_v2_safety.startup_recovery_state(), "failed")
      self.assertFalse(strict_v2_safety.accepts_connections())
      self.assertFalse(strict_v2_safety.begin_request())
      restore_contexts.assert_not_called()
      recover_handoffs.assert_not_called()
      recover_durable_broadcasts.assert_not_called()
      start_watchdog.assert_not_called()
    finally:
      strict_v2_safety.configure(self.app.config["WEBAPP"])

  def test_socketio_follow_recovery_failure_blocks_later_profile_recovery(self):
    strict_v2_safety.configure(self.app.config["WEBAPP"])
    try:
      with mock.patch.object(socketio, "init_app"), mock.patch.object(
        emo_ws,
        "recoverPendingPlaybackControlsForStartup",
        return_value={"recoveredTransactions": [], "mutated": False},
      ), mock.patch.object(
        emo_ws,
        "listPlaybackContexts",
        return_value=[],
      ), mock.patch.object(
        emo_ws.state,
        "restore_strict_playback_contexts",
      ) as restore_contexts, mock.patch.object(
        emo_ws,
        "recoverFollowSafetyLeasesForStartup",
        side_effect=RuntimeError("injected Follow recovery failure"),
      ), mock.patch.object(
        emo_ws,
        "failActivePlaybackHandoffsForRestart",
      ) as recover_handoffs, mock.patch.object(
        emo_ws,
        "recoverBroadcastsForRestart",
      ) as recover_durable_broadcasts, mock.patch.object(
        socketio,
        "start_background_task",
      ) as start_watchdog:
        with self.assertRaisesRegex(
          RuntimeError,
          "injected Follow recovery failure",
        ):
          init_socketio(self.app)

      restore_contexts.assert_called_once_with([])
      self.assertEqual(strict_v2_safety.startup_recovery_state(), "failed")
      self.assertFalse(strict_v2_safety.accepts_connections())
      self.assertFalse(strict_v2_safety.begin_request())
      recover_handoffs.assert_not_called()
      recover_durable_broadcasts.assert_not_called()
      start_watchdog.assert_not_called()
    finally:
      strict_v2_safety.configure(self.app.config["WEBAPP"])

  def register_device(self, client, request_id, payload):
    payload = dict(payload)
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, dict) and capabilities.get(CAPABILITY_PLAYBACK_CONTEXT_V2) is True:
      strict_capabilities = dict(STRICT_V2_CAPABILITIES)
      strict_capabilities.update(capabilities)
      payload["capabilities"] = strict_capabilities
      payload.setdefault("protocolVersion", "2.12.0")
      payload.setdefault("deviceName", payload.get("clientId"))
      payload.setdefault("roles", ["player"])
    client.emit(
      "message",
      {
        "type": "device",
        "action": "device.register",
        "requestId": request_id,
        "payload": payload,
      },
      namespace="/emo",
    )
    return self.get_messages(client)

  def connect_device(self, user_name, password, client_id, session_id, roles, capabilities=None):
    client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
    self.clients.append(client)

    client.emit(
      "message",
      {
        "type": "auth",
        "action": "auth.login",
        "requestId": f"auth-{client_id}",
        "payload": {"u": user_name, "p": password},
      },
      namespace="/emo",
    )
    auth_messages = client.get_received("/emo")
    self.assertTrue(any(item["name"] == "message" for item in auth_messages))

    register_payload = {
      "clientId": client_id,
      "protocolVersion": "2.12.0",
      "deviceName": client_id,
      "deviceSessionId": session_id,
      "roles": roles,
      "capabilities": {**STRICT_V2_CAPABILITIES, **(capabilities or {})},
    }

    client.emit(
      "message",
      {
        "type": "device",
        "action": "device.register",
        "requestId": f"register-{client_id}",
        "payload": register_payload,
      },
      namespace="/emo",
    )
    client.get_received("/emo")
    if register_payload["capabilities"].get(CAPABILITY_PLAYBACK_CONTEXT_V2) is True:
      for index in range(3):
        client.emit(
          "message",
          {
            "type": "system",
            "action": "system.ping",
            "requestId": f"clock-{client_id}-{index}",
            "payload": {},
          },
          namespace="/emo",
        )
        client.get_received("/emo")
    return client

  def get_messages(self, client):
    events = client.get_received("/emo")
    messages = []
    for item in events:
      if item["name"] != "message":
        continue

      args = item.get("args")
      if isinstance(args, list):
        message = args[0]
      else:
        message = args
      payload = message.get("payload") if isinstance(message, dict) else None
      if "connectionNonce" in message or (
        message.get("action") == "system.ack"
        and isinstance(payload, dict)
        and "strictV2" in payload
      ):
        validate_strict_output(message)
      messages.append(message)
    return messages

  def get_ack(self, messages, request_id):
    return next(
      message
      for message in messages
      if message["action"] == "system.ack" and message["requestId"] == request_id
    )

  def get_error(self, messages, request_id):
    return next(
      message
      for message in messages
      if message["action"] == "system.error" and message["requestId"] == request_id
    )

  def get_direct_response(self, messages, action, request_id):
    return next(
      message
      for message in messages
      if message["action"] == action and message.get("requestId") == request_id
    )

  def ensure_playback_context(
    self,
    client,
    request_id,
    playback_context_id="playback:alice:main",
    device_session_id="root:phone",
    queue_song_ids=None,
    current_index=0,
    position_ms=0,
    state="stopped",
  ):
    queue_song_ids = ["song-1"] if queue_song_ids is None else list(queue_song_ids)
    payload = {
      "deviceSessionId": device_session_id,
      "queueSongIds": queue_song_ids,
      "positionMs": position_ms,
      "state": state,
    }
    if queue_song_ids:
      payload["currentIndex"] = current_index
    with mock.patch(
      "supysonic.emo.ws_store._new_playback_context_id",
      return_value=playback_context_id,
    ):
      client.emit(
        "message",
        {
          "type": "command",
          "action": "playback.context.ensure",
          "requestId": request_id,
          "payload": payload,
        },
        namespace="/emo",
      )
    return self.get_direct_response(
      self.get_messages(client),
      "playback.context.ensure",
      request_id,
    )

  def report_strict_playback_context(
    self,
    client,
    request_id,
    playback_context_id,
    device_session_id,
    state=None,
    position_ms=None,
    playback_rate=1.0,
    client_seq=1,
    sampled_at_server_ms=None,
  ):
    playback_context = getPlaybackContextState(playback_context_id)
    self.assertIsNotNone(playback_context)
    state = playback_context["state"] if state is None else state
    position_ms = (
      playback_context["positionMs"] if position_ms is None else position_ms
    )
    sampled_at_server_ms = (
      emo_ws._server_time_ms()
      if sampled_at_server_ms is None
      else sampled_at_server_ms
    )
    payload = {
      "playbackContextId": playback_context_id,
      "deviceSessionId": device_session_id,
      "origin": "passive",
      "appliedControlVersion": playback_context["controlVersion"],
      "state": state,
      "positionMs": position_ms,
      "positionSampledAtServerMs": sampled_at_server_ms,
      "playbackRate": playback_rate,
      "clientSeq": client_seq,
    }
    if playback_context.get("trackId") is not None:
      payload["trackId"] = playback_context["trackId"]
    client.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": request_id,
        "payload": payload,
      },
      namespace="/emo",
    )
    return self.get_messages(client)

  def test_build_message_stamps_server_time_without_mutating_payload(self):
    payload = {"serverUpdatedAtMs": 1000, "positionMs": 10}

    message = _build_message("state", "playback.update", payload)

    self.assertIn("serverTimeMs", message["payload"])
    self.assertGreaterEqual(message["payload"]["serverTimeMs"], payload["serverUpdatedAtMs"])
    self.assertNotIn("serverTimeMs", payload)

  def _create_decommission_tombstone(
    self,
    client_id="decommissioned-player",
    device_session_id="device:decommissioned-player",
  ):
    return db.EmoPermanentDeviceDecommission.create(
      user_name="alice",
      client_id=client_id,
      device_session_id=device_session_id,
      broadcast_id="broadcast-decommissioned",
      abandon_request_fingerprint="f" * 64,
      decommissioned_at_ms=1000,
    )

  def _prepare_recovery_abandon(
    self,
    broadcast_id="broadcast-recovery-abandon",
    client_id="participant-1",
    device_session_id="device:participant-1",
  ):
    snapshot = {
      "broadcastId": broadcast_id,
      "userName": "alice",
      "playbackContextId": "context-source",
      "intentId": "intent-%s" % broadcast_id,
      "ownerClientId": "controller-1",
      "authorityClientId": "source-1",
      "authorityDeviceSessionId": "device:source-1",
      "lifecycleState": "active",
      "broadcastRevision": 1,
      "queueSongIds": ["song-1", "song-2"],
      "currentIndex": 0,
      "trackId": "song-1",
      "positionMs": 1200,
      "state": "playing",
      "playbackRate": 1.0,
      "sourceVersion": 2,
      "sourceQueueRevision": 2,
      "sourceControlVersion": 2,
      "sourceEpoch": 1,
      "serverUpdatedAtMs": 10000,
      "participants": [client_id],
    }
    participant = {
      "clientId": client_id,
      "deviceSessionId": device_session_id,
      "suspendedPlaybackContextId": "context-%s" % client_id,
      "suspendedEpoch": 3,
      "suspendedVersion": 7,
      "suspendedQueueRevision": 5,
      "suspendedControlVersion": 6,
      "suspendedAppliedControlVersion": 6,
    }
    delivery = {
      "deliveryId": "delivery-%s" % broadcast_id,
      "clientId": client_id,
      "deviceSessionId": device_session_id,
      "action": "start",
      "effectiveAtServerMs": 10300,
      "serverTimeMs": 10000,
      "deliveryPositionMs": 1500,
      "feedbackDeadlineAtServerMs": 18300,
      "payload": {
        "broadcastId": broadcast_id,
        "broadcastRevision": 1,
        "deliveryId": "delivery-%s" % broadcast_id,
        "currentIndex": 0,
        "trackId": "song-1",
        "state": "playing",
        "positionMs": 1500,
        "playbackRate": 1.0,
      },
      "connectionNonce": "nonce-%s" % broadcast_id,
      "createdAtMs": 10000,
    }
    createBroadcastState(
      snapshot,
      [participant],
      "fingerprint-%s" % broadcast_id,
      {"broadcastId": broadcast_id, "accepted": True},
      initial_deliveries=[delivery],
    )
    terminal = dict(snapshot)
    terminal.update(
      {
        "lifecycleState": "stopped",
        "broadcastRevision": 2,
        "serverUpdatedAtMs": 20000,
      }
    )
    terminal_delivery = dict(delivery)
    terminal_delivery.update(
      {
        "deliveryId": "terminal-%s" % broadcast_id,
        "action": "stop",
        "effectiveAtServerMs": 20300,
        "serverTimeMs": 20000,
        "createdAtMs": 20000,
      }
    )
    terminal_delivery["payload"] = dict(delivery["payload"])
    terminal_delivery["payload"].update(
      {
        "broadcastRevision": 2,
        "deliveryId": "terminal-%s" % broadcast_id,
        "state": "stopped",
      }
    )
    terminalBroadcastState(
      broadcast_id,
      terminal,
      {"stopped": True},
      [terminal_delivery],
      expected_broadcast_revision=1,
      terminal_at_ms=20000,
    )
    return broadcastRecoveryAbandonFingerprint(
      "alice",
      client_id,
      device_session_id,
      broadcast_id,
    )

  def test_decommissioned_pair_is_rejected_before_registration_state(self):
    self._create_decommission_tombstone()
    client = self.connect_authenticated_client(
      "alice",
      "Alic3",
      "auth-decommissioned-player",
    )

    messages = self.register_device(
      client,
      "register-decommissioned-player",
      {
        "clientId": "decommissioned-player",
        "deviceSessionId": "device:decommissioned-player",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )

    error = self.get_error(messages, "register-decommissioned-player")
    self.assertEqual(error["payload"]["code"], "forbidden")
    self.assertIsNone(
      get_state().get_client(
        "decommissioned-player",
        user_name="alice",
      )
    )
    self.assertIsNone(
      get_state().get_sid_for_client(
        "decommissioned-player",
        user_name="alice",
      )
    )

    replacement_messages = self.register_device(
      client,
      "register-decommissioned-replacement",
      {
        "clientId": "decommissioned-player",
        "deviceSessionId": "device:replacement",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )
    self.assertIsNotNone(
      self.get_ack(replacement_messages, "register-decommissioned-replacement")
    )

    other_user = self.connect_authenticated_client(
      "bob",
      "B0b",
      "auth-decommissioned-other-user",
    )
    other_user_messages = self.register_device(
      other_user,
      "register-decommissioned-other-user",
      {
        "clientId": "decommissioned-player",
        "deviceSessionId": "device:decommissioned-player",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )
    self.assertIsNotNone(
      self.get_ack(other_user_messages, "register-decommissioned-other-user")
    )

  def test_production_abandon_revokes_online_generation_and_blocks_reconnect(self):
    client = self.connect_device(
      "alice",
      "Alic3",
      "abandon-online",
      "device:abandon-online",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(client)
    fingerprint = self._prepare_recovery_abandon(
      broadcast_id="broadcast-production-abandon",
      client_id="abandon-online",
      device_session_id="device:abandon-online",
    )

    with self.app.app_context():
      outcome = emo_ws.abandonBroadcastRecoveryAndDecommission(
        "alice",
        "abandon-online",
        "device:abandon-online",
        "broadcast-production-abandon",
        request_fingerprint=fingerprint,
        abandoned_at_ms=21000,
      )

    self.assertTrue(outcome["abandoned"])
    self.assertTrue(outcome["onlineRevoked"])
    self.assertFalse(client.is_connected(namespace="/emo"))
    self.clients.remove(client)
    self.assertIsNone(
      get_state().get_sid_for_client("abandon-online", user_name="alice")
    )

    reconnect = self.connect_authenticated_client(
      "alice",
      "Alic3",
      "auth-abandon-reconnect",
    )
    messages = self.register_device(
      reconnect,
      "register-abandon-reconnect",
      {
        "clientId": "abandon-online",
        "deviceSessionId": "device:abandon-online",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )
    error = self.get_error(messages, "register-abandon-reconnect")
    self.assertEqual(error["payload"]["code"], "forbidden")
    self.assertIsNone(
      get_state().get_client("abandon-online", user_name="alice")
    )

  def test_register_waits_for_concurrent_decommission_before_mapping_swap(self):
    client = self.connect_device(
      "alice",
      "Alic3",
      "concurrent-register",
      "device:concurrent-register",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(client)
    fingerprint = self._prepare_recovery_abandon(
      broadcast_id="broadcast-concurrent-register",
      client_id="concurrent-register",
      device_session_id="device:concurrent-register",
    )
    replacement = self.connect_authenticated_client(
      "alice",
      "Alic3",
      "auth-concurrent-register",
    )

    decommission_started = threading.Event()
    registration_started = threading.Event()
    release_decommission = threading.Event()
    original_abandon = emo_ws.abandonBroadcastRecovery
    original_prepare = emo_ws._prepare_device_registration

    def blocking_abandon(*args, **kwargs):
      decommission_started.set()
      if not release_decommission.wait(5):
        raise AssertionError("decommission did not receive its release")
      return original_abandon(*args, **kwargs)

    def record_registration_start(*args, **kwargs):
      registration_started.set()
      return original_prepare(*args, **kwargs)

    def run_decommission():
      with self.app.app_context():
        return emo_ws.abandonBroadcastRecoveryAndDecommission(
          "alice",
          "concurrent-register",
          "device:concurrent-register",
          "broadcast-concurrent-register",
          request_fingerprint=fingerprint,
          abandoned_at_ms=24000,
        )

    with mock.patch.object(
      emo_ws,
      "abandonBroadcastRecovery",
      side_effect=blocking_abandon,
    ), mock.patch.object(
      emo_ws,
      "_prepare_device_registration",
      side_effect=record_registration_start,
    ):
      with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        decommission_future = executor.submit(run_decommission)
        self.assertTrue(decommission_started.wait(5))
        registration_future = executor.submit(
          self.register_device,
          replacement,
          "register-concurrent-register",
          {
            "clientId": "concurrent-register",
            "deviceSessionId": "device:concurrent-register",
            "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
          },
        )
        self.assertTrue(registration_started.wait(5))
        self.assertFalse(registration_future.done())
        release_decommission.set()
        outcome = decommission_future.result(timeout=5)
        registration_messages = registration_future.result(timeout=5)

    self.assertTrue(outcome["abandoned"])
    self.assertTrue(outcome["onlineRevoked"])
    error = self.get_error(registration_messages, "register-concurrent-register")
    self.assertEqual(error["payload"]["code"], "forbidden")
    self.assertIsNone(
      get_state().get_sid_for_client(
        "concurrent-register",
        user_name="alice",
      )
    )
    self.clients.remove(client)

  def test_register_first_then_decommission_revokes_replacement_generation_once(self):
    client = self.connect_device(
      "alice",
      "Alic3",
      "register-first",
      "device:register-first",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(client)
    fingerprint = self._prepare_recovery_abandon(
      broadcast_id="broadcast-register-first",
      client_id="register-first",
      device_session_id="device:register-first",
    )
    replacement = self.connect_authenticated_client(
      "alice",
      "Alic3",
      "auth-register-first",
    )

    registration_swapped = threading.Event()
    release_registration = threading.Event()
    decommission_call_started = threading.Event()
    original_register = emo_ws._register_device

    def blocking_register(*args, **kwargs):
      result = original_register(*args, **kwargs)
      registration_swapped.set()
      if not release_registration.wait(5):
        raise AssertionError("registration did not receive its release")
      return result

    def run_decommission():
      decommission_call_started.set()
      with self.app.app_context():
        return emo_ws.abandonBroadcastRecoveryAndDecommission(
          "alice",
          "register-first",
          "device:register-first",
          "broadcast-register-first",
          request_fingerprint=fingerprint,
          abandoned_at_ms=25000,
        )

    with mock.patch.object(
      emo_ws,
      "_register_device",
      side_effect=blocking_register,
    ), mock.patch.object(
      emo_ws,
      "_emit_strict_broadcast_participant_registration",
      return_value=None,
    ):
      with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        registration_future = executor.submit(
          self.register_device,
          replacement,
          "register-register-first",
          {
            "clientId": "register-first",
            "deviceSessionId": "device:register-first",
            "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
          },
        )
        self.assertTrue(registration_swapped.wait(5))
        decommission_future = executor.submit(run_decommission)
        self.assertTrue(decommission_call_started.wait(5))
        self.assertFalse(decommission_future.done())
        self.assertIsNone(
          db.EmoPermanentDeviceDecommission.select().first()
        )
        release_registration.set()
        registration_messages = registration_future.result(timeout=5)
        outcome = decommission_future.result(timeout=5)

    self.assertIsNotNone(
      self.get_ack(registration_messages, "register-register-first")
    )
    self.assertTrue(outcome["abandoned"])
    self.assertTrue(outcome["onlineRevoked"])
    self.assertIsNone(
      get_state().get_sid_for_client("register-first", user_name="alice")
    )
    self.clients.remove(client)
    self.clients.remove(replacement)

  def test_restart_sweep_revokes_persisted_decommission_and_blocks_reconnect(self):
    client = self.connect_device(
      "alice",
      "Alic3",
      "restart-decommissioned",
      "device:restart-decommissioned",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(client)
    fingerprint = self._prepare_recovery_abandon(
      broadcast_id="broadcast-restart-decommission",
      client_id="restart-decommissioned",
      device_session_id="device:restart-decommissioned",
    )

    # Simulate a crash after the durable abandon commit and before live revoke.
    abandonBroadcastRecovery(
      "alice",
      "restart-decommissioned",
      "device:restart-decommissioned",
      "broadcast-restart-decommission",
      request_fingerprint=fingerprint,
      abandoned_at_ms=22000,
    )
    self.assertIsNotNone(
      get_state().get_sid_for_client(
        "restart-decommissioned",
        user_name="alice",
      )
    )

    with self.app.app_context():
      init_socketio(self.app)

    client.disconnect(namespace="/emo")
    self.clients.remove(client)
    self.assertIsNone(
      get_state().get_sid_for_client(
        "restart-decommissioned",
        user_name="alice",
      )
    )
    reconnect = self.connect_authenticated_client(
      "alice",
      "Alic3",
      "auth-restart-decommissioned",
    )
    messages = self.register_device(
      reconnect,
      "register-restart-decommissioned",
      {
        "clientId": "restart-decommissioned",
        "deviceSessionId": "device:restart-decommissioned",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )
    error = self.get_error(messages, "register-restart-decommissioned")
    self.assertEqual(error["payload"]["code"], "forbidden")

  def test_repeated_production_abandon_is_idempotent_under_concurrency(self):
    fingerprint = self._prepare_recovery_abandon(
      broadcast_id="broadcast-concurrent-abandon",
      client_id="concurrent-abandon",
      device_session_id="device:concurrent-abandon",
    )

    def abandon():
      return emo_ws.abandonBroadcastRecoveryAndDecommission(
        "alice",
        "concurrent-abandon",
        "device:concurrent-abandon",
        "broadcast-concurrent-abandon",
        request_fingerprint=fingerprint,
        abandoned_at_ms=23000,
      )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
      outcomes = list(executor.map(lambda _index: abandon(), (1, 2)))

    self.assertEqual(outcomes[0], outcomes[1])
    self.assertEqual(
      db.EmoBroadcastRecoveryAbandon.select().count(),
      1,
    )
    self.assertEqual(
      db.EmoPermanentDeviceDecommission.select().count(),
      1,
    )

  def test_persisted_decommission_sweep_revokes_live_exact_generation(self):
    client = self.connect_device(
      "alice",
      "Alic3",
      "decommissioned-live",
      "device:decommissioned-live",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(client)
    self._create_decommission_tombstone(
      "decommissioned-live",
      "device:decommissioned-live",
    )

    with self.app.app_context():
      revoked = emo_ws._sweep_permanent_device_decommissions()

    self.assertEqual(revoked, 1)
    self.assertIsNone(
      get_state().get_client("decommissioned-live", user_name="alice")
    )
    self.assertIsNone(
      get_state().get_sid_for_client("decommissioned-live", user_name="alice")
    )
    self.assertFalse(client.is_connected(namespace="/emo"))
    self.clients.remove(client)

  def test_v2_device_register_requires_device_session_id(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2")

    messages = self.register_device(
      client,
      "register-player-v2",
      {
        "clientId": "player-v2",
        "protocolVersion": "2.12.0",
        "deviceName": "V2 Player",
        "roles": ["player"],
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )

    error = self.get_error(messages, "register-player-v2")
    self.assertEqual(error["payload"]["code"], "bad_request")

  def test_v2_device_register_rejects_session_id(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2")

    messages = self.register_device(
      client,
      "register-player-v2",
      {
        "clientId": "player-v2",
        "protocolVersion": "2.12.0",
        "deviceName": "V2 Player",
        "roles": ["player"],
        "deviceSessionId": "device:player-v2",
        "sessionId": "legacy-room",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )

    error = self.get_error(messages, "register-player-v2")
    self.assertEqual(error["payload"]["code"], "bad_request")

  def test_v2_device_register_does_not_return_session_id(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2")

    messages = self.register_device(
      client,
      "register-player-v2",
      {
        "clientId": "player-v2",
        "protocolVersion": "2.12.0",
        "deviceName": "V2 Player",
        "roles": ["player"],
        "deviceSessionId": "device:player-v2",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )

    ack = self.get_ack(messages, "register-player-v2")
    self.assertEqual(ack["payload"]["deviceSessionId"], "device:player-v2")
    self.assertNotIn("client", ack["payload"])
    self.assertNotIn("sessionId", ack["payload"])
    self.assertEqual(len(ack["payload"]["negotiatedCapabilities"]), 10)

  def test_v2_device_register_returns_strict_v2_metadata(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2")
    commit = "a" * 40
    descriptor = get_strict_v2_registration_descriptor()
    validator = Draft202012Validator(descriptor["schema"])
    request = {
      "type": "device",
      "action": "device.register",
      "requestId": "register-player-v2",
      "payload": {
        "clientId": "player-v2",
        "protocolVersion": "2.12.0",
        "deviceName": "V2 Player",
        "roles": ["player"],
        "deviceSessionId": "device:player-v2",
        "capabilities": dict(STRICT_V2_CAPABILITIES),
      },
    }
    self.assertTrue(
      validator.is_valid(request),
      list(validator.iter_errors(request)),
    )

    with mock.patch.dict(
      os.environ,
      {"EMO_SERVER_BUILD_COMMIT": commit},
      clear=False,
    ):
      client.emit(
        "message",
        request,
        namespace="/emo",
      )
      messages = self.get_messages(client)
      expected_metadata = get_strict_v2_metadata()

    ack = self.get_ack(messages, "register-player-v2")
    strict_v2 = ack["payload"]["strictV2"]
    self.assertEqual(ack["payload"]["action"], "device.register")
    self.assertEqual(ack["payload"]["clientId"], "player-v2")
    self.assertEqual(ack["payload"]["deviceSessionId"], "device:player-v2")
    self.assertEqual(
      {
        "protocolVersion": strict_v2["protocolVersion"],
        "schemaHash": strict_v2["schemaHash"],
        "serverBuildCommit": strict_v2["serverBuildCommit"],
      },
      expected_metadata,
    )
    self.assertEqual(strict_v2["serverBuildCommit"], commit)
    self.assertRegex(strict_v2["schemaHash"], r"^[0-9a-f]{64}$")
    self.assertEqual(strict_v2["protocolVersion"], "2.12.0")
    self.assertIsInstance(strict_v2["connectionNonce"], str)
    self.assertTrue(strict_v2["connectionNonce"])
    self.assertEqual(strict_v2["connectionEpoch"], 1)
    self.assertTrue(
      validator.is_valid(ack),
      list(validator.iter_errors(ack)),
    )

  def test_strict_replies_echo_action_and_include_connection_provenance(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-strict-replies")
    registration_messages = self.register_device(
      client,
      "register-strict-replies",
      {
        "clientId": "strict-replies",
        "deviceSessionId": "device:strict-replies",
        "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
      },
    )
    self.assertEqual(
      [message["action"] for message in registration_messages],
      ["system.ack"],
    )
    registration = self.get_ack(
      registration_messages,
      "register-strict-replies",
    )
    strict_v2 = registration["payload"]["strictV2"]

    client.emit(
      "message",
      {
        "type": "system",
        "action": "system.ping",
        "requestId": "strict-ping-1",
        "payload": {},
      },
      namespace="/emo",
    )
    pong = next(
      message
      for message in self.get_messages(client)
      if message["action"] == "system.pong"
    )
    self.assertEqual(pong["connectionNonce"], strict_v2["connectionNonce"])
    self.assertEqual(pong["connectionEpoch"], strict_v2["connectionEpoch"])

    client.emit(
      "message",
      {
        "type": "state",
        "action": "device.list",
        "requestId": "strict-device-list-1",
        "payload": {},
      },
      namespace="/emo",
    )
    device_list = next(
      message
      for message in self.get_messages(client)
      if message["action"] == "device.list"
    )
    self.assertEqual(device_list["requestId"], "strict-device-list-1")
    self.assertEqual(device_list["connectionNonce"], strict_v2["connectionNonce"])
    self.assertEqual(device_list["connectionEpoch"], strict_v2["connectionEpoch"])

    error = self.get_error(
      self.register_device(
        client,
        "invalid-strict-register-1",
        {
          "clientId": "strict-replies",
          "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        },
      ),
      "invalid-strict-register-1",
    )
    self.assertEqual(error["payload"]["action"], "device.register")
    self.assertEqual(error["connectionNonce"], strict_v2["connectionNonce"])
    self.assertEqual(error["connectionEpoch"], strict_v2["connectionEpoch"])
    descriptor = get_strict_v2_registration_descriptor()
    validator = Draft202012Validator(descriptor["schema"])
    self.assertTrue(
      validator.is_valid(error),
      list(validator.iter_errors(error)),
    )

  def test_strict_registration_rejects_incomplete_roles_and_capabilities(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-invalid-strict-register")
    incomplete_capabilities = dict(STRICT_V2_CAPABILITIES)
    del incomplete_capabilities["supportsBroadcast"]

    client.emit(
      "message",
      {
        "type": "device",
        "action": "device.register",
        "requestId": "invalid-strict-capabilities-1",
        "payload": {
          "clientId": "invalid-strict-capabilities",
          "deviceSessionId": "device:invalid-strict-capabilities",
          "protocolVersion": "2.12.0",
          "deviceName": "Invalid strict client",
          "roles": ["player", "controller"],
          "capabilities": incomplete_capabilities,
        },
      },
      namespace="/emo",
    )
    capability_error = self.get_error(
      self.get_messages(client),
      "invalid-strict-capabilities-1",
    )
    self.assertEqual(capability_error["payload"]["action"], "device.register")
    self.assertEqual(capability_error["payload"]["code"], "bad_request")

    client.emit(
      "message",
      {
        "type": "device",
        "action": "device.register",
        "requestId": "invalid-strict-roles-1",
        "payload": {
          "clientId": "invalid-strict-roles",
          "deviceSessionId": "device:invalid-strict-roles",
          "protocolVersion": "2.12.0",
          "deviceName": "Invalid strict client",
          "roles": ["player", "player"],
          "capabilities": STRICT_V2_CAPABILITIES,
        },
      },
      namespace="/emo",
    )
    roles_error = self.get_error(self.get_messages(client), "invalid-strict-roles-1")
    self.assertEqual(roles_error["payload"]["action"], "device.register")
    self.assertEqual(roles_error["payload"]["code"], "bad_request")

  def test_strict_playback_update_broadcasts_feedback_and_context_status(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    observer = self.connect_device(
      "alice",
      "Alic3",
      "observer-1",
      "root:observer",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(observer)
    self.ensure_playback_context(phone, "context-create-feedback-1")
    self.get_messages(phone)
    self.get_messages(observer)

    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.subscribe",
        "requestId": "context-subscribe-feedback-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    self.get_messages(observer)

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "playback-feedback-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 1200,
          "positionSampledAtServerMs": 1,
          "playbackRate": 1.0,
          "clientSeq": 7,
        },
      },
      namespace="/emo",
    )
    phone_messages = self.get_messages(phone)
    observer_messages = self.get_messages(observer)
    confirmation = next(
      message
      for message in phone_messages
      if message["action"] == "playback.update"
    )
    feedback = next(
      message
      for message in observer_messages
      if message["action"] == "playback.update"
    )
    self.assertNotIn("requestId", confirmation)

    self.assertEqual(feedback["type"], "event")
    self.assertEqual(
      feedback["payload"],
      {
        "playbackContextId": "playback:alice:main",
        "sourceClientId": "phone-1",
        "deviceSessionId": "root:phone",
        "origin": "passive",
        "controlVersion": 1,
        "appliedControlVersion": 1,
        "state": "playing",
        "positionMs": 1200,
        "positionSampledAtServerMs": 1,
        "playbackRate": 1.0,
        "trackId": "song-1",
        "clientSeq": 7,
        "serverUpdatedAtMs": feedback["payload"]["serverUpdatedAtMs"],
      },
    )
    self.assertFalse(
      any(
        message["action"] == "playback.context.status"
        for message in observer_messages
      )
    )
    self.assertEqual(
      getPlaybackContextState("playback:alice:main")["state"],
      "stopped",
    )

  def test_strict_follow_and_broadcast_require_declared_capabilities(self):
    source = self.connect_device(
      "alice",
      "Alic3",
      "source-1",
      "root:source",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    unsupported = self.connect_device(
      "alice",
      "Alic3",
      "unsupported-1",
      "root:unsupported",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "supportsFollow": False,
        "supportsBroadcast": False,
      },
    )
    self.get_messages(source)
    self.get_messages(unsupported)
    self.ensure_playback_context(source, "context-create-capability-1", device_session_id="root:source")
    self.get_messages(source)
    self.get_messages(unsupported)

    unsupported.emit(
      "message",
      {
        "type": "command",
        "action": "follow.start",
        "requestId": "follow-no-capability-1",
        "payload": {
          "sourcePlaybackContextId": "playback:alice:main",
          "deviceSessionId": "root:unsupported",
        },
      },
      namespace="/emo",
    )
    follow_error = self.get_error(self.get_messages(unsupported), "follow-no-capability-1")
    self.assertEqual(follow_error["payload"]["code"], "capability_required")

    unsupported.emit(
      "message",
      {
        "type": "command",
        "action": "broadcast.start",
        "requestId": "broadcast-no-capability-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "intentId": "broadcast-no-capability-intent-1",
          "participants": ["source-1"],
        },
      },
      namespace="/emo",
    )
    broadcast_error = self.get_error(self.get_messages(unsupported), "broadcast-no-capability-1")
    self.assertEqual(broadcast_error["payload"]["code"], "capability_required")

  def test_v2_device_register_nonce_is_unique_per_connection(self):
    first_client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2-first")
    second_client = self.connect_authenticated_client("alice", "Alic3", "auth-player-v2-second")

    first_ack = self.get_ack(
      self.register_device(
        first_client,
        "register-player-v2-first",
        {
          "clientId": "player-v2-first",
          "deviceSessionId": "device:player-v2-first",
          "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        },
      ),
      "register-player-v2-first",
    )
    second_ack = self.get_ack(
      self.register_device(
        second_client,
        "register-player-v2-second",
        {
          "clientId": "player-v2-second",
          "deviceSessionId": "device:player-v2-second",
          "capabilities": {CAPABILITY_PLAYBACK_CONTEXT_V2: True},
        },
      ),
      "register-player-v2-second",
    )

    self.assertNotEqual(
      first_ack["payload"]["strictV2"]["connectionNonce"],
      second_ack["payload"]["strictV2"]["connectionNonce"],
    )

  def test_incomplete_registration_cannot_join_or_send_session_commands(self):
    client = self.connect_authenticated_client("alice", "Alic3", "auth-player-legacy")

    messages = self.register_device(
      client,
      "register-player-legacy",
      {
        "clientId": "player-legacy",
        "deviceName": "Legacy Player",
        "roles": ["player"],
        "sessionId": "legacy-room",
      },
    )

    error = self.get_error(messages, "register-player-legacy")
    self.assertEqual(error["payload"]["code"], "bad_request")
    self.assertIsNone(get_state().get_client("player-legacy", user_name="alice"))
    client.emit("message", {
      "type": "state", "action": "session.subscribe", "requestId": "old-subscribe",
      "payload": {"sessionId": "legacy-room"},
    }, namespace="/emo")
    self.assertEqual(self.get_error(self.get_messages(client), "old-subscribe")["payload"]["code"], "not_supported")

  def test_v2_device_list_omits_session_id_aliases(self):
    self.connect_device("alice", "Alic3", "second-player", "second-device", ["player"], capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True})
    v2 = self.connect_device(
      "alice",
      "Alic3",
      "v2-player-1",
      "device:v2-player-1",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(v2)

    v2.emit(
      "message",
      {
        "type": "state",
        "action": "device.list",
        "requestId": "v2-device-list-1",
        "payload": {},
      },
      namespace="/emo",
    )

    device_list = next(message for message in self.get_messages(v2) if message["action"] == "device.list")
    self.assertEqual(
      {device["clientId"] for device in device_list["payload"]["devices"]},
      {"second-player", "v2-player-1"},
    )
    for device in device_list["payload"]["devices"]:
      self.assertNotIn("sessionId", device)
      self.assertIn("deviceSessionId", device)
      self.assertEqual(
        set(device["capabilities"]),
        {
          "playbackContextV2",
          "playbackPrepare",
          "effectiveAtPlayback",
          "canPlay",
          "canPause",
          "canSeek",
          "canSetVolume",
          "supportsFollow",
          "supportsBroadcast",
          "remoteVolumeControl",
        },
      )

  def test_v2_device_list_is_only_sent_as_a_correlated_response(self):
    v2 = self.connect_device(
      "alice",
      "Alic3",
      "v2-player-1",
      "device:v2-player-1",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.connect_device("alice", "Alic3", "controller", "device:controller", ["controller"],
                        capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True})
    self.assertEqual(self.get_messages(v2), [])

    v2.emit(
      "message",
      {
        "type": "state",
        "action": "device.list",
        "requestId": "v2-device-list-after-register-1",
        "payload": {},
      },
      namespace="/emo",
    )

    device_list = next(message for message in self.get_messages(v2) if message["action"] == "device.list")
    self.assertEqual(device_list["requestId"], "v2-device-list-after-register-1")
    self.assertEqual({d["clientId"] for d in device_list["payload"]["devices"]}, {"controller", "v2-player-1"})

  def test_system_ping_refreshes_registered_client_last_seen(self):
    client = self.connect_device("alice", "Alic3", "player-1", "device:player-1", ["player"], capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True})
    state = get_state()
    state._clients[("alice", "player-1")]["lastSeenAt"] = 1

    client.emit(
      "message",
      {
        "type": "system",
        "action": "system.ping",
        "requestId": "ping-1",
        "payload": {},
      },
      namespace="/emo",
    )

    messages = self.get_messages(client)
    self.assertTrue(
      any(message["action"] == "system.pong" and message["requestId"] == "ping-1" for message in messages)
    )
    self.assertGreater(state.get_client("player-1")["lastSeenAt"], 1)
    clock_gate = state.get_clock_gate_for_client("alice", "player-1")
    self.assertEqual(clock_gate["clockPingCount"], 4)
    self.assertIsInstance(clock_gate["lastClockPingAtMs"], int)

  def test_v2_playback_context_ensure_sets_current_client_as_authority(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    response = self.ensure_playback_context(phone, "context-create-1")
    context = response["payload"]
    self.assertEqual(context["playbackContextId"], "playback:alice:main")
    self.assertEqual(context["authorityClientId"], "phone-1")
    self.assertEqual(context["authorityDeviceSessionId"], "root:phone")
    self.assertNotIn("sessionId", context)
    self.assertNotIn("sourceClientId", context)
    persisted_context = getPlaybackContextState("playback:alice:main")
    for counter_name in ("queueRevision", "controlVersion", "version", "epoch"):
      self.assertEqual(persisted_context[counter_name], context[counter_name])

  def test_v2_playback_context_queue_payload_rejects_invalid_values(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    with mock.patch(
      "supysonic.emo.ws_store._new_playback_context_id",
      return_value="playback:alice:invalid",
    ):
      phone.emit(
        "message",
        {
          "type": "command",
          "action": "playback.context.ensure",
          "requestId": "context-create-invalid-queue-1",
          "payload": {
            "deviceSessionId": "root:phone",
            "queueSongIds": "",
            "currentIndex": 0,
            "positionMs": 0,
            "state": "stopped",
          },
        },
        namespace="/emo",
      )
    invalid_queue = self.get_error(
      self.get_messages(phone),
      "context-create-invalid-queue-1",
    )
    self.assertEqual(invalid_queue["payload"]["code"], "bad_request")
    self.assertIsNone(getPlaybackContextState("playback:alice:invalid"))

    self.ensure_playback_context(phone, "context-create-valid-1")
    phone.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "context-sync-negative-position-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "queueSongIds": ["song-1"],
          "currentIndex": 0,
          "positionMs": -1,
          "baseQueueRevision": 1,
        },
      },
      namespace="/emo",
    )
    negative_position = self.get_error(
      self.get_messages(phone),
      "context-sync-negative-position-1",
    )
    self.assertEqual(negative_position["payload"]["code"], "bad_request")
    self.assertEqual(getPlaybackContextState("playback:alice:main")["positionMs"], 0)

  def test_v2_playback_update_rejects_invalid_shared_state(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.ensure_playback_context(phone, "context-create-1")

    invalid_payloads = (
      ("invalid-queue", {"queueSongIds": "bad", "currentIndex": 0}),
      ("invalid-index", {"queueSongIds": ["song-1"], "currentIndex": True}),
      ("invalid-position", {"positionMs": -1}),
    )
    for suffix, invalid_fields in invalid_payloads:
      payload = {
        "playbackContextId": "playback:alice:main",
        "deviceSessionId": "root:phone",
        "origin": "passive",
        "appliedControlVersion": 1,
        "state": "playing",
        "trackId": "song-1",
        "positionMs": 0,
        "clientSeq": 1,
      }
      payload.update(invalid_fields)
      request_id = f"playback-update-{suffix}-1"
      phone.emit(
        "message",
        {
          "type": "event",
          "action": "playback.update",
          "requestId": request_id,
          "payload": payload,
        },
        namespace="/emo",
      )
      error = self.get_error(self.get_messages(phone), request_id)
      self.assertEqual(error["payload"]["code"], "bad_request")

    persisted = getPlaybackContextState("playback:alice:main")
    self.assertEqual(persisted["queueSongIds"], ["song-1"])
    self.assertEqual(persisted["currentIndex"], 0)
    self.assertEqual(persisted["positionMs"], 0)
    self.assertEqual(persisted["trackId"], "song-1")

  def test_v2_playback_context_ensure_restores_existing_persisted_context(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    first_response = self.ensure_playback_context(
      phone,
      "context-create-1",
      queue_song_ids=["song-1", "song-2"],
      current_index=1,
      position_ms=1200,
    )
    persisted_context = getPlaybackContextState("playback:alice:main")
    get_state()._playback_contexts.clear()

    second_response = self.ensure_playback_context(
      phone,
      "context-create-2",
      queue_song_ids=["song-1", "song-2"],
      current_index=1,
      position_ms=1200,
    )
    restored_context = second_response["payload"]

    self.assertEqual(second_response["payload"], first_response["payload"])
    self.assertEqual(restored_context["queueSongIds"], ["song-1", "song-2"])
    self.assertEqual(restored_context["currentIndex"], 1)
    self.assertEqual(restored_context["positionMs"], 1200)
    for counter_name in ("queueRevision", "controlVersion", "version", "epoch"):
      self.assertEqual(restored_context[counter_name], persisted_context[counter_name])

  def test_v2_playback_context_status_uses_v2_serializer_without_session_id(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    self.ensure_playback_context(phone, "context-create-1")

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "context-playback-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 500,
          "positionSampledAtServerMs": 1,
          "playbackRate": 1.0,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.status",
        "requestId": "context-status-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )

    response = self.get_direct_response(
      self.get_messages(phone),
      "playback.context.status",
      "context-status-1",
    )
    context = response["payload"]["playbackContext"]
    device_state = response["payload"]["deviceStates"][0]
    self.assertEqual(context["playbackContextId"], "playback:alice:main")
    self.assertEqual(context["authorityDeviceSessionId"], "root:phone")
    self.assertNotIn("sessionId", context)
    self.assertNotIn("sourceClientId", context)
    self.assertEqual(device_state["clientId"], "phone-1")
    self.assertEqual(device_state["deviceSessionId"], "root:phone")
    self.assertNotIn("sessionId", device_state)
    self.assertNotIn("sourceClientId", device_state)

  def test_v2_playback_context_subscribe_pushes_snapshot(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    observer = self.connect_device(
      "alice",
      "Alic3",
      "observer-1",
      "root:observer",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(observer)
    self.ensure_playback_context(phone, "context-create-1")

    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.subscribe",
        "requestId": "context-subscribe-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(observer), "context-subscribe-1")
    self.assertEqual(ack["payload"], {"action": "playback.context.subscribe"})
    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.status",
        "requestId": "context-subscribe-status-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    snapshot = self.get_direct_response(
      self.get_messages(observer),
      "playback.context.status",
      "context-subscribe-status-1",
    )
    self.assertEqual(
      snapshot["payload"]["playbackContext"]["playbackContextId"],
      "playback:alice:main",
    )
    self.assertNotIn("sessionId", snapshot["payload"]["playbackContext"])

  def test_v2_playback_context_subscriber_receives_queue_context_sync(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    observer = self.connect_device(
      "alice",
      "Alic3",
      "observer-1",
      "root:observer",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    bystander = self.connect_device(
      "alice",
      "Alic3",
      "bystander-1",
      "root:bystander",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(observer)
    self.get_messages(bystander)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(observer)
    self.get_messages(bystander)

    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.subscribe",
        "requestId": "context-subscribe-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    self.get_messages(observer)

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "queue-context-sync-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "queueSongIds": ["song-1", "song-2"],
          "currentIndex": 1,
          "positionMs": 250,
          "positionSampledAtServerMs": 1,
          "baseQueueRevision": 1,
          "baseControlVersion": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)
    observer_messages = self.get_messages(observer)
    bystander_messages = self.get_messages(bystander)

    queue_update = next(
      message for message in observer_messages if message["action"] == "queue.context.sync"
    )
    self.assertEqual(queue_update["payload"]["currentIndex"], 1)
    self.assertNotIn("sessionId", queue_update["payload"])
    self.assertFalse(
      any(message["action"] == "queue.context.sync" for message in bystander_messages)
    )

  def test_v2_playback_context_unsubscribe_stops_queue_updates(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    observer = self.connect_device(
      "alice",
      "Alic3",
      "observer-1",
      "root:observer",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(observer)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(observer)

    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.subscribe",
        "requestId": "context-subscribe-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    self.get_messages(observer)
    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.unsubscribe",
        "requestId": "context-unsubscribe-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    unsubscribe_ack = self.get_ack(self.get_messages(observer), "context-unsubscribe-1")
    self.assertEqual(
      unsubscribe_ack["payload"],
      {"action": "playback.context.unsubscribe"},
    )

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "queue-context-sync-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "queueSongIds": ["song-1", "song-2"],
          "currentIndex": 1,
          "positionMs": 250,
          "baseQueueRevision": 1,
          "baseControlVersion": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)
    observer_messages = self.get_messages(observer)
    self.assertFalse(
      any(message["action"] == "queue.context.sync" for message in observer_messages)
    )

  def test_v2_playback_context_close_closes_context_and_clears_subscribers(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    observer = self.connect_device(
      "alice",
      "Alic3",
      "observer-1",
      "root:observer",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(observer)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(observer)

    observer.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.subscribe",
        "requestId": "context-subscribe-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    self.get_messages(observer)

    phone.emit(
      "message",
      {
        "type": "command",
        "action": "playback.context.close",
        "requestId": "context-close-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "expectedEpoch": 1,
          "baseVersion": 1,
        },
      },
      namespace="/emo",
    )

    close_ack = self.get_ack(self.get_messages(phone), "context-close-1")
    observer_messages = self.get_messages(observer)
    closed = next(
      message
      for message in observer_messages
      if message["action"] == "playback.context.closed"
    )
    runtime_context = get_state().get_playback_context("playback:alice:main")
    persisted_context = getPlaybackContextState("playback:alice:main")

    self.assertEqual(close_ack["payload"], {"action": "playback.context.close"})
    self.assertEqual(closed["type"], "event")
    self.assertEqual(closed["payload"], {"playbackContextId": "playback:alice:main"})
    self.assertIn("connectionNonce", closed)
    self.assertEqual(closed["connectionEpoch"], 1)
    self.assertEqual(runtime_context["lifecycle"], "closed")
    self.assertEqual(persisted_context["lifecycle"], "closed")
    self.assertEqual(runtime_context["state"], "stopped")
    self.assertEqual(persisted_context["state"], "stopped")
    self.assertEqual(
      get_state().list_playback_context_subscribers(
        "playback:alice:main",
        user_name="alice",
      ),
      [],
    )

  def test_v2_player_pause_controls_context_authority(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(phone)
    self.get_messages(controller)

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "player.pause",
        "requestId": "v2-pause-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": 1,
          "positionMs": 1200,
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-pause-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "player.pause")
    context = get_state().get_playback_context("playback:alice:main")
    self.assertEqual(ack["payload"], {"action": "player.pause"})
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["playbackContextId"], "playback:alice:main")
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(context["state"], "paused")
    self.assertEqual(context["positionMs"], 1200)

  def test_v2_player_seek_updates_context_control_version(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(phone)
    self.get_messages(controller)

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "phone-playback-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 500,
          "clientSeq": 1,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)
    context = get_state().get_playback_context("playback:alice:main")

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "player.seek",
        "requestId": "v2-seek-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": context["controlVersion"],
          "positionMs": 4200,
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-seek-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "player.seek")
    updated = get_state().get_playback_context("playback:alice:main")
    self.assertEqual(ack["payload"], {"action": "player.seek"})
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["positionMs"], 4200)
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(updated["state"], "stopped")
    self.assertEqual(updated["positionMs"], 4200)

  def test_v2_player_play_routes_to_context_authority(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(phone, "context-create-1")
    self.get_messages(phone)
    self.get_messages(controller)

    self.report_strict_playback_context(
      phone, "phone-paused-1", "playback:alice:main", "root:phone",
      state="paused", position_ms=57996,
    )
    context = get_state().get_playback_context("playback:alice:main")

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "player.play",
        "requestId": "v2-play-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": context["controlVersion"],
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-play-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "player.play")
    updated = get_state().get_playback_context("playback:alice:main")
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["playbackContextId"], "playback:alice:main")
    self.assertEqual(command["payload"]["sourceClientId"], "controller-1")
    self.assertEqual(command["payload"]["controlVersion"], context["controlVersion"] + 1)
    self.assertNotIn("positionMs", command["payload"])
    self.assertNotIn("baseControlVersion", command["payload"])
    self.assertNotIn("queueIndex", command["payload"])
    self.assertNotIn("trackId", command["payload"])
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(ack["payload"], {"action": "player.play"})
    self.assertEqual(updated["state"], "playing")
    self.assertEqual(updated["positionMs"], 0)
    self.assertEqual(getDevicePlaybackState("playback:alice:main", "phone-1")["positionMs"], 57996)

  def test_v2_player_next_uses_context_queue(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(
      phone,
      "context-create-1",
      queue_song_ids=["song-1", "song-2", "song-3"],
    )
    self.get_messages(phone)
    self.get_messages(controller)

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "player.next",
        "requestId": "v2-next-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": 1,
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-next-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "player.next")
    context = get_state().get_playback_context("playback:alice:main")
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["playbackContextId"], "playback:alice:main")
    self.assertEqual(command["payload"]["sourceClientId"], "controller-1")
    self.assertEqual(command["payload"]["controlVersion"], 2)
    self.assertNotIn("baseControlVersion", command["payload"])
    self.assertNotIn("queueIndex", command["payload"])
    self.assertNotIn("trackId", command["payload"])
    self.assertNotIn("positionMs", command["payload"])
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(ack["payload"], {"action": "player.next"})
    self.assertEqual(context["currentIndex"], 1)
    self.assertEqual(context["trackId"], "song-2")

  def test_v2_rapid_player_next_advances_from_optimistic_context(self):
    capabilities = {CAPABILITY_PLAYBACK_CONTEXT_V2: True}
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities=capabilities,
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities=capabilities,
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(
      phone,
      "context-create-1",
      queue_song_ids=["song-1", "song-2", "song-3"],
    )
    self.get_messages(phone)
    self.get_messages(controller)

    for request_id, base_control_version in (("v2-next-1", 1), ("v2-next-2", 2)):
      controller.emit(
        "message",
        {
          "type": "command",
          "action": "player.next",
          "requestId": request_id,
          "payload": {
            "playbackContextId": "playback:alice:main",
            "baseControlVersion": base_control_version,
          },
        },
        namespace="/emo",
      )
      self.get_ack(self.get_messages(controller), request_id)

    commands = [
      message
      for message in self.get_messages(phone)
      if message["action"] == "player.next"
    ]
    context = get_state().get_playback_context("playback:alice:main")
    self.assertEqual(
      [message["payload"]["controlVersion"] for message in commands],
      [2, 3],
    )
    self.assertTrue(
      all("queueIndex" not in message["payload"] for message in commands)
    )
    self.assertEqual(context["currentIndex"], 2)
    self.assertEqual(context["trackId"], "song-3")
    self.assertEqual(context["controlVersion"], 3)

  def test_v2_player_prev_uses_context_queue(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(
      phone,
      "context-create-1",
      queue_song_ids=["song-1", "song-2", "song-3"],
      current_index=1,
    )
    self.get_messages(phone)
    self.get_messages(controller)

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "player.prev",
        "requestId": "v2-prev-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": 1,
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-prev-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "player.prev")
    context = get_state().get_playback_context("playback:alice:main")
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["playbackContextId"], "playback:alice:main")
    self.assertEqual(command["payload"]["sourceClientId"], "controller-1")
    self.assertEqual(command["payload"]["controlVersion"], 2)
    self.assertNotIn("baseControlVersion", command["payload"])
    self.assertNotIn("queueIndex", command["payload"])
    self.assertNotIn("trackId", command["payload"])
    self.assertNotIn("positionMs", command["payload"])
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(ack["payload"], {"action": "player.prev"})
    self.assertEqual(context["currentIndex"], 0)
    self.assertEqual(context["trackId"], "song-1")

  def test_v2_queue_play_item_uses_context_queue(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    controller = self.connect_device(
      "alice",
      "Alic3",
      "controller-1",
      "root:controller",
      ["controller"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(controller)
    self.ensure_playback_context(
      phone,
      "context-create-1",
      queue_song_ids=["song-1", "song-2"],
    )
    self.get_messages(phone)
    self.get_messages(controller)

    controller.emit(
      "message",
      {
        "type": "command",
        "action": "queue.playItem",
        "requestId": "v2-play-item-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseQueueRevision": 1,
          "baseControlVersion": 1,
          "queueIndex": 1,
        },
      },
      namespace="/emo",
    )

    ack = self.get_ack(self.get_messages(controller), "v2-play-item-1")
    phone_messages = self.get_messages(phone)
    command = next(message for message in phone_messages if message["action"] == "queue.playItem")
    context = get_state().get_playback_context("playback:alice:main")
    self.assertEqual(ack["payload"], {"action": "queue.playItem"})
    self.assertNotIn("targetClientId", command)
    self.assertEqual(command["payload"]["playbackContextId"], "playback:alice:main")
    self.assertEqual(command["payload"]["queueSongIds"], ["song-1", "song-2"])
    self.assertEqual(command["payload"]["queueIndex"], 1)
    self.assertEqual(command["payload"]["queueRevision"], context["queueRevision"])
    self.assertEqual(command["payload"]["controlVersion"], context["controlVersion"])
    self.assertEqual(command["payload"]["sourceClientId"], "controller-1")
    self.assertNotIn("baseControlVersion", command["payload"])
    self.assertNotIn("trackId", command["payload"])
    self.assertNotIn("sessionId", command["payload"])
    self.assertEqual(context["currentIndex"], 1)
    self.assertEqual(context["trackId"], "song-2")

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "phone-play-item-confirm-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "remoteCommand",
          "executionStatus": "committed",
          "commandControlVersion": context["controlVersion"],
          "appliedControlVersion": context["controlVersion"],
          "state": "playing",
          "trackId": "song-2",
          "positionMs": 50,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)
    confirmed = get_state().get_playback_context("playback:alice:main")
    self.assertEqual(confirmed["currentIndex"], 1)
    self.assertEqual(confirmed["trackId"], "song-2")
    self.assertEqual(confirmed["state"], "playing")
    self.assertEqual(confirmed["positionMs"], 0)

  def test_v2_queue_context_sync_requires_existing_context(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "queue-context-missing-1",
        "payload": {
          "playbackContextId": "playback:alice:missing",
          "deviceSessionId": "root:phone",
          "queueSongIds": ["song-1"],
          "currentIndex": 0,
          "positionMs": 0,
          "positionSampledAtServerMs": 1,
          "baseQueueRevision": 1,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(self.get_messages(phone), "queue-context-missing-1")
    self.assertEqual(error["payload"]["code"], "not_found")
    self.assertIsNone(get_state().get_playback_context("playback:alice:missing"))

  def test_v2_queue_context_sync_requires_authority(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    pc = self.connect_device(
      "alice",
      "Alic3",
      "pc-1",
      "root:pc",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.get_messages(pc)

    self.ensure_playback_context(phone, "context-create-1")

    pc.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "queue-context-non-authority-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:pc",
          "queueSongIds": ["song-1"],
          "currentIndex": 0,
          "positionMs": 0,
          "positionSampledAtServerMs": 1,
          "baseQueueRevision": 1,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(self.get_messages(pc), "queue-context-non-authority-1")
    self.assertEqual(error["payload"]["code"], "forbidden")

  def test_v2_queue_context_sync_works_without_session_tables(self):
    self.assertTrue({"emo_session_queue", "emo_local_queue", "emo_playback_state"}.isdisjoint(db.db.get_tables()))
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    self.ensure_playback_context(phone, "context-create-1")

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "queue.context.sync",
        "requestId": "queue-context-sync-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "queueSongIds": ["song-1", "song-2"],
          "currentIndex": 1,
          "positionMs": 250,
          "positionSampledAtServerMs": 1,
          "baseQueueRevision": 1,
          "baseControlVersion": 1,
        },
      },
      namespace="/emo",
    )

    messages = self.get_messages(phone)
    ack = self.get_ack(messages, "queue-context-sync-1")
    queue = next(
      message for message in messages if message["action"] == "queue.context.sync"
    )["payload"]
    self.assertEqual(ack["payload"], {"action": "queue.context.sync"})
    self.assertEqual(queue["playbackContextId"], "playback:alice:main")
    self.assertEqual(queue["currentIndex"], 1)
    self.assertNotIn("sessionId", queue)
    self.assertNotIn("sourceClientId", queue)
    persisted = getPlaybackContextState("playback:alice:main")
    self.assertEqual(persisted["queueSongIds"], ["song-1", "song-2"])

  # Pre-r5 Handoff transition scenarios below are retained for historical
  # reference. The fixed r5 entry is tests.base.test_emo_strict_v2_handoff.
  def test_v2_playback_update_keeps_device_volume_in_device_state(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.ensure_playback_context(phone, "context-create-1")

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "v2-playback-volume-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 100,
          "positionSampledAtServerMs": 1,
          "playbackRate": 1.0,
          "volume": 65,
          "muted": True,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )

    confirmation = next(
      message
      for message in self.get_messages(phone)
      if message["action"] == "playback.update"
    )
    context = get_state().get_playback_context("playback:alice:main")
    persisted_context = getPlaybackContextState("playback:alice:main")
    device_state = getDevicePlaybackState("playback:alice:main", "phone-1")

    self.assertNotIn("requestId", confirmation)
    self.assertIsNone(context["volume"])
    self.assertIsNone(persisted_context["volume"])
    self.assertNotIn("muted", context)
    self.assertNotIn("outputDeviceId", context)
    self.assertNotIn("audioDeviceName", context)
    self.assertNotIn("muted", persisted_context)
    self.assertNotIn("outputDeviceId", persisted_context)
    self.assertNotIn("audioDeviceName", persisted_context)
    self.assertEqual(device_state["volume"], 65)
    self.assertTrue(device_state["muted"])
    self.assertTrue(device_state["isAuthority"])

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.status",
        "requestId": "v2-playback-volume-status-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    status_response = self.get_direct_response(
      self.get_messages(phone),
      "playback.context.status",
      "v2-playback-volume-status-1",
    )
    status_context = status_response["payload"]["playbackContext"]
    status_device = status_response["payload"]["deviceStates"][0]
    self.assertNotIn("muted", status_context)
    self.assertNotIn("outputDeviceId", status_context)
    self.assertNotIn("audioDeviceName", status_context)
    self.assertNotIn("sessionId", status_device)
    self.assertEqual(status_device["volume"], 65)
    self.assertTrue(status_device["muted"])

  def test_v2_context_status_prefers_newer_runtime_authority_state(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.ensure_playback_context(phone, "context-create-1")

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "status-merge-phone-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 100,
          "positionSampledAtServerMs": 1,
          "playbackRate": 1.0,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)

    get_state()._device_playback_states.clear()
    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "status-merge-phone-2",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 200,
          "positionSampledAtServerMs": 2,
          "playbackRate": 1.0,
          "clientSeq": 2,
        },
      },
      namespace="/emo",
    )
    self.get_messages(phone)

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.status",
        "requestId": "status-merge-context-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )
    status_response = self.get_direct_response(
      self.get_messages(phone),
      "playback.context.status",
      "status-merge-context-1",
    )
    device_states = {
      device_state["clientId"]: device_state
      for device_state in status_response["payload"]["deviceStates"]
    }
    self.assertEqual(device_states["phone-1"]["positionMs"], 200)
    self.assertEqual(set(device_states), {"phone-1"})

  def test_v2_playback_update_serializes_logical_volume_without_volume(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)
    self.ensure_playback_context(phone, "context-create-1")

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "v2-playback-logical-volume-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 100,
          "logicalVolume": 40,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )
    error = self.get_error(
      self.get_messages(phone),
      "v2-playback-logical-volume-1",
    )
    self.assertEqual(error["payload"]["code"], "bad_request")

    phone.emit(
      "message",
      {
        "type": "state",
        "action": "playback.context.status",
        "requestId": "v2-playback-logical-volume-status-1",
        "payload": {"playbackContextId": "playback:alice:main"},
      },
      namespace="/emo",
    )

    status_response = self.get_direct_response(
      self.get_messages(phone),
      "playback.context.status",
      "v2-playback-logical-volume-status-1",
    )
    playback_context = status_response["payload"]["playbackContext"]
    persisted_context = getPlaybackContextState("playback:alice:main")

    self.assertIsNone(persisted_context["volume"])
    self.assertNotIn("logicalVolume", playback_context)
    self.assertNotIn("volume", playback_context)

  def test_strict_v2_session_id_payload_is_rejected(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "strict-v2-session-id-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:phone",
          "sessionId": "legacy-room",
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 100,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(self.get_messages(phone), "strict-v2-session-id-1")
    self.assertEqual(error["payload"]["code"], "bad_request")

  def test_strict_v2_playback_update_does_not_fallback_to_device_session_id(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={CAPABILITY_PLAYBACK_CONTEXT_V2: True},
    )
    self.get_messages(phone)

    phone.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "strict-v2-missing-context-1",
        "payload": {
          "deviceSessionId": "root:phone",
          "state": "playing",
          "trackId": "song-1",
          "positionMs": 100,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(self.get_messages(phone), "strict-v2-missing-context-1")
    self.assertEqual(error["payload"]["code"], "bad_request")
    self.assertIsNone(get_state().get_playback_context("root:phone"))

  def test_v2_follow_start_rejects_offline_source_without_side_effects(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": False,
      },
    )
    laptop = self.connect_device(
      "alice",
      "Alic3",
      "laptop-1",
      "root:laptop",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": True,
      },
    )
    self.get_messages(phone)
    self.get_messages(laptop)
    self.ensure_playback_context(
      phone,
      "v2-follow-context-create-1",
      queue_song_ids=["song-source"],
      position_ms=12000,
    )
    self.ensure_playback_context(
      laptop,
      "v2-follow-suspended-create-1",
      playback_context_id="playback:alice:laptop",
      device_session_id="root:laptop",
      queue_song_ids=["song-laptop"],
      state="stopped",
    )
    self.report_strict_playback_context(
      phone,
      "v2-follow-source-fact-1",
      "playback:alice:main",
      "root:phone",
      state="stopped",
      position_ms=12000,
    )
    self.report_strict_playback_context(
      laptop,
      "v2-follow-suspended-fact-1",
      "playback:alice:laptop",
      "root:laptop",
      state="stopped",
    )
    self.get_messages(laptop)

    phone.disconnect(namespace="/emo")
    self.clients.remove(phone)
    self.assertIsNone(get_state().get_client("phone-1"))

    laptop.emit(
      "message",
      {
        "type": "command",
        "action": "follow.start",
        "requestId": "v2-follow-start-1",
        "payload": {
          "sourcePlaybackContextId": "playback:alice:main",
          "deviceSessionId": "root:laptop",
        },
      },
      namespace="/emo",
    )

    follow_error = self.get_error(
      self.get_messages(laptop),
      "v2-follow-start-1",
    )
    self.assertEqual(follow_error["payload"]["code"], "authority_offline")
    self.assertEqual(
      follow_error["payload"]["playbackContextId"],
      "playback:alice:main",
    )
    self.assertIsNone(get_state().get_follow_relationship("laptop-1"))

  def test_v2_follow_participant_cannot_report_context_feedback(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": False,
      },
    )
    laptop = self.connect_device(
      "alice",
      "Alic3",
      "laptop-1",
      "root:laptop",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": True,
      },
    )
    self.get_messages(phone)
    self.get_messages(laptop)
    self.ensure_playback_context(
      phone,
      "v2-follow-feedback-context-create-1",
      queue_song_ids=["song-source"],
      position_ms=12000,
    )
    self.ensure_playback_context(
      laptop,
      "v2-follow-feedback-suspended-create-1",
      playback_context_id="playback:alice:laptop",
      device_session_id="root:laptop",
      queue_song_ids=["song-laptop"],
      state="stopped",
    )
    self.report_strict_playback_context(
      phone,
      "v2-follow-feedback-source-fact-1",
      "playback:alice:main",
      "root:phone",
      state="stopped",
      position_ms=12000,
    )
    self.report_strict_playback_context(
      laptop,
      "v2-follow-feedback-suspended-fact-1",
      "playback:alice:laptop",
      "root:laptop",
      state="stopped",
    )
    self.get_messages(phone)
    self.get_messages(laptop)

    laptop.emit(
      "message",
      {
        "type": "command",
        "action": "follow.start",
        "requestId": "v2-follow-feedback-start-1",
        "payload": {
          "sourcePlaybackContextId": "playback:alice:main",
          "deviceSessionId": "root:laptop",
        },
      },
      namespace="/emo",
    )
    self.get_ack(self.get_messages(laptop), "v2-follow-feedback-start-1")

    laptop.emit(
      "message",
      {
        "type": "event",
        "action": "playback.update",
        "requestId": "v2-follow-feedback-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "deviceSessionId": "root:laptop",
          "origin": "passive",
          "appliedControlVersion": 1,
          "state": "playing",
          "trackId": "song-source",
          "positionMs": 12300,
          "positionSampledAtServerMs": 1,
          "playbackRate": 1.0,
          "clientSeq": 1,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(
      self.get_messages(laptop),
      "v2-follow-feedback-1",
    )
    self.assertEqual(error["payload"]["code"], "forbidden")
    context = get_state().get_playback_context("playback:alice:main")
    device_state = get_state().get_device_playback_state("playback:alice:main", "laptop-1")
    self.assertEqual(context["positionMs"], 12000)
    self.assertEqual(context["authorityClientId"], "phone-1")
    self.assertIsNone(device_state)

  def test_v2_follow_participant_cannot_control_source_context(self):
    phone = self.connect_device(
      "alice",
      "Alic3",
      "phone-1",
      "root:phone",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": False,
      },
    )
    laptop = self.connect_device(
      "alice",
      "Alic3",
      "laptop-1",
      "root:laptop",
      ["player"],
      capabilities={
        CAPABILITY_PLAYBACK_CONTEXT_V2: True,
        "effectiveAtPlayback": True,
        "supportsFollow": True,
      },
    )
    self.get_messages(phone)
    self.get_messages(laptop)
    self.ensure_playback_context(phone, "v2-follow-control-context-create-1")
    self.ensure_playback_context(
      laptop,
      "v2-follow-control-suspended-create-1",
      playback_context_id="playback:alice:laptop",
      device_session_id="root:laptop",
      queue_song_ids=["song-laptop"],
      state="stopped",
    )
    self.report_strict_playback_context(
      phone,
      "v2-follow-control-source-fact-1",
      "playback:alice:main",
      "root:phone",
      state="stopped",
    )
    self.report_strict_playback_context(
      laptop,
      "v2-follow-control-suspended-fact-1",
      "playback:alice:laptop",
      "root:laptop",
      state="stopped",
    )
    self.get_messages(phone)
    self.get_messages(laptop)

    laptop.emit(
      "message",
      {
        "type": "command",
        "action": "follow.start",
        "requestId": "v2-follow-control-start-1",
        "payload": {
          "sourcePlaybackContextId": "playback:alice:main",
          "deviceSessionId": "root:laptop",
        },
      },
      namespace="/emo",
    )
    self.get_ack(self.get_messages(laptop), "v2-follow-control-start-1")

    laptop.emit(
      "message",
      {
        "type": "command",
        "action": "player.seek",
        "requestId": "v2-follow-control-seek-1",
        "payload": {
          "playbackContextId": "playback:alice:main",
          "baseControlVersion": 1,
          "positionMs": 90000,
        },
      },
      namespace="/emo",
    )

    error = self.get_error(self.get_messages(laptop), "v2-follow-control-seek-1")
    phone_messages = self.get_messages(phone)
    self.assertEqual(error["payload"]["code"], "forbidden")
    self.assertFalse(any(message["action"] == "player.seek" for message in phone_messages))
