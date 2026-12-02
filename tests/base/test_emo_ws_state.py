import threading
import unittest
from unittest import mock

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


MODULE_PATH = Path(__file__).resolve().parents[2] / "supysonic" / "emo" / "ws_state.py"
MODULE_SPEC = spec_from_file_location("emo_ws_state", MODULE_PATH)
if MODULE_SPEC is None or MODULE_SPEC.loader is None:
    raise RuntimeError("Unable to load emo ws_state module")
MODULE = module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(MODULE)
WebSocketState = MODULE.WebSocketState
ClientSeqStaleError = MODULE.ClientSeqStaleError
QueueRevisionMismatchError = MODULE.QueueRevisionMismatchError
PlaybackAuthorityMismatchError = MODULE.PlaybackAuthorityMismatchError
PlaybackContextConflictError = MODULE.PlaybackContextConflictError


class EmoWebSocketStateTestCase(unittest.TestCase):
    def setUp(self):
        self.state = WebSocketState()

    def _register_authenticated_client(
        self,
        sid="sid-1",
        user_name="alice",
        client_id="player-1",
        device_session_id="device:player-1",
    ):
        self.state.register_session(sid, now=100)
        self.state.authenticate_session(sid, user_name)
        self.state.register_client(
            sid,
            client_id,
            {
                "userName": user_name,
                "deviceSessionId": device_session_id,
                "roles": ["player"],
            },
            now=100,
        )

    def test_connection_nonce_uses_32_byte_csprng_source(self):
        with mock.patch.object(
            MODULE.secrets,
            "token_urlsafe",
            return_value="test-nonce",
        ) as nonce_generator:
            session = self.state.try_register_session(
                "sid-csprng",
                "192.0.2.1",
                max_unauthenticated=1,
                now=100,
            )

        nonce_generator.assert_called_once_with(32)
        self.assertEqual(session["connectionNonce"], "test-nonce")

    def test_register_and_unregister_client(self):
        self.state.register_session("sid-1", now=100)
        self.state.authenticate_session("sid-1", "alice")
        client = self.state.register_client(
            "sid-1",
            "player-1",
            {
                "userName": "alice",
                "deviceName": "Living Room",
                "roles": ["player"],
                "sessionId": "sess-1",
            },
            now=100,
        )

        self.assertEqual(client["clientId"], "player-1")
        self.assertEqual(client["lastSeenAt"], 100)
        self.assertEqual(self.state.get_sid_for_client("player-1"), "sid-1")
        self.assertEqual(len(self.state.list_clients(user_name="alice")), 1)

        session_info, removed = self.state.unregister_session("sid-1")
        self.assertEqual(session_info["userName"], "alice")
        self.assertEqual(removed["deviceName"], "Living Room")
        self.assertIsNone(self.state.get_sid_for_client("player-1"))

    def test_clock_gate_is_connection_scoped_and_registration_resets_it(self):
        self.state.register_session("sid-1", now=100)
        self.state.authenticate_session("sid-1", "alice")
        self.assertIsNone(self.state.record_clock_ping("sid-1", now=100))
        self.state.register_client(
            "sid-1",
            "player-1",
            {"userName": "alice", "roles": ["player"]},
            now=100,
        )
        for offset in (0.1, 0.2, 0.3):
            self.state.record_clock_ping("sid-1", now=100 + offset)
        gate = self.state.get_clock_gate_for_client("alice", "player-1")
        self.assertEqual(gate["clockPingCount"], 3)
        self.assertEqual(gate["lastClockPingAtMs"], 100300)

        self.state.register_client(
            "sid-1",
            "player-1",
            {"userName": "alice", "roles": ["player"]},
            now=101,
        )
        reset = self.state.get_clock_gate_for_client("alice", "player-1")
        self.assertEqual(reset["clockPingCount"], 0)
        self.assertIsNone(reset["lastClockPingAtMs"])

    def test_replacement_connection_does_not_inherit_clock_gate(self):
        for sid in ("sid-old", "sid-new"):
            self.state.register_session(sid, now=100)
            self.state.authenticate_session(sid, "alice")
        self.state.register_client(
            "sid-old",
            "player-1",
            {"userName": "alice", "roles": ["player"]},
            now=100,
        )
        for offset in (0.1, 0.2, 0.3):
            self.state.record_clock_ping("sid-old", now=100 + offset)
        self.state.register_client(
            "sid-new",
            "player-1",
            {"userName": "alice", "roles": ["player"]},
            now=101,
        )
        gate = self.state.get_clock_gate_for_client("alice", "player-1")
        self.assertEqual(gate["sid"], "sid-new")
        self.assertEqual(gate["clockPingCount"], 0)

    def test_same_client_id_is_isolated_by_authenticated_user(self):
        for sid, user_name in (("sid-alice", "alice"), ("sid-bob", "bob")):
            self.state.register_session(sid, now=100)
            self.state.authenticate_session(sid, user_name)
            self.state.register_client(
                sid,
                "phone-1",
                {
                    "userName": user_name,
                    "deviceName": "%s phone" % user_name,
                    "roles": ["player"],
                    "deviceSessionId": "device:%s" % user_name,
                },
                now=100,
            )

        self.assertEqual(
            self.state.get_sid_for_client("phone-1", user_name="alice"),
            "sid-alice",
        )
        self.assertEqual(
            self.state.get_sid_for_client("phone-1", user_name="bob"),
            "sid-bob",
        )
        self.assertIsNone(self.state.get_sid_for_client("phone-1"))
        self.assertEqual(
            self.state.get_client("phone-1", user_name="alice")["deviceSessionId"],
            "device:alice",
        )

    def test_same_user_client_registration_atomically_replaces_sid_mapping(self):
        for sid in ("sid-old", "sid-new"):
            self.state.register_session(sid, now=100)
            self.state.authenticate_session(sid, "alice")

        self.state.register_client(
            "sid-old",
            "phone-1",
            {"userName": "alice", "roles": ["player"]},
            now=100,
        )
        self.state.register_client(
            "sid-new",
            "phone-1",
            {"userName": "alice", "roles": ["player"]},
            now=101,
        )

        self.assertEqual(
            self.state.get_sid_for_client("phone-1", user_name="alice"),
            "sid-new",
        )
        self.assertIsNone(self.state.get_client_for_sid("sid-old"))
        self.assertEqual(
            self.state.get_client_for_sid("sid-new")["clientId"],
            "phone-1",
        )

    def test_strict_controller_recipient_filter_is_user_role_and_capability_scoped(self):
        clients = (
            (
                "sid-alice-controller",
                "alice",
                "alice-controller",
                ["controller"],
                True,
            ),
            (
                "sid-alice-player",
                "alice",
                "alice-player",
                ["player"],
                True,
            ),
            (
                "sid-alice-legacy",
                "alice",
                "alice-legacy",
                ["controller"],
                False,
            ),
            (
                "sid-bob-controller",
                "bob",
                "bob-controller",
                ["controller"],
                True,
            ),
        )
        for sid, user_name, client_id, roles, strict in clients:
            self.state.register_session(sid, now=100)
            self.state.authenticate_session(sid, user_name)
            self.state.register_client(
                sid,
                client_id,
                {
                    "userName": user_name,
                    "roles": roles,
                    "capabilities": {"playbackContextV2": strict},
                },
                now=100,
            )

        self.assertEqual(
            self.state.list_strict_controller_sids("alice"),
            ["sid-alice-controller"],
        )
        self.assertEqual(
            self.state.list_strict_controller_sids("bob"),
            ["sid-bob-controller"],
        )

    def test_each_registered_session_has_unique_connection_evidence(self):
        self.state.register_session("sid-1", now=100)
        self.state.register_session("sid-2", now=100)

        first_session = self.state.get_session("sid-1")
        second_session = self.state.get_session("sid-2")

        self.assertIsInstance(first_session["connectionNonce"], str)
        self.assertTrue(first_session["connectionNonce"])
        self.assertNotEqual(
            first_session["connectionNonce"],
            second_session["connectionNonce"],
        )

    def test_connection_epoch_is_fixed_for_each_new_physical_session(self):
        self.state.register_session("sid-register", now=100)
        tried = self.state.try_register_session(
            "sid-try",
            "192.0.2.1",
            max_unauthenticated=2,
            now=100,
        )

        for session in (
            self.state.get_session("sid-register"),
            tried,
        ):
            self.assertEqual(session["connectionEpoch"], 1)
            self.assertIs(type(session["connectionEpoch"]), int)
            self.assertIsNot(session["connectionEpoch"], True)
        self.assertTrue(tried["connectionNonce"])
        self.assertNotEqual(
            self.state.get_session("sid-register")["connectionNonce"],
            tried["connectionNonce"],
        )

    def test_current_physical_generation_snapshot_is_exact_and_isolated(self):
        self._register_authenticated_client()

        snapshot = self.state.get_current_physical_generation(
            "alice",
            "player-1",
            "device:player-1",
            expected_sid="sid-1",
        )
        self.assertEqual(
            set(snapshot),
            {
                "sid",
                "userName",
                "clientId",
                "deviceSessionId",
                "connectionNonce",
                "connectionEpoch",
            },
        )
        self.assertEqual(snapshot["sid"], "sid-1")
        self.assertEqual(snapshot["userName"], "alice")
        self.assertEqual(snapshot["clientId"], "player-1")
        self.assertEqual(snapshot["deviceSessionId"], "device:player-1")
        self.assertEqual(snapshot["connectionEpoch"], 1)

        snapshot["sid"] = "mutated"
        snapshot["connectionNonce"] = "mutated"
        snapshot["deviceSessionId"] = "mutated"
        self.assertEqual(
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
            )["sid"],
            "sid-1",
        )
        self.assertEqual(
            self.state.get_session("sid-1")["connectionNonce"],
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
            )["connectionNonce"],
        )

    def test_current_physical_generation_snapshot_rejects_wrong_identity(self):
        self._register_authenticated_client()

        self.assertIsNone(
            self.state.get_current_physical_generation(
                "bob", "player-1", "device:player-1"
            )
        )
        self.assertIsNone(
            self.state.get_current_physical_generation(
                "alice", "other-player", "device:player-1"
            )
        )
        self.assertIsNone(
            self.state.get_current_physical_generation(
                "alice", "player-1", "other-device"
            )
        )
        self.assertIsNone(
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
                expected_sid="sid-other",
            )
        )

    def test_current_physical_generation_rejects_invalid_parameters(self):
        invalid_snapshot_parameters = (
            (None, "player-1", "device:player-1"),
            ("alice", "", "device:player-1"),
            ("alice", "player-1", None),
        )
        for parameters in invalid_snapshot_parameters:
            with self.subTest(parameters=parameters):
                with self.assertRaises(ValueError):
                    self.state.get_current_physical_generation(*parameters)
        with self.assertRaises(ValueError):
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
                expected_sid="",
            )

    def test_matches_current_physical_generation_requires_all_six_fields(self):
        self._register_authenticated_client()
        snapshot = self.state.get_current_physical_generation(
            "alice",
            "player-1",
            "device:player-1",
        )

        self.assertTrue(
            self.state.matches_current_physical_generation(
                snapshot["userName"],
                snapshot["clientId"],
                snapshot["deviceSessionId"],
                snapshot["sid"],
                snapshot["connectionNonce"],
                snapshot["connectionEpoch"],
            )
        )
        for field, value in (
            ("userName", "bob"),
            ("clientId", "other-player"),
            ("deviceSessionId", "other-device"),
            ("sid", "sid-other"),
            ("connectionNonce", "other-nonce"),
        ):
            candidate = dict(snapshot)
            candidate[field] = value
            with self.subTest(field=field):
                self.assertFalse(
                    self.state.matches_current_physical_generation(
                        candidate["userName"],
                        candidate["clientId"],
                        candidate["deviceSessionId"],
                        candidate["sid"],
                        candidate["connectionNonce"],
                        candidate["connectionEpoch"],
                    )
                )

        for invalid_epoch in (0, 2, True, "1", None):
            with self.subTest(connection_epoch=invalid_epoch):
                with self.assertRaises(ValueError):
                    self.state.matches_current_physical_generation(
                        snapshot["userName"],
                        snapshot["clientId"],
                        snapshot["deviceSessionId"],
                        snapshot["sid"],
                        snapshot["connectionNonce"],
                        invalid_epoch,
                    )

    def test_replacement_invalidates_old_physical_generation(self):
        self._register_authenticated_client(
            sid="sid-old",
            device_session_id="device:player-1",
        )
        old_snapshot = self.state.get_current_physical_generation(
            "alice",
            "player-1",
            "device:player-1",
        )

        self.state.register_session("sid-new", now=101)
        self.state.authenticate_session("sid-new", "alice")
        self.state.register_client(
            "sid-new",
            "player-1",
            {
                "userName": "alice",
                "deviceSessionId": "device:player-1",
                "roles": ["player"],
            },
            now=101,
        )
        new_snapshot = self.state.get_current_physical_generation(
            "alice",
            "player-1",
            "device:player-1",
        )

        self.assertEqual(new_snapshot["sid"], "sid-new")
        self.assertNotEqual(
            old_snapshot["connectionNonce"],
            new_snapshot["connectionNonce"],
        )
        self.assertFalse(
            self.state.matches_current_physical_generation(
                old_snapshot["userName"],
                old_snapshot["clientId"],
                old_snapshot["deviceSessionId"],
                old_snapshot["sid"],
                old_snapshot["connectionNonce"],
                old_snapshot["connectionEpoch"],
            )
        )
        self.assertTrue(
            self.state.matches_current_physical_generation(
                new_snapshot["userName"],
                new_snapshot["clientId"],
                new_snapshot["deviceSessionId"],
                new_snapshot["sid"],
                new_snapshot["connectionNonce"],
                new_snapshot["connectionEpoch"],
            )
        )

    def test_unregister_invalidates_current_physical_generation(self):
        self._register_authenticated_client()
        snapshot = self.state.get_current_physical_generation(
            "alice",
            "player-1",
            "device:player-1",
        )
        self.state.unregister_session("sid-1")

        self.assertIsNone(
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
            )
        )
        self.assertFalse(
            self.state.matches_current_physical_generation(
                snapshot["userName"],
                snapshot["clientId"],
                snapshot["deviceSessionId"],
                snapshot["sid"],
                snapshot["connectionNonce"],
                snapshot["connectionEpoch"],
            )
        )

    def test_connection_limits_are_checked_atomically(self):
        start = threading.Barrier(3)
        registered = []

        def register(sid):
            start.wait()
            registered.append(
                self.state.try_register_session(
                    sid,
                    "192.0.2.1",
                    max_unauthenticated=1,
                    now=100,
                )
                is not None
            )

        threads = [
            threading.Thread(target=register, args=("sid-%d" % index,))
            for index in range(2)
        ]
        for thread in threads:
            thread.start()
        start.wait()
        for thread in threads:
            thread.join(1)

        self.assertEqual(sorted(registered), [False, True])

        accepted_sid = next(iter(self.state._sessions))
        self.state.register_session("sid-other", remote_address="192.0.2.2", now=100)
        auth_start = threading.Barrier(3)
        authenticated = []

        def authenticate(sid):
            auth_start.wait()
            authenticated.append(
                self.state.try_authenticate_session(
                    sid,
                    "alice",
                    max_authenticated=1,
                )
                is not None
            )

        auth_threads = [
            threading.Thread(target=authenticate, args=(sid,))
            for sid in (accepted_sid, "sid-other")
        ]
        for thread in auth_threads:
            thread.start()
        auth_start.wait()
        for thread in auth_threads:
            thread.join(1)

        self.assertEqual(sorted(authenticated), [False, True])

    def test_double_handoff_start_has_one_atomic_winner(self):
        start = threading.Barrier(3)
        results = []  # type: List[Tuple[str, Optional[str]]]

        def create_handoff(index: int) -> None:
            start.wait()
            try:
                handoff = self.state.create_playback_handoff(
                    "handoff-%d" % index,
                    "request-%d" % index,
                    "context-1",
                    "alice",
                    "source-1",
                    "target-%d" % index,
                    1,
                    2,
                    {"handoffControlVersion": 2},
                    prepare_id="prepare-%d" % index,
                    origin_client_id="controller-%d" % index,
                    now=100,
                )
                results.append(("accepted", handoff["handoffId"]))
            except PlaybackAuthorityMismatchError:
                results.append(("conflict", None))

        threads = [
            threading.Thread(target=create_handoff, args=(index,))
            for index in range(2)
        ]
        for thread in threads:
            thread.start()
        start.wait()
        for thread in threads:
            thread.join(1)

        self.assertEqual(
            sorted(result[0] for result in results),
            ["accepted", "conflict"],
        )
        winner_id = next(
            handoff_id
            for result, handoff_id in results
            if result == "accepted"
        )
        self.assertEqual(
            self.state.get_playback_handoff(winner_id)["status"],
            "preparing",
        )

    def test_touch_session_updates_client_last_seen(self):
        self.state.register_session("sid-1", now=100)
        self.state.authenticate_session("sid-1", "alice")
        self.state.register_client(
            "sid-1",
            "player-1",
            {
                "userName": "alice",
                "deviceName": "Living Room",
                "roles": ["player"],
                "sessionId": "sess-1",
            },
            now=100,
        )

        self.state.touch_session("sid-1", now=180)

        client = self.state.get_client("player-1")
        self.assertEqual(client["lastSeenAt"], 180)
        self.assertEqual(len(self.state.list_clients(stale_after_seconds=90, now=260)), 1)

    def test_list_clients_prunes_stale_client(self):
        self.state.register_session("sid-1", now=100)
        self.state.authenticate_session("sid-1", "alice")
        self.state.register_client(
            "sid-1",
            "player-1",
            {
                "userName": "alice",
                "deviceName": "Living Room",
                "roles": ["player"],
                "sessionId": "sess-1",
            },
            now=100,
        )

        clients = self.state.list_clients(stale_after_seconds=90, now=191)

        self.assertEqual(clients, [])
        self.assertIsNone(self.state.get_sid_for_client("player-1"))
        self.assertIsNone(self.state.get_client_for_sid("sid-1"))

    def test_stale_prune_waits_for_generation_lifecycle_lock(self):
        self._register_authenticated_client()
        self.state._clients[("alice", "player-1")]["lastSeenAt"] = 1

        prune_started = threading.Event()
        prune_finished = threading.Event()

        def prune():
            prune_started.set()
            self.state.prune_stale_clients(stale_after_seconds=5, now=10)
            prune_finished.set()

        thread = threading.Thread(target=prune)
        with MODULE.strictPhysicalGenerationLockSet(
            (("alice", "player-1"),)
        ):
            thread.start()
            self.assertTrue(prune_started.wait(1))
            self.assertFalse(prune_finished.is_set())
            self.assertIsNotNone(
                self.state.get_current_physical_generation(
                    "alice",
                    "player-1",
                    "device:player-1",
                )
            )

        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertTrue(prune_finished.is_set())
        self.assertIsNone(
            self.state.get_current_physical_generation(
                "alice",
                "player-1",
                "device:player-1",
            )
        )

    def test_different_generation_keys_can_progress_in_parallel(self):
        for client_id in ("player-1", "player-2"):
            self._register_authenticated_client(client_id=client_id)

        entered = threading.Barrier(2)
        finished = []

        def hold(client_id):
            with MODULE.strictPhysicalGenerationLockSet(
                (("alice", client_id),)
            ):
                entered.wait(1)
                finished.append(client_id)

        threads = [
            threading.Thread(target=hold, args=(client_id,))
            for client_id in ("player-1", "player-2")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(1)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(set(finished), {"player-1", "player-2"})

    def test_playback_context_authority_and_device_feedback_are_separate(self):
        context = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1"],
            source_client_id="phone-1",
            user_name="alice",
            now=10,
        )
        self.assertEqual(context["authorityClientId"], "phone-1")
        self.assertEqual(context["authorityDeviceSessionId"], "root:phone")

        updated_context, authoritative = self.state.apply_authority_playback_update(
            "playback:alice:main",
            "root:phone",
            "phone-1",
            "alice",
            {"state": "playing", "trackId": "song-1", "positionMs": 100},
            now=11,
        )
        self.assertTrue(authoritative)
        self.assertEqual(updated_context["positionMs"], 100)

        pc_feedback = self.state.record_device_playback_state(
            "playback:alice:main",
            "root:pc",
            "pc-1",
            "alice",
            {"state": "playing", "trackId": "song-1", "positionMs": 999},
            is_authority=False,
            now=12,
        )
        unchanged_context, authoritative = self.state.apply_authority_playback_update(
            "playback:alice:main",
            "root:pc",
            "pc-1",
            "alice",
            {"state": "playing", "trackId": "song-1", "positionMs": 999},
            now=12,
        )

        self.assertFalse(authoritative)
        self.assertEqual(unchanged_context["authorityClientId"], "phone-1")
        self.assertEqual(unchanged_context["positionMs"], 100)
        self.assertEqual(pc_feedback["positionMs"], 999)

    def test_playback_context_queue_uses_strict_snapshot_cursors(self):
        initial = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1"],
            source_client_id="phone-1",
            user_name="alice",
            now=10,
        )
        self.assertEqual(initial["state"], "paused")
        self.assertEqual(initial["queueRevision"], 1)
        self.assertEqual(initial["controlVersion"], 1)
        self.assertEqual(initial["version"], 1)
        self.assertEqual(initial["epoch"], 1)

        queue_only = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1", "song-2"],
            source_client_id="phone-1",
            user_name="alice",
            now=11,
        )
        self.assertEqual(queue_only["queueRevision"], 2)
        self.assertEqual(queue_only["controlVersion"], 1)
        self.assertEqual(queue_only["version"], 2)
        self.assertEqual(queue_only["epoch"], 1)

        position = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1", "song-2"],
            position_ms=500,
            source_client_id="phone-1",
            user_name="alice",
            now=12,
        )
        self.assertEqual(position["queueRevision"], 3)
        self.assertEqual(position["controlVersion"], 2)
        self.assertEqual(position["version"], 3)
        self.assertEqual(position["epoch"], 1)
        self.assertEqual(position["positionSampledAtServerMs"], 12000)

        cleared = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            [],
            source_client_id="phone-1",
            user_name="alice",
            now=13,
        )
        self.assertEqual(cleared["state"], "idle")
        self.assertEqual(cleared["positionMs"], 0)
        self.assertIsNone(cleared["trackId"])
        self.assertEqual(cleared["queueRevision"], 4)
        self.assertEqual(cleared["controlVersion"], 3)
        self.assertEqual(cleared["version"], 4)
        self.assertEqual(cleared["epoch"], 1)

        rebound = self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone-reconnected",
            [],
            source_client_id="phone-1",
            user_name="alice",
            now=14,
        )
        self.assertEqual(
            rebound["authorityDeviceSessionId"],
            "root:phone-reconnected",
        )
        self.assertEqual(rebound["queueRevision"], 5)
        self.assertEqual(rebound["controlVersion"], 4)
        self.assertEqual(rebound["version"], 5)
        self.assertEqual(rebound["epoch"], 2)

    def test_authority_device_volume_does_not_update_playback_context_volume(self):
        self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1"],
            source_client_id="phone-1",
            user_name="alice",
            now=10,
        )

        updated_context, authoritative = self.state.apply_authority_playback_update(
            "playback:alice:main",
            "root:phone",
            "phone-1",
            "alice",
            {
                "state": "playing",
                "trackId": "song-1",
                "positionMs": 100,
                "volume": 65,
            },
            now=11,
        )
        device_state = self.state.record_device_playback_state(
            "playback:alice:main",
            "root:phone",
            "phone-1",
            "alice",
            {
                "state": "playing",
                "trackId": "song-1",
                "positionMs": 100,
                "volume": 65,
                "muted": True,
                "outputDeviceId": "dac-1",
                "audioDeviceName": "USB DAC",
            },
            is_authority=True,
            now=11,
        )

        self.assertTrue(authoritative)
        self.assertIsNone(updated_context["volume"])
        self.assertNotIn("muted", updated_context)
        self.assertNotIn("outputDeviceId", updated_context)
        self.assertNotIn("audioDeviceName", updated_context)
        self.assertEqual(device_state["volume"], 65)
        self.assertTrue(device_state["muted"])
        self.assertEqual(device_state["outputDeviceId"], "dac-1")
        self.assertEqual(device_state["audioDeviceName"], "USB DAC")

        logical_context, authoritative = self.state.apply_authority_playback_update(
            "playback:alice:main",
            "root:phone",
            "phone-1",
            "alice",
            {
                "state": "playing",
                "trackId": "song-1",
                "positionMs": 100,
                "logicalVolume": 40,
            },
            now=12,
        )

        self.assertTrue(authoritative)
        self.assertEqual(logical_context["volume"], 40)

    def test_online_device_volume_state_is_sequence_checked_and_cleared(self):
        self.state.register_session("sid-1")
        self.state.authenticate_session("sid-1", "alice")
        self.state.register_client(
            "sid-1",
            "phone-1",
            {
                "userName": "alice",
                "deviceSessionId": "device:phone-1",
                "deviceName": "Phone",
                "roles": ["player"],
            },
        )
        nonce = self.state.get_session("sid-1")["connectionNonce"]

        first, created = self.state.record_strict_device_volume_state(
            "alice",
            "phone-1",
            "device:phone-1",
            {"volume": 65, "clientSeq": 1},
            nonce,
            now=10,
        )
        replay, replay_created = self.state.record_strict_device_volume_state(
            "alice",
            "phone-1",
            "device:phone-1",
            {"volume": 65, "clientSeq": 1},
            nonce,
            now=11,
        )

        self.assertTrue(created)
        self.assertFalse(replay_created)
        self.assertEqual(replay, first)
        self.assertEqual(first["serverUpdatedAtMs"], 10000)
        self.assertEqual(
            self.state.get_device_volume_state(
                "alice", "phone-1", "device:phone-1"
            )["volume"],
            65,
        )

        with self.assertRaises(ClientSeqStaleError):
            self.state.record_strict_device_volume_state(
                "alice",
                "phone-1",
                "device:phone-1",
                {"volume": 70, "clientSeq": 1},
                nonce,
            )

        self.state.unregister_session("sid-1")
        self.assertIsNone(
            self.state.get_device_volume_state(
                "alice", "phone-1", "device:phone-1"
            )
        )

    def test_authority_playback_update_can_require_existing_context(self):
        context, authoritative = self.state.apply_authority_playback_update(
            "playback:alice:missing",
            "root:phone",
            "phone-1",
            "alice",
            {"state": "playing", "trackId": "song-1", "positionMs": 100},
            create_if_missing=False,
            now=11,
        )

        self.assertIsNone(context)
        self.assertFalse(authoritative)
        self.assertIsNone(self.state.get_playback_context("playback:alice:missing"))

    def test_transfer_playback_authority_keeps_playback_context_id(self):
        self.state.update_playback_context_queue(
            "playback:alice:main",
            "root:phone",
            ["song-1"],
            source_client_id="phone-1",
            user_name="alice",
            now=10,
        )

        transferred = self.state.transfer_playback_authority(
            "playback:alice:main",
            "phone-1",
            "pc-1",
            target_device_session_id="root:pc",
            expected_control_version=1,
            playback_state={
                "state": "playing",
                "trackId": "song-1",
                "positionMs": 200,
                "volume": 70,
            },
            origin_client_id="controller-1",
            now=11,
        )

        self.assertEqual(transferred["playbackContextId"], "playback:alice:main")
        self.assertEqual(transferred["authorityClientId"], "pc-1")
        self.assertEqual(transferred["authorityDeviceSessionId"], "root:pc")
        self.assertEqual(transferred["originClientId"], "controller-1")
        self.assertEqual(transferred["controlVersion"], 2)
        self.assertEqual(transferred["positionMs"], 200)
        self.assertIsNone(transferred["volume"])

        with self.assertRaises(PlaybackAuthorityMismatchError):
            self.state.transfer_playback_authority(
                "playback:alice:main",
                "phone-1",
                "tablet-1",
            )

    def test_handoff_request_id_is_scoped_by_user(self):
        alice_handoff = self.state.create_playback_handoff(
            "handoff-alice",
            "request-1",
            "playback:alice:main",
            "alice",
            "alice-phone",
            "alice-pc",
            1,
            2,
            {},
            now=10,
        )
        bob_handoff = self.state.create_playback_handoff(
            "handoff-bob",
            "request-1",
            "playback:bob:main",
            "bob",
            "bob-phone",
            "bob-pc",
            1,
            2,
            {},
            now=11,
        )

        self.assertEqual(alice_handoff["handoffId"], "handoff-alice")
        self.assertEqual(bob_handoff["handoffId"], "handoff-bob")
        self.assertEqual(
            self.state.get_playback_handoff_by_request(
                "alice",
                "alice-phone",
                "request-1",
            )["handoffId"],
            "handoff-alice",
        )
        self.assertEqual(
            self.state.get_playback_handoff_by_request(
                "bob",
                "bob-phone",
                "request-1",
            )["handoffId"],
            "handoff-bob",
        )

    def test_handoff_request_id_is_scoped_by_origin_client(self):
        first_handoff = self.state.create_playback_handoff(
            "handoff-controller-1",
            "request-1",
            "playback:alice:main",
            "alice",
            "alice-phone",
            "alice-pc",
            1,
            2,
            {},
            origin_client_id="controller-1",
            now=10,
        )
        second_handoff = self.state.create_playback_handoff(
            "handoff-controller-2",
            "request-1",
            "playback:alice:other",
            "alice",
            "alice-tablet",
            "alice-speaker",
            1,
            2,
            {},
            origin_client_id="controller-2",
            now=11,
        )

        self.assertEqual(first_handoff["originClientId"], "controller-1")
        self.assertEqual(second_handoff["originClientId"], "controller-2")
        self.assertEqual(
            self.state.get_playback_handoff_by_request(
                "alice",
                "controller-1",
                "request-1",
            )["handoffId"],
            "handoff-controller-1",
        )
        self.assertEqual(
            self.state.get_playback_handoff_by_request(
                "alice",
                "controller-2",
                "request-1",
            )["handoffId"],
            "handoff-controller-2",
        )

    def test_strict_follow_source_disconnect_preserves_relationship_until_cleanup(self):
        self._register_authenticated_client(
            sid="sid-source",
            client_id="source-1",
            device_session_id="device:source-1",
        )
        self._register_authenticated_client(
            sid="sid-follower",
            client_id="follower-1",
            device_session_id="device:follower-1",
        )
        self.state.start_follow_relationship(
            "follower-1",
            "device:follower-1",
            "source-1",
            "alice",
            source_playback_context_id="context-source",
            now=100,
        )

        self.state.unregister_session("sid-source")
        self.assertTrue(
            self.state.get_follow_relationship("follower-1")["active"]
        )

        removed = self.state.remove_follow_relationship("follower-1")
        self.assertEqual(removed["sourcePlaybackContextId"], "context-source")
        self.assertIsNone(
            self.state.get_follow_relationship(
                "follower-1",
                active_only=False,
            )
        )

    def test_stale_prune_callback_runs_before_generation_is_removed(self):
        self._register_authenticated_client(
            sid="sid-stale",
            client_id="stale-1",
            device_session_id="device:stale-1",
        )
        callback_observations = []

        def before_remove(client, session):
            callback_observations.append(
                (
                    client["clientId"],
                    session["connectionNonce"],
                    self.state.get_sid_for_client(
                        client["clientId"],
                        user_name=client["userName"],
                    ),
                )
            )

        removed = self.state.prune_stale_clients(
            stale_after_seconds=10,
            now=111,
            pre_remove_callback=before_remove,
        )

        self.assertEqual(len(removed), 1)
        self.assertEqual(callback_observations[0][0], "stale-1")
        self.assertIsInstance(callback_observations[0][1], str)
        self.assertEqual(callback_observations[0][2], "sid-stale")
        self.assertIsNone(
            self.state.get_sid_for_client("stale-1", user_name="alice")
        )

    def test_create_prepare_supersedes_existing_prepare_for_timeline(self):
        first = self.state.create_prepare(
            "prepare-1",
            "player.play",
            "timeline-1",
            ["player-1"],
            ["player-1"],
            1,
            {"timelineId": "timeline-1"},
            1000,
            2000,
        )
        self.assertEqual(first["status"], "preparing")

        second = self.state.create_prepare(
            "prepare-2",
            "player.play",
            "timeline-1",
            ["player-1"],
            ["player-1"],
            2,
            {"timelineId": "timeline-1"},
            1100,
            2100,
        )

        self.assertEqual(second["status"], "preparing")
        self.assertEqual(self.state.get_prepare("prepare-1")["status"], "superseded")
        self.assertEqual(self.state.get_prepare("prepare-2")["status"], "preparing")

    def test_restart_restore_discards_all_transient_profile_state(self):
        self.state.start_follow_relationship(
            "follower-1",
            "device:follower-1",
            "source-1",
            "alice",
            source_playback_context_id="context-1",
            now=1,
        )
        self.state.create_playback_handoff(
            "handoff-1",
            "handoff-request-1",
            "context-1",
            "alice",
            "source-1",
            "target-1",
            1,
            2,
            {"handoffControlVersion": 2},
            prepare_id="prepare-1",
            origin_client_id="controller-1",
            now=1,
        )
        self.state.create_prepare(
            "prepare-1",
            "playback.handoff.start",
            "context-1",
            ["target-1"],
            ["target-1"],
            2,
            {"playbackContextId": "context-1"},
            1000,
            2000,
        )
        self.state.restore_strict_playback_contexts([])

        self.assertIsNone(self.state.get_follow_relationship("follower-1"))
        self.assertIsNone(self.state.get_playback_handoff("handoff-1"))
        self.assertIsNone(self.state.get_prepare("prepare-1"))


    def test_re_registering_same_client_id_keeps_latest_session_mapping(self):
        self.state.register_session("sid-1")
        self.state.authenticate_session("sid-1", "root")
        self.state.register_client(
            "sid-1",
            "controller-1",
            {
                "userName": "root",
                "deviceName": "Phone Remote",
                "roles": ["controller"],
                "sessionId": "root:living-room",
            },
        )

        self.state.register_session("sid-2")
        self.state.authenticate_session("sid-2", "root")
        self.state.register_client(
            "sid-2",
            "controller-1",
            {
                "userName": "root",
                "deviceName": "Phone Remote",
                "roles": ["controller"],
                "sessionId": "root:living-room",
            },
        )

        session_info, removed = self.state.unregister_session("sid-1")
        self.assertEqual(session_info["userName"], "root")
        self.assertIsNone(removed)
        self.assertEqual(self.state.get_sid_for_client("controller-1"), "sid-2")
        self.assertIsNotNone(self.state.get_client_for_sid("sid-2"))

    def test_playback_context_subscriptions_are_tracked_and_cleared(self):
        self.state.register_session("sid-1")
        self.state.authenticate_session("sid-1", "root")
        self.state.subscribe_playback_context("sid-1", "playback:root:main")
        self.state.subscribe_playback_context("sid-1", "playback:root:bedroom")

        subscribers = self.state.list_playback_context_subscribers(
            "playback:root:main",
            user_name="root",
        )
        self.assertEqual(subscribers, ["sid-1"])

        remaining = self.state.unsubscribe_playback_context("sid-1", "playback:root:main")
        self.assertEqual(remaining, ["playback:root:bedroom"])
        self.assertEqual(
            self.state.list_playback_context_subscribers(
                "playback:root:main",
                user_name="root",
            ),
            [],
        )

        self.state.unregister_session("sid-1")
        self.assertEqual(
            self.state.list_playback_context_subscribers(
                "playback:root:bedroom",
                user_name="root",
            ),
            [],
        )

    def test_close_playback_context_updates_state_and_clears_subscriptions(self):
        context, created = self.state.create_playback_context(
            "playback:root:main",
            "root:phone",
            "root",
            "phone-1",
            queue_song_ids=["song-1"],
            current_index=0,
            position_ms=1000,
            now=10,
        )
        self.assertTrue(created)
        self.assertEqual(context["state"], "stopped")

        self.state.register_session("sid-1")
        self.state.authenticate_session("sid-1", "root")
        self.state.subscribe_playback_context("sid-1", "playback:root:main")

        closed = self.state.close_playback_context(
            "playback:root:main",
            updated_by_client_id="phone-1",
            now=11,
        )
        cleared = self.state.clear_playback_context_subscriptions("playback:root:main")

        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["originClientId"], "phone-1")
        self.assertEqual(closed["controlVersion"], 1)
        self.assertEqual(closed["version"], 1)
        self.assertEqual(cleared, 1)
        self.assertEqual(
            self.state.list_playback_context_subscribers(
                "playback:root:main",
                user_name="root",
            ),
            [],
        )
