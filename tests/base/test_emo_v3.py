"""R6.1 protocol vectors, Socket.IO integration, ordering and failure injection."""

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path

from supysonic.db import release_database
from supysonic.emo.v3_contract import (
    COMMAND_FIELDS, MAX_BYTES, MAX_ITEMS, PAGE_SIZE, PROTOCOL, REQUESTS, Rejected, snapshot, validate_request,
)
from supysonic.emo.v3_runtime import Account, Client
from supysonic.emo.v3_sync import SyncStore
from supysonic.emo.ws import begin_shutdown, playback_devices_v3, socketio
from supysonic.managers.user import UserManager
from supysonic.web import create_application
from tests.testbase import TestConfig


VECTORS = json.loads((Path(__file__).resolve().parents[2] / "specs" /
                      "emosonic_v3_examples.json").read_text("utf-8"))


def msg(action, payload, rid="request"):
    kind = "state" if action == "device.state.report" else REQUESTS[action][0]
    return dict(type=kind, action=action, payload=payload, requestId=rid)


def player(name):
    return Client("sid-" + name, dict(VECTORS["register"], clientId=name,
                                     deviceSessionId="session-" + name))


def sample(c, **kwargs):
    data = deepcopy(VECTORS["snapshot"])
    data.update(c.ref)
    data.update(kwargs)
    return data


class TestProtocol(unittest.TestCase):
    def test_receipt_budget_remains_bounded_independently_of_normal_traffic(self):
        from supysonic.emo.strict_v2_safety import StrictV2Safety

        safety = StrictV2Safety(lambda: 0.0)
        safety.configure({"emo_strict_requests_per_connection_per_minute": 1})
        for action, kind in (("command.result", "receipts"), ("device.state.report", "baselines")):
            self.assertIsNone(safety.check_rate_limit("a", action, rate_class=kind))
            self.assertEqual(safety.check_rate_limit("a", action, rate_class=kind), 60000)
        self.assertIsNone(safety.check_rate_limit("a", "device.list"))
        self.assertEqual(safety.check_rate_limit("a", "device.list"), 60000)

    def test_shared_action_dictionary_matches_executable_validators(self):
        spec = json.loads((Path(__file__).resolve().parents[2] / "specs" /
                           "emosonic_v3_wire.json").read_text("utf-8"))
        self.assertEqual(spec["protocolVersion"], PROTOCOL)
        limits = spec["limits"]
        self.assertEqual((limits["messageBytes"], limits["queueItems"], limits["pageItems"]),
                         (MAX_BYTES, MAX_ITEMS, PAGE_SIZE))
        self.assertEqual(set(spec["routedCommands"]) - {"common"}, set(COMMAND_FIELDS))
        self.assertEqual(set(spec["requests"]) | set(COMMAND_FIELDS), set(REQUESTS) | {"device.state.report"})
        for action, (kind, _, _) in REQUESTS.items():
            if action not in COMMAND_FIELDS:
                self.assertEqual(spec["requests"][action][0], kind)
        with self.assertRaisesRegex(Rejected, "too_large"):
            validate_request(msg("queue.append", dict(target=player("speaker").target,
                                                        commandId="large", songIds=["a"] * (MAX_ITEMS + 1))))

    def test_shared_samples(self):
        for key in ("register", "controllerRegister"):
            validate_request(msg("device.register", VECTORS[key]))
        for key in ("version", "malformedCapabilities", "extraCapability"):
            with self.assertRaises(Rejected):
                validate_request(msg("device.register", VECTORS["invalid"][key]))
        speaker = player("speaker")
        first = snapshot(VECTORS["snapshot"], speaker.ref)
        self.assertEqual(snapshot(VECTORS["progress"], speaker.ref, first)["positionMs"], 75000)
        self.assertEqual(snapshot(VECTORS["idle"], player("phone").ref)["currentIndex"], -1)
        for key in ("badQueue", "wrongOriginal", "wrongIndex"):
            with self.assertRaises(Rejected):
                snapshot(VECTORS["invalid"][key], speaker.ref)
        with self.assertRaises(Rejected):
            validate_request(msg("queue.clear", VECTORS["invalid"]["clearAllWithAnchor"]))
        for action, key in (("queue.clear", "keep"), ("queue.reorder", "reorder"),
                            ("handoff.start", "start"), ("handoff.complete", "complete")):
            validate_request(msg(action, VECTORS[key]))

    def test_closed_wire_rejects_source_execution_identity_or_start_timestamp(self):
        with self.assertRaises(Rejected):
            snapshot(dict(VECTORS["snapshot"], sourceRunId="local"), player("speaker").ref)
        with self.assertRaises(Rejected):
            validate_request(msg("handoff.complete", dict(VECTORS["complete"], startedAtMs=1)))
        with self.assertRaises(Rejected):
            validate_request(msg("device.register", dict(
                VECTORS["controllerRegister"], capabilities=VECTORS["register"]["capabilities"]
            )))
        with self.assertRaisesRegex(Rejected, "not_supported"):
            validate_request(dict(msg("device.register", VECTORS["invalid"]["version"]),
                                  type="device", timestamp=0))


class SocketFixture:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.scratch = temp.name
        self.addCleanup(temp.cleanup)
        config = TestConfig(False, False)
        config.BASE["database_uri"] = "sqlite:///" + os.path.join(temp.name, "isolated.sqlite")
        config.WEBAPP.update(cache_dir=temp.name, mount_emosonic=True,
                             emo_strict_v2_core_enabled=True, emo_strict_v2_handoff_enabled=True,
                             emo_strict_v2_broadcast_enabled=True)
        self.app = create_application(config)
        self.addCleanup(release_database)
        self.addCleanup(self.shutdown)
        for name in ("alice", "bob"):
            UserManager.add(name, "test-secret")

    def shutdown(self):
        with self.app.app_context():
            begin_shutdown()

    def call(self, client, action, data, **extra):
        client.emit("message", dict(msg(action, data), **extra), namespace="/emo")
        messages = [e["args"] for e in client.get_received("/emo") if e["name"] == "message"]
        replies = [m[0] if isinstance(m, list) else m for m in messages]
        return next(m for m in replies if m.get("requestId") == "request")

    def connect(self, user="alice"):
        c = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.app.test_client())
        auth = self.call(c, "auth.login", {"u": user, "p": "test-secret"})
        self.assertEqual(auth["payload"], {"action": "auth.login", "authenticated": True, "userName": user})
        self.assertTrue(auth["connectionNonce"])
        return c

class TestSocket(SocketFixture, unittest.TestCase):
    def test_dispatched_result_has_its_own_bounded_budget(self):
        from supysonic.emo.ws import safety

        speaker, picker = self.connect(), self.connect()
        self.call(speaker, "device.register", player("speaker").profile)
        self.call(picker, "device.register", VECTORS["controllerRegister"])
        self.call(speaker, "device.state.report", VECTORS["snapshot"])
        # Fill only the speaker's request budget, without issuing any extra
        # player commands or depending on timing in a large integration run.
        safety.configure({"emo_strict_requests_per_connection_per_minute": 1})
        self.addCleanup(safety.configure, {})
        self.assertEqual(self.call(speaker, "device.list", {})["action"], "system.ack")
        cmd = dict(target=player("speaker").target, commandId="now")
        self.call(picker, "playback.pause", cmd)
        reply = dict(commandId="now", source=player("ha").ref, success=True)
        self.assertEqual(self.call(speaker, "command.result", dict(reply, commandId="old"))[
            "payload"]["code"], "rate_limited")
        self.assertEqual(self.call(speaker, "command.result", reply)["action"], "system.ack")
        self.assertEqual(self.call(speaker, "command.result", reply)["payload"]["code"], "rate_limited")
        self.assertEqual(self.call(speaker, "device.list", {})["payload"]["code"], "rate_limited")

    def test_new_membership_can_report_its_first_full_state_after_progress_limit(self):
        from supysonic.emo.ws import safety

        speaker, pc = self.connect(), self.connect()
        self.call(speaker, "device.register", player("speaker").profile)
        self.call(pc, "device.register", player("pc").profile)
        self.call(speaker, "device.state.report", VECTORS["snapshot"])
        safety.configure({"emo_strict_passive_feedbacks_per_connection_per_second": 1},
                         time_fn=lambda: 42.0)
        self.addCleanup(safety.configure, {}, time.monotonic)
        self.assertEqual(self.call(speaker, "device.state.report", VECTORS["progress"])["action"],
                         "system.ack")
        account = self.app.extensions["emo_v3"].accounts["alice"]
        group = VECTORS["group"]
        account.groups.commit({group["groupId"]: group}, {})
        anchor = dict(VECTORS["snapshot"], stateSeq=55, syncGroupId=group["groupId"],
                      syncRole="leader", groupRev=group["groupRev"])
        self.assertEqual(self.call(speaker, "device.state.report", dict(anchor, groupRev=9))[
            "payload"]["code"], "rate_limited")
        self.assertEqual(self.call(speaker, "device.state.report", anchor)["action"], "system.ack")
        repeated = self.call(speaker, "device.state.report", dict(anchor, stateSeq=56))
        self.assertEqual(repeated["payload"]["code"], "rate_limited")

    def test_browser_prefix_does_not_exclude_regular_accounts(self):
        from supysonic.emo.browser_auth import BROWSER_OTP_PREFIX
        password = BROWSER_OTP_PREFIX + "regular-fixture"
        UserManager.add("marker", password)
        c = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.app.test_client())
        auth = self.call(c, "auth.login", {"u": "marker", "p": password})
        self.assertEqual(auth["payload"]["userName"], "marker")

    def test_local_playback_proof_uses_control_not_passive_progress_budget(self):
        from supysonic.emo.ws import safety

        speaker, pc = self.connect(), self.connect()
        self.call(speaker, "device.register", player("speaker").profile)
        self.call(pc, "device.register", player("pc").profile)
        self.call(speaker, "device.state.report", VECTORS["snapshot"])
        safety.configure({"emo_strict_passive_feedbacks_per_connection_per_second": 1,
                          "emo_strict_controls_per_connection_per_second": 1}, time_fn=lambda: 42.0)
        self.addCleanup(safety.configure, {}, time.monotonic)
        self.call(speaker, "device.state.report", dict(VECTORS["snapshot"], stateSeq=49,
                                                      playbackStatus="stopped", intentRev=13))
        play = dict(VECTORS["snapshot"], stateSeq=50, intentRev=13, commandId="from-local")
        self.assertEqual(self.call(speaker, "device.state.report", play)["action"], "system.ack")
        for extra in (dict(commandId="repeat"), dict(commandId="new-play", intentRev=14)):
            limited = self.call(speaker, "device.state.report", dict(play, stateSeq=51, **extra))
            self.assertEqual(limited["payload"]["code"], "rate_limited")
        start = dict(commandId="create", leader=player("speaker").ref, members=[player("pc").ref],
                     playCommandId="from-local")
        self.assertEqual(self.call(speaker, "sync.start", start)["payload"]["status"], "preparing")

    def test_registration_provenance_account_isolation_and_replacement(self):
        phone, old, other = self.connect(), self.connect(), self.connect("bob")
        registered = self.call(phone, "device.register", VECTORS["register"])
        self.assertEqual(registered["payload"]["negotiatedCapabilities"], VECTORS["register"]["capabilities"])
        for version in ("2.9.0", "2.10.0", "2.11.0", "2.12.0"):
            failure = self.call(old, "device.register", dict(VECTORS["register"], protocolVersion=version))
            self.assertEqual(failure["payload"]["code"], "not_supported")
        self.assertEqual(self.call(phone, "device.state.report", VECTORS["idle"])["action"], "system.ack")
        self.call(other, "device.register", VECTORS["controllerRegister"])
        self.assertEqual(len(self.call(other, "device.list", {})["payload"]["devices"]), 1)
        replacement = self.call(old, "device.register", VECTORS["register"])
        self.assertNotEqual(replacement["connectionNonce"], registered["connectionNonce"])
        self.assertEqual(self.call(phone, "device.list", {})["payload"]["code"], "unauthorized")
        delayed = self.call(phone, "device.register", VECTORS["register"])
        self.assertEqual(delayed["payload"]["code"], "unauthorized")
        self.assertEqual(self.call(old, "device.list", {})["action"], "system.ack")
        invalid = self.call(old, "device.list", {}, connectionNonce=registered["connectionNonce"],
                            connectionEpoch=registered["connectionEpoch"])
        self.assertEqual(invalid["payload"]["code"], "target_changed")
        with self.app.app_context():
            self.assertEqual(len(playback_devices_v3(None)["devices"]), 2)
            self.assertEqual(len(playback_devices_v3("alice")["devices"]), 1)

    def test_ledger_survives_restart_and_competing_writes_fail_closed(self):
        account = Account("owner", lambda *_: None, SyncStore())
        group, keep = VECTORS["group"], dict(VECTORS["retention"], clientId="away")
        group = dict(group, groupId="other")
        account.groups.commit({"other": group}, {"away": keep})
        restarted = Account("owner", lambda *_: None, SyncStore())
        self.assertEqual(restarted.groups.retained, {"away": keep})
        self.assertEqual(restarted.groups.active, {"other": group})
        restarted.groups.commit({}, {})
        with self.assertRaisesRegex(Rejected, "storage_failed"):
            account.groups.commit({}, {})
        self.assertEqual(SyncStore.load("owner"), (2, {}, {}))
        self.assertFalse(restarted.transfers.moves)

    def test_concurrent_controllers_get_only_one_handoff_play(self):
        clients = [self.connect() for _ in range(4)]
        speaker, phone, control, third = clients
        for c, name in zip(clients, ("speaker", "phone", "control", "third")):
            self.assertEqual(self.call(c, "device.register", player(name).profile)["action"], "system.ack")
        for c, s in ((speaker, VECTORS["snapshot"]), (phone, VECTORS["idle"])):
            self.assertEqual(self.call(c, "device.state.report", s)["action"], "system.ack")
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.call, c, "handoff.start", VECTORS["start"]) for c in (control, third)]
            replies = [future.result()["payload"] for future in calls]
        self.assertEqual({r["status"] for r in replies}, {"sent", "merged"})
        self.assertEqual(replies[0]["handoffId"], replies[1]["handoffId"])
        events = [x["args"] for x in phone.get_received("/emo") if x["name"] == "message"]
        names = [(x[0] if isinstance(x, list) else x)["action"] for x in events]
        self.assertEqual(names.count("handoff.play"), 1)

    def test_unrestored_relations_never_appear_as_complete_empty_membership(self):
        from supysonic.emo.v3_sync import EmoSyncState
        EmoSyncState.create(user_name="alice", revision=1, relations='{"groups":{}}')
        c = self.connect()
        answer = self.call(c, "device.register", VECTORS["register"])
        self.assertEqual(answer["action"], "system.error")
        with self.app.app_context():
            self.assertFalse(playback_devices_v3("alice")["complete"])

    def test_reconnect_replays_complete_membership_before_single_full_sync_anchor(self):
        leader, original = self.connect(), self.connect()
        self.call(leader, "device.register", player("speaker").profile)
        self.call(original, "device.register", player("pc").profile)
        group = VECTORS["group"]
        account = self.app.extensions["emo_v3"].accounts["alice"]
        account.groups.commit({group["groupId"]: group}, {})
        self.call(leader, "device.state.report", dict(
            VECTORS["snapshot"], syncGroupId=group["groupId"], syncRole="leader",
            groupRev=group["groupRev"],
        ))
        original.disconnect(namespace="/emo")
        for session in ("session-pc", "another-pc"):
            c = self.connect()
            profile = dict(player("pc").profile, deviceSessionId=session)
            c.emit("message", msg("device.register", profile), namespace="/emo")
            raw = [packet["args"] for packet in c.get_received("/emo") if packet["name"] == "message"]
            events = [row[0] if isinstance(row, list) else row for row in raw]
            names = [row["action"] for row in events]
            self.assertEqual(names[:2], ["system.ack", "device.list.changed"])
            self.assertTrue(events[1]["payload"]["complete"])
            if session == "session-pc":
                self.assertEqual(names[2:], ["sync.state.push"])
                self.assertEqual(events[2]["payload"]["membershipId"], "m2")
                self.assertEqual(events[2]["payload"]["snapshot"]["queue"], VECTORS["snapshot"]["queue"])
            else:
                self.assertNotIn("sync.state.push", names)
            c.disconnect(namespace="/emo")


class MemoryStore:
    def __init__(self):
        self.saved = 0, {}, {}

    def load(self, user):
        return deepcopy(self.saved)

    def save(self, user, rev, groups, retained):
        self.saved = deepcopy((rev + 1, groups, retained))


class TestPlayback(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.out = []
        self.store = MemoryStore()
        self.account = Account("alice", lambda *args: self.out.append(args), self.store,
                               clock=lambda: self.now, wall=lambda: 1798718400 + self.now)
        self.ha = Client("sid-ha", VECTORS["controllerRegister"])
        self.phone, self.speaker, self.pc, self.room, self.desk = map(
            player, ("phone", "speaker", "pc", "room", "desk")
        )
        self.counter = 0
        self.account.attach(self.ha)
        for c in (self.phone, self.speaker, self.pc, self.room, self.desk):
            self.account.attach(c)
            self.call(c, "device.state.report", VECTORS["idle"] if c is self.phone else sample(c))
        self.out.clear()

    def call(self, client, action, p):
        validate_request(msg(action, p))
        return self.account.handle(client, action, p)

    def command(self, action, actor=None, **p):
        self.counter += 1
        p.setdefault("commandId", str(self.counter))
        return self.call(actor or self.ha, action, p)

    def sent(self, action, client=None):
        return [p for sid, _, name, p in self.out
                if name == action and (not client or sid == client.sid)]

    def report(self, client, **changes):
        state = dict(client.state, stateSeq=client.state["stateSeq"] + 1)
        state.update(changes)
        return self.call(client, "device.state.report", state)

    def group(self, leader, *members, report=True):
        response = self.command("sync.start", leader=leader.ref, members=[c.ref for c in members])
        for c in members:
            prepare = self.sent("sync.prepare", c)[-1]
            self.call(c, "sync.ready", dict(groupId=response["groupId"],
                                           membershipId=prepare["membershipId"], success=True))
        group = self.account.groups.active[response["groupId"]]
        if report:
            self.report(leader, syncGroupId=group["groupId"], syncRole="leader", groupRev=group["groupRev"])
        return group

    @staticmethod
    def ref(group):
        return dict(kind="group", groupId=group["groupId"], groupRev=group["groupRev"])

    def complete(self, op, **params):
        data = dict(VECTORS["complete"], handoffId=op)
        data.update(params)
        return self.call(self.phone, "handoff.complete", data)

    def start(self, **options):
        p = dict(VECTORS["start"])
        p.update(options)
        return self.call(self.ha, "handoff.start", p)["handoffId"]

    def result(self, client, command_id, **fields):
        return self.call(client, "command.result", dict(source=self.ha.ref, commandId=command_id,
                                                       success=True, **fields))

    def test_order_dedup_and_adjacent_absolute_assignments(self):
        for action, cid in (("playback.next", "n1"), ("playback.next", "n2"),
                            ("queue.append", "a1"), ("queue.append", "a1"), ("queue.append", "a2")):
            self.command(action, commandId=cid, target=self.speaker.target,
                         **({"songIds": ["A"]} if action.startswith("queue") else {}))
        self.assertEqual(len(self.sent("playback.next")), 1)
        self.result(self.speaker, "n1")
        self.assertEqual(len(self.sent("playback.next")), 2)
        for cid in ("n2", "a1"):
            self.result(self.speaker, cid)
        self.assertEqual(len(self.sent("queue.append")), 2)
        for pos in range(3):
            self.command("playback.seek", target=self.speaker.target, currentItemId="a2", positionMs=pos)
        self.result(self.speaker, "a2")
        self.assertEqual([p["positionMs"] for p in self.sent("playback.seek")], [2])
        with self.assertRaises(Rejected):
            self.command("queue.append", commandId="a1", target=self.speaker.target, songIds=["C"])

    def test_disconnect_during_emit_abandons_obsolete_device_broadcast(self):
        for observed in ("device.list.changed", "device.state.changed", "device.volume.report"):
            with self.subTest(observed=observed):
                self.setUp()

                def emit(sid, kind, action, data):
                    self.out.append((sid, kind, action, data))
                    if action == observed and self.account.current(self.pc):
                        self.account.detach(self.pc)

                self.account.emit = emit
                if observed == "device.list.changed":
                    self.account.changed()
                elif observed == "device.state.changed":
                    self.report(self.speaker, positionMs=75000)
                else:
                    self.call(self.speaker, observed, dict(self.speaker.ref, volume=42))
                self.assertFalse(self.account.current(self.pc))
                final, = self.sent("device.list.changed", self.desk)
                self.assertEqual(final["revision"], self.account.revision)
                self.assertNotIn("pc", [c["clientId"] for c in final["devices"]])
                self.assertFalse(self.sent(observed, self.pc))

    def test_immediate_queue_anchor_and_clear_all_semantics(self):
        self.command("queue.append", target=self.phone.target, songIds=["A", "A"])
        self.command("queue.insertNext", target=self.phone.target, songIds=["B"])
        self.assertFalse(self.sent("playback.play"))
        self.report(self.speaker, currentIndex=1, currentItemId="b", positionMs=0)
        with self.assertRaisesRegex(Rejected, "item_missing"):
            self.command("queue.clear", target=self.speaker.target, mode="keepCurrent",
                         queueRev=9, currentItemId="a2")
        self.command("queue.clear", target=self.speaker.target, mode="all", queueRev=9)
        with self.assertRaisesRegex(Rejected, "item_missing"):
            self.command("queue.reorder", target=self.speaker.target, itemId="a1", beforeItemId="gone")
        self.assertNotIn("currentItemId", self.sent("queue.clear")[0])

    def test_queued_command_stops_at_registration_or_scope_change(self):
        self.command("playback.next", target=self.speaker.target, commandId="n")
        self.command("queue.clear", target=self.speaker.target, queueRev=9, mode="all")
        self.group(self.speaker, self.pc)
        self.result(self.speaker, "n")
        self.assertFalse(self.sent("queue.clear"))
        self.command("playback.next", target=self.room.target)
        self.command("queue.append", target=self.room.target, songIds=["S"])
        self.account.attach(Client("replacement", self.room.profile))
        self.assertFalse(self.sent("queue.append"))

    def test_thousand_items_progress_and_versioned_pages(self):
        items = [{"itemId": str(i), "songId": "A"} for i in range(1000)]
        self.report(self.speaker, queue=items, queueRev=10, intentRev=13, currentIndex=0,
                    currentItemId="0", originalItemIds=[i["itemId"] for i in items])
        query = dict(target=self.speaker.target, queueRev=10, limit=500)
        first = self.call(self.ha, "device.list", query)
        last = self.call(self.ha, "device.list", dict(query, offset=500))
        for invalid in (dict(query, queueRev=9), dict(query, limit=501),
                        dict(target=self.speaker.target, offset=500)):
            with self.assertRaises(Rejected):
                self.call(self.ha, "device.list", invalid)
        self.assertFalse(first["complete"])
        self.assertTrue(last["complete"])
        self.assertEqual(first["snapshot"]["queue"] + last["snapshot"]["queue"], items)
        progress = dict(VECTORS["progress"], queueRev=10, stateSeq=48, intentRev=13, currentItemId="0")
        self.call(self.speaker, "device.state.report", progress)
        self.call(self.speaker, "device.state.report", dict(progress, stateSeq=49))
        self.assertNotIn("queue", self.sent("device.state.changed", self.ha)[-1])
        self.assertEqual(len(self.sent("device.state.changed", self.ha)), 2)
        with self.assertRaises(Rejected):
            self.call(self.speaker, "device.state.report", dict(progress, stateSeq=50, queueRev=11))
        self.assertEqual(len(self.sent("device.state.request")), 1)
        with self.assertRaises(Rejected):
            self.call(self.speaker, "device.state.report", progress)
        self.assertEqual(self.speaker.state["queue"], items)

    def test_volume_separate_from_playback_and_controller_role(self):
        self.command("device.volume.set", target=self.phone.target, volume=0)
        self.call(self.phone, "device.volume.report", dict(self.phone.ref, volume=0, stateSeq=8))
        with self.assertRaises(Rejected):
            self.call(self.phone, "device.volume.report", dict(self.phone.ref, volume=50, stateSeq=7))
        self.assertEqual(self.phone.summary()["state"]["volume"], 0)
        self.assertEqual(self.phone.summary()["state"]["volumeSeq"], 8)
        with self.assertRaisesRegex(Rejected, "capability_unavailable"):
            self.command("queue.append", target=self.ha.target, songIds=["A"])

    def test_same_command_id_on_two_controllers_is_not_deduplicated(self):
        for actor in (self.ha, self.room):
            self.command("queue.append", actor=actor, commandId="1",
                         target=self.speaker.target, songIds=["C"])
        self.result(self.speaker, "1")
        self.assertEqual([cmd["source"] for cmd in self.sent("queue.append")], [self.ha.ref, self.room.ref])
        with self.assertRaises(Rejected):
            self.result(self.speaker, "1")
        self.call(self.speaker, "command.result", dict(source=self.room.ref, commandId="1", success=True))
        self.assertNotIn(self.speaker, self.account.commands)

    def test_c11_merge_while_waiting_and_after_dispatch(self):
        self.now = 6
        op = self.start()
        self.assertFalse(self.sent("handoff.play"))
        repeat = dict(VECTORS["start"], commandId="other")
        self.assertEqual(self.call(self.room, "handoff.start", repeat)["handoffId"], op)
        self.report(self.phone)
        self.assertEqual(len(self.sent("device.state.request", self.speaker)), 1)
        with self.assertRaisesRegex(Rejected, "busy"):
            self.start(commandId="conflict", target=self.pc.target)
        self.report(self.speaker, currentItemId="a1", currentIndex=0)
        self.assertEqual(self.start(commandId="extra"), op)
        self.assertEqual(len(self.sent("handoff.play")), 1)
        self.assertFalse(self.sent("handoff.play", self.pc))
        self.assertEqual(self.sent("handoff.play")[0]["snapshot"]["currentItemId"], "a1")
        self.complete(op, success=False, playing=False, saveResult="failed", snapshot=VECTORS["idle"])
        self.start(commandId="new", target=self.pc.target)
        self.assertEqual(len(self.sent("handoff.play", self.pc)), 1)

    def test_c12_independent_deadline_and_single_release(self):
        op = self.start()
        self.now = 8.1
        self.report(self.speaker, currentItemId="a1", currentIndex=0, positionMs=200)
        self.complete(op, saveResult="equivalent",
                      snapshot=dict(VECTORS["complete"]["snapshot"], sampledAtServerMs=0))
        self.assertEqual(self.phone.state["sampledAtServerMs"], self.account.now())
        self.complete(op)
        self.assertEqual(len(self.sent("handoff.release")), 1)
        self.assertEqual(self.sent("handoff.release")[0]["intentRev"], 12)
        self.assertNotIn("currentItemId", self.sent("handoff.release")[0])

    def test_c10_only_reachable_occurrences_can_complete(self):
        self.report(self.speaker, positionMs=178000)
        op = self.start()
        first = dict(VECTORS["complete"]["snapshot"], currentItemId="a1", currentIndex=0)
        self.now = 1.99
        with self.assertRaisesRegex(Rejected, "item_missing"):
            self.complete(op, itemId="a1", positionMs=0, snapshot=dict(first, positionMs=0))
        self.assertFalse(self.sent("handoff.release"))
        op = self.start(commandId="boundary")
        self.now = 2.5
        self.assertTrue(self.complete(op, itemId="a1", positionMs=500,
                                      snapshot=dict(first, positionMs=500))["success"])
        self.report(self.speaker, playbackStatus="paused", intentRev=13)
        op = self.start(commandId="frozen", intentRev=13)
        self.now = 5
        with self.assertRaisesRegex(Rejected, "item_missing"):
            self.complete(op, itemId="a1", positionMs=3000)
        self.assertEqual(len(self.sent("handoff.release")), 1)

    def test_failed_play_does_not_break_its_original_group_or_release(self):
        group = self.group(self.speaker, self.phone)
        op = self.start(source=self.ref(group), targetGroup=self.account.groups.scope(self.phone))
        with self.assertRaisesRegex(Rejected, "busy"):
            self.command("sync.leave", target=self.ref(group), member=self.speaker.ref)
        self.out.clear()
        self.complete(op, success=False, playing=False, saveResult="failed", code="prepare_failed")
        self.assertEqual(self.account.groups.find("phone"), group)
        self.assertFalse(self.sent("sync.promote"))
        self.assertFalse(self.sent("handoff.release"))
        self.assertFalse(self.account.listing(self.phone)["retentions"])
        resumed, = self.sent("sync.state.push", self.phone)
        self.assertEqual(resumed["snapshot"]["queue"], self.speaker.state["queue"])

    def test_receipt_budget_requires_dispatched_work_on_the_original_connection(self):
        expected = self.account.rate_class
        op = self.start()
        proof = dict(handoffId=op)
        self.assertEqual(expected(self.phone, "handoff.complete", proof), "receipts")
        self.assertIsNone(expected(self.pc, "handoff.complete", proof))
        self.assertIsNone(expected(player("phone"), "handoff.complete", proof))
        self.complete(op)
        self.assertIsNone(expected(self.phone, "handoff.complete", proof))
        release, = self.sent("handoff.release", self.speaker)
        self.assertEqual(expected(self.speaker, "command.result", release), "receipts")
        self.assertIsNone(expected(self.speaker, "command.result", dict(release, source=self.pc.ref)))
        gid = self.command("sync.start", leader=self.pc.ref, members=[self.room.ref])["groupId"]
        prep, = self.sent("sync.prepare", self.room)
        self.assertEqual(expected(self.room, "sync.ready", prep), "receipts")
        self.assertIsNone(expected(self.room, "sync.ready", dict(prep, groupId="wrong")))
        self.call(self.room, "sync.ready", dict(groupId=gid, membershipId=prep["membershipId"], success=True))
        self.assertIsNone(expected(self.room, "sync.ready", prep))
        self.report(self.pc, syncGroupId=gid, syncRole="leader", groupRev=1)
        self.command("sync.leave", target=self.ref(self.account.groups.active[gid]), member=self.pc.ref)
        promotion, = self.sent("sync.promote", self.room)
        self.assertEqual(expected(self.room, "sync.promoted", promotion), "receipts")
        self.assertIsNone(expected(self.room, "sync.promoted", dict(promotion, membershipId="old")))
        self.now += 12.1
        self.assertIsNone(expected(self.room, "sync.promoted", promotion))
        self.assertIsNone(expected(self.speaker, "command.result", release))

    def test_late_or_unsaved_result_never_releases(self):
        op = self.start()
        self.now = 12.1
        self.assertFalse(self.complete(op)["success"])
        self.report(self.speaker)
        op = self.start(commandId="retry")
        with self.assertRaisesRegex(Rejected, "storage_failed"):
            self.complete(op, saveResult="skipped")
        self.assertFalse(self.sent("handoff.release"))

    def test_new_intent_same_occurrence_or_replacement_cannot_release(self):
        op = self.start()
        self.report(self.speaker, intentRev=13)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.complete(op)
        other = self.start(commandId="new", intentRev=13)
        self.account.attach(Client("new-phone", self.phone.profile))
        with self.assertRaises(Rejected):
            self.complete(other)
        self.assertFalse(self.sent("handoff.release"))

    def test_supplement_after_fresher_target_progress_never_rewinds_or_overwrites_intent(self):
        op = self.start()
        proof = VECTORS["complete"]["snapshot"]
        later = dict(proof, stateSeq=proof["stateSeq"] + 1, positionMs=75200)
        self.call(self.phone, "device.state.report", later)
        self.assertTrue(self.complete(op)["success"])
        self.assertEqual(self.phone.state["positionMs"], 75200)
        self.assertEqual(len(self.sent("handoff.release")), 1)
        other = self.start(commandId="again")
        self.report(self.phone, intentRev=3)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.complete(other, snapshot=dict(proof, intentRev=2))
        self.assertEqual(len(self.sent("handoff.release")), 1)

    def test_group_member_handoff_keeps_exactly_one_unconfirmed_decision(self):
        group = self.group(self.speaker, self.phone, self.pc)
        op = self.start(source=self.ref(group), targetGroup=self.account.groups.scope(self.phone))
        self.assertEqual(self.account.listing(self.phone)["pending"], [op])
        self.complete(op)
        data = self.account.listing(self.phone)
        self.assertEqual((data["groups"], data["pending"]), ([], []))
        keep, = data["retentions"]
        self.assertEqual(keep["operationId"], op)
        self.assertFalse(self.account.listing(self.pc)["retentions"])
        self.report(self.phone, retentionAck=dict(keep, operationId="expired"))
        self.assertEqual(self.account.listing(self.phone)["retentions"], [keep])
        self.report(self.phone, retentionAck=keep)
        self.assertFalse(self.account.listing(self.phone)["retentions"])

    def test_cross_group_target_follower_only_leaves_requested_group(self):
        left = self.group(self.speaker, self.pc)
        right = self.group(self.room, self.phone, self.desk)
        op = self.start(source=self.ref(left), targetGroup=self.account.groups.scope(self.phone))
        self.complete(op)
        remaining, = self.account.groups.active.values()
        self.assertEqual(remaining["groupId"], right["groupId"])
        self.assertEqual(remaining["members"], right["members"][1:])

    def test_only_play_and_pause_cross_unrelated_member_changes(self):
        group = self.group(self.speaker, self.pc)
        target = self.ref(group)
        self.command("sync.join", target=target, members=[self.room.ref])
        ready = self.sent("sync.prepare", self.room)[-1]
        self.call(self.room, "sync.ready", dict(groupId=group["groupId"],
                                                membershipId=ready["membershipId"], success=True))
        self.command("playback.pause", target=target)
        self.assertEqual(self.sent("playback.pause")[-1]["target"]["groupRev"], 2)
        for action in ("playback.next", "sync.stop"):
            with self.assertRaisesRegex(Rejected, "target_changed"):
                self.command(action, target=target)
        self.assertEqual(self.account.groups.find(self.room.name)["leader"], self.speaker.ref)

    def test_offline_leader_does_not_block_self_leave_or_stop(self):
        group = self.group(self.speaker, self.pc, self.room)
        self.account.detach(self.speaker)
        self.command("sync.leave", actor=self.pc, target=self.ref(group), member=group["members"][0])
        self.command("sync.stop", target=self.ref(self.account.groups.find(self.room.name)))
        self.assertFalse(self.account.groups.active)
        self.assertFalse(self.sent("sync.promote"))
        self.assertFalse(self.account.groups.retained)

    def test_early_promotion_uses_first_actual_leader_report_after_full_push(self):
        group = self.group(self.speaker, self.pc, report=False)
        self.out.clear()
        leave = self.command("sync.leave", target=self.ref(group), member=self.speaker.ref)
        self.assertFalse(self.sent("sync.promote"))
        self.assertEqual(len(self.sent("device.state.request", self.speaker)), 1)
        self.report(self.pc, intentRev=13)
        self.assertFalse(self.sent("sync.promote"))
        self.report(self.speaker, syncGroupId=group["groupId"], syncRole="leader",
                    groupRev=group["groupRev"], intentRev=13)
        events = [action for sid, _, action, _ in self.out if sid == self.pc.sid]
        self.assertLess(events.index("sync.state.push"), events.index("sync.promote"))
        promote, = self.sent("sync.promote", self.pc)
        self.assertEqual(promote["operationId"], leave["operationId"])
        self.assertEqual(promote["snapshot"]["intentRev"], 13)
        proof = {k: promote[k] for k in ("operationId", "groupId", "membershipId")}
        self.call(self.pc, "sync.promoted", dict(proof, success=True, saveResult="written",
                                                snapshot=sample(self.pc, stateSeq=48, intentRev=14)))
        self.assertFalse(self.account.groups.active)
        self.assertEqual(self.sent("handoff.release", self.speaker)[0]["intentRev"], 13)

    def test_early_promotion_never_overwrites_a_new_leader_intent(self):
        for update in (dict(queueRev=10), dict(intentRev=14), dict(positionMs=0),
                       dict(playbackStatus="paused"), dict(commandId="different"),
                       dict(currentIndex=0, currentItemId=VECTORS["snapshot"]["queue"][0]["itemId"])):
            with self.subTest(change=update):
                self.setUp()
                group = self.group(self.speaker, self.pc, self.room, report=False)
                self.command("sync.leave", target=self.ref(group), member=self.speaker.ref)
                state = dict(syncGroupId=group["groupId"], syncRole="leader",
                             groupRev=group["groupRev"], intentRev=13)
                self.report(self.speaker, **dict(state, **update))
                self.assertFalse(self.sent("sync.promote"))
                self.assertFalse(self.sent("handoff.release"))
                self.assertEqual(self.sent("command.result", self.ha)[-1]["code"], "target_changed")
                self.assertEqual(self.account.groups.active[group["groupId"]], group)

    def test_early_promotion_expires_without_reselecting_a_follower(self):
        group = self.group(self.speaker, self.pc, self.room, report=False)
        self.command("sync.leave", target=self.ref(group), member=self.speaker.ref)
        self.now = 12.1
        self.report(self.speaker, syncGroupId=group["groupId"], syncRole="leader",
                    groupRev=group["groupRev"], intentRev=13)
        self.assertFalse(self.sent("sync.promote"))
        self.assertFalse(self.sent("handoff.release"))
        self.assertEqual(self.sent("command.result", self.ha)[-1]["code"], "timeout")
        self.assertEqual(self.account.groups.active[group["groupId"]], group)

    def test_stop_beats_promotion_or_verified_promotion_updates_members(self):
        group = self.group(self.speaker, self.pc, self.room)
        self.command("sync.leave", target=self.ref(group), member=self.speaker.ref)
        promote, = self.sent("sync.promote")
        self.assertEqual(self.account.groups.find(self.pc.name), group)
        self.command("sync.stop", target=self.ref(group))
        proof = {k: promote[k] for k in ("operationId", "groupId", "membershipId")}
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.call(self.pc, "sync.promoted", dict(proof, success=True, saveResult="written"))
        self.assertFalse(self.sent("handoff.release"))
        next_group = self.group(self.speaker, self.pc, self.room)
        self.command("sync.leave", target=self.ref(next_group), member=self.speaker.ref)
        new = self.sent("sync.promote")[-1]
        proof = {k: new[k] for k in ("operationId", "groupId", "membershipId")}
        self.call(self.pc, "sync.promoted", dict(proof, success=True, saveResult="written",
                                                snapshot=sample(self.pc, stateSeq=47, intentRev=13)))
        self.assertEqual(self.account.groups.find(self.pc.name)["leader"], self.pc.ref)
        self.assertEqual(self.account.groups.find(self.pc.name)["members"], next_group["members"][1:])
        self.assertEqual(len(self.sent("handoff.release")), 1)

    def test_started_leader_does_not_publish_to_previous_group_or_authorize_source_clear(self):
        self.report(self.phone, queueRev=1, intentRev=1,
                    queue=[dict(itemId="x", songId="X")], originalItemIds=["x"],
                    currentIndex=0, currentItemId="x", playbackStatus="playing")
        group = self.group(self.phone, self.pc)
        scope = self.account.groups.scope(self.phone)
        self.start(targetGroup=scope)
        self.out.clear()
        independent = sample(self.phone, stateSeq=10, queueRev=2, intentRev=2, detachedFrom=scope)
        self.call(self.phone, "device.state.report", independent)
        self.assertFalse(self.sent("sync.state.push"))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("playback.next", target=self.ref(group))
        self.now = 12.1
        self.account.tick()
        self.assertTrue(self.account.groups.active)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("playback.next", target=self.ref(group))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.call(self.pc, "device.list", dict(target=self.ref(group)))
        self.report(self.phone)
        self.assertFalse(self.account.groups.active)
        self.assertFalse(self.sent("handoff.release"))

    def offer(self):
        return self.call(self.ha, "handoff.offer.create", dict(
            eventId="home", confirmedAtMs=1798718400000,
            sourceClientId="speaker", sourceDeviceSessionId="session-speaker",
            queueRev=9, intentRev=12, currentItemId="a2", targetClientId="phone",
        ))["offer"]

    def answer(self, offer, decision="auto", **fields):
        return self.call(self.phone, "handoff.offer.respond", dict(
            offerId=offer["offerId"], offerVersion=offer["offerVersion"], decision=decision,
            queueRev=self.phone.state["queueRev"], intentRev=self.phone.state["intentRev"],
            outputRoute="trustedBluetooth", **fields,
        ))["offer"]

    def test_offer_dedup_approval_dispatch_and_natural_advance(self):
        offer = self.offer()
        self.assertEqual(offer, self.offer())
        ready = self.answer(offer)
        self.assertEqual(ready["readyUntilMs"], 1798718405000)
        op = self.start(offerId=ready["offerId"], offerVersion=ready["offerVersion"])
        self.report(self.speaker, currentItemId="a1", currentIndex=0)
        self.complete(op)
        self.assertEqual(len(self.sent("handoff.play")), 1)
        self.assertEqual(len(self.sent("handoff.release")), 1)

    def test_offer_source_change_before_dispatch_rejects_and_group_never_auto_accepts(self):
        self.group(self.pc, self.phone)
        offer = self.offer()
        scope = self.account.groups.scope(self.phone)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.answer(offer, targetGroup=scope)
        ready = self.answer(offer, decision="user", targetGroup=scope)
        self.assertEqual(ready["offerVersion"], offer["offerVersion"] + 1)
        self.report(self.speaker, currentItemId="a1", currentIndex=0)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.start(offerId=ready["offerId"], offerVersion=ready["offerVersion"], targetGroup=scope)
        self.assertFalse(self.sent("handoff.play"))

    def test_manual_speaker_approval_is_a_single_explicit_version(self):
        offer = self.offer()
        response = dict(offerId=offer["offerId"], offerVersion=offer["offerVersion"], queueRev=0,
                        intentRev=0, outputRoute="speaker")
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.call(self.phone, "handoff.offer.respond", dict(response, decision="auto"))
        ready = self.call(self.phone, "handoff.offer.respond", dict(response, decision="user"))["offer"]
        self.assertEqual((ready["status"], ready["offerVersion"]), ("ready", 2))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.call(self.phone, "handoff.offer.respond", dict(response, decision="user"))
        self.start(offerId=ready["offerId"], offerVersion=2)
        self.assertEqual(self.sent("handoff.play")[0]["offerVersion"], 2)
        self.assertEqual(self.sent("handoff.offer.changed", self.phone)[-1]["offer"]["offerVersion"], 3)

    def test_cancel_then_pause_checks_original_playback_before_routing(self):
        offer = self.offer()
        revoked = self.call(self.phone, "handoff.offer.cancel", {
            "offerId": offer["offerId"], "offerVersion": offer["offerVersion"],
        })["offer"]
        self.command("playback.pause", actor=self.phone, target=self.speaker.target,
                     offerId=revoked["offerId"], offerVersion=revoked["offerVersion"])
        routed, = self.sent("playback.pause")
        self.assertEqual(routed["currentItemId"], "a2")
        self.assertEqual(routed["intentRev"], 12)
        self.assertFalse(self.sent("handoff.release"))

    def test_cancel_then_ha_pause_revalidates_after_earlier_command(self):
        offer = self.offer()
        self.command("playback.next", target=self.speaker.target, commandId="prior")
        cancelled = self.call(self.ha, "handoff.offer.cancel", {
            "offerId": offer["offerId"], "offerVersion": offer["offerVersion"],
        })["offer"]
        self.command("playback.pause", target=self.speaker.target, offerId=offer["offerId"],
                     offerVersion=cancelled["offerVersion"])
        self.report(self.speaker, currentIndex=1, currentItemId="b", intentRev=13)
        self.result(self.speaker, "prior")
        self.assertFalse(self.sent("playback.pause"))

    def test_c16_revoke_during_preload_and_late_completion(self):
        ready = self.answer(self.offer())
        authorized = dict(offerId=ready["offerId"], offerVersion=ready["offerVersion"])
        op = self.start(**authorized)
        self.assertEqual(op, self.start(commandId="same-approved-move", **authorized))
        with self.assertRaisesRegex(Rejected, "busy"):
            self.start(commandId="manual")
        play, = self.sent("handoff.play")
        self.assertEqual(play["expiresAtMs"], 1798718520000)
        started = self.sent("handoff.offer.changed", self.ha)[-1]["offer"]
        revoked = self.call(self.ha, "handoff.offer.cancel", dict(
            offerId=started["offerId"], offerVersion=started["offerVersion"]
        ))["offer"]
        self.assertEqual(revoked["status"], "cancelled")
        self.assertFalse(self.complete(op)["success"])
        self.assertFalse(self.sent("handoff.release"))
        self.assertEqual(len(self.sent("handoff.play")), 1)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("playback.pause", target=self.speaker.target, offerId=revoked["offerId"],
                         offerVersion=revoked["offerVersion"])

    def test_offline_phone_claim_and_deadlines(self):
        self.account.detach(self.phone)
        offer = self.offer()
        self.now = 21
        self.account.attach(self.phone)
        pending = self.call(self.phone, "handoff.offer.get", {})["offer"]
        self.assertEqual(pending["status"], "prompt")
        self.assertEqual(pending["offerId"], offer["offerId"])
        with self.assertRaises(Rejected):
            self.answer(pending)
        ready = self.answer(pending, "user")
        self.assertEqual(ready["readyUntilMs"], 1798718426000)
        self.now = 26
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.start(offerId=ready["offerId"], offerVersion=ready["offerVersion"])
        self.now = 120
        self.assertIsNone(self.call(self.phone, "handoff.offer.get", {})["offer"])
        self.assertFalse(self.sent("handoff.play"))

    def test_manual_target_fresh_baseline_timeout_not_extended_by_merge(self):
        self.report(self.phone, queueRev=8, intentRev=7, sampledAtServerMs=0)
        op = self.start()
        self.assertEqual(self.sent("handoff.play")[0]["targetQueueRev"], 8)
        self.now = 11.9
        self.assertEqual(op, self.start(commandId="retry"))
        self.now = 12.1
        self.assertFalse(self.complete(op)["success"])
        self.assertFalse(self.sent("handoff.release"))

    def test_ready_invitation_cannot_cross_membership_or_existing_expiry(self):
        ready = self.answer(self.offer())
        group = self.group(self.pc, self.phone)
        self.command("sync.stop", target=self.ref(group))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.start(offerId=ready["offerId"], offerVersion=ready["offerVersion"])
        self.now = 119
        self.report(self.speaker, sampledAtServerMs=self.account.now())
        prompt = self.call(self.phone, "handoff.offer.get", {})["offer"]
        ready = self.answer(prompt, decision="user")
        self.assertEqual(ready["readyUntilMs"], ready["expiresAtMs"])
        op = self.start(commandId="again", offerId=ready["offerId"], offerVersion=ready["offerVersion"])
        self.now = 120
        self.assertFalse(self.complete(op)["success"])
        self.assertEqual(self.sent("handoff.offer.changed", self.ha)[-1]["offer"]["status"], "expired")
        self.assertFalse(self.sent("handoff.release"))

    def test_group_change_even_when_returning_to_same_independent_target(self):
        op = self.start()
        group = self.group(self.pc, self.phone)
        self.command("sync.stop", target=self.ref(group))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.complete(op)
        self.assertFalse(self.sent("handoff.release"))

    def test_partial_join_and_offline_member_departure_have_distinct_identities(self):
        gid = self.command("sync.start", leader=self.speaker.ref,
                           members=[self.pc.ref, self.room.ref])["groupId"]
        pc = self.sent("sync.prepare", self.pc)[0]
        room = self.sent("sync.prepare", self.room)[0]
        self.call(self.pc, "sync.ready", dict(groupId=gid, membershipId=pc["membershipId"], success=True))
        self.assertEqual(self.account.listing(self.room)["pending"], [room["membershipId"]])
        failed = dict(groupId=gid, membershipId=room["membershipId"], success=False, code="storage_failed")
        self.call(self.room, "sync.ready", failed)
        self.assertEqual(len(self.account.groups.active[gid]["members"]), 1)
        with self.assertRaises(Rejected):
            self.call(self.room, "sync.ready", dict(failed, success=True))
        self.assertFalse(self.account.listing(self.room)["pending"])

    def test_idle_to_play_without_stopped_snapshot_is_a_control_only_once(self):
        p = sample(self.phone, commandId="planned", stateSeq=100, intentRev=self.phone.state["intentRev"])
        self.assertEqual(self.account.rate_class(self.phone, "device.state.report", p), "local_play")
        self.call(self.phone, "device.state.report", p)
        self.assertIsNone(self.account.rate_class(self.phone, "device.state.report", dict(p, stateSeq=101)))

    def test_d7_preselection_proved_by_current_command_only(self):
        self.command("queue.playNow", target=self.speaker.target, commandId="armed",
                     songIds=["A"], startIndex=0)
        old = sample(self.speaker, stateSeq=47, intentRev=13)
        self.report(self.speaker, intentRev=13)
        self.report(self.speaker, intentRev=14)
        self.result(self.speaker, "armed", snapshot=old)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("sync.start", leader=self.speaker.ref, playCommandId="armed",
                         members=[self.pc.ref])
        self.assertFalse(self.sent("sync.prepare"))
        self.report(self.speaker, commandId="my-selection", intentRev=15)
        self.command("sync.start", actor=self.speaker, leader=self.speaker.ref,
                     playCommandId="my-selection", members=[self.pc.ref])
        self.assertEqual(len(self.sent("sync.prepare")), 1)

    def test_d7_local_play_proof_after_earlier_native_callback_is_linked_once(self):
        self.report(self.phone, **sample(self.phone, stateSeq=55, intentRev=14))
        proof = sample(self.phone, stateSeq=56, commandId="picked", intentRev=14)
        self.assertEqual(self.account.rate_class(self.phone, "device.state.report", proof), "local_play")
        self.call(self.phone, "device.state.report", proof)
        next_report = dict(proof, stateSeq=57, commandId="stale")
        self.assertIsNone(self.account.rate_class(self.phone, "device.state.report", next_report))
        self.call(self.phone, "device.state.report", next_report)
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("sync.start", actor=self.phone, leader=self.phone.ref, playCommandId="stale",
                         members=[self.pc.ref])
        self.command("sync.start", actor=self.phone, leader=self.phone.ref, playCommandId="picked",
                     members=[self.pc.ref])
        self.assertEqual(len(self.sent("sync.prepare")), 1)

    def test_d7_native_pause_during_load_preserves_only_this_start(self):
        for callback in (False, True):
            with self.subTest(early_playing=callback):
                self.setUp()
                loading = sample(self.phone, stateSeq=53, intentRev=14, playbackStatus="stopped")
                self.call(self.phone, "device.state.report", loading)
                self.report(self.phone, playbackStatus="paused")
                if callback:
                    self.report(self.phone, playbackStatus="playing")
                proof = sample(self.phone, stateSeq=56, commandId="local", intentRev=14)
                self.assertEqual(self.account.rate_class(self.phone, "device.state.report", proof), "local_play")
                self.call(self.phone, "device.state.report", proof)
                self.command("sync.start", actor=self.phone, leader=self.phone.ref, playCommandId="local",
                             members=[self.pc.ref])
                self.assertEqual(len(self.sent("sync.prepare")), 1)

    def test_failed_commit_retains_membership_and_no_release(self):
        group = self.group(self.speaker, self.phone)
        op = self.start(source=self.ref(group), targetGroup=self.account.groups.scope(self.phone))
        from unittest.mock import patch
        with patch.object(self.store, "save", side_effect=Rejected("storage_failed")):
            with self.assertRaisesRegex(Rejected, "storage_failed"):
                self.complete(op)
        self.assertTrue(self.account.groups.find("phone"))
        self.assertFalse(self.account.groups.retained)
        self.assertFalse(self.sent("handoff.release"))

    def test_two_promotions_replace_first_retention_without_history(self):
        group = self.group(self.speaker, self.pc, self.room)
        for old, candidate in ((self.speaker, self.pc), (self.pc, self.room)):
            current = self.account.groups.find(old.name)
            self.command("sync.leave", target=self.ref(current), member=old.ref)
            request = self.sent("sync.promote", candidate)[-1]
            proof = {k: request[k] for k in ("operationId", "groupId", "membershipId")}
            self.call(candidate, "sync.promoted", dict(
                proof, success=True, saveResult="written",
                snapshot=sample(candidate, stateSeq=47, intentRev=13),
            ))
            self.assertEqual(len(self.account.listing(candidate)["retentions"]), 1)
            if candidate is self.pc:
                first = self.account.listing(self.pc)["retentions"][0]
                self.assertEqual(self.account.groups.find(candidate.name)["groupId"], group["groupId"])
                self.report(self.pc, syncGroupId=group["groupId"], syncRole="leader",
                            groupRev=self.account.groups.find(candidate.name)["groupRev"])
        # Losing the first acknowledgement cannot make the recipient restore
        # its old personal queue just because a second candidate was accepted.
        self.assertEqual(self.account.listing(self.pc)["retentions"], [first])
        self.report(self.pc, retentionAck=first)
        recovered = Account("alice", lambda *_: None, self.store)
        self.assertFalse(recovered.groups.active)
        self.assertEqual(list(recovered.groups.retained), ["room"])
        self.assertEqual(len(self.sent("handoff.release")), 2)

    def test_twenty_follower_limit_includes_existing_members(self):
        members = [player("candidate-" + str(i)) for i in range(20)]
        for c in members:
            self.account.attach(c)
        group = self.group(self.speaker, *members)
        self.assertEqual(len(group["members"]), 20)
        self.command("sync.join", target=self.ref(group), members=[self.room.ref])
        self.assertFalse(self.sent("sync.prepare", self.room))
        result = self.sent("command.result", self.ha)[-1]
        self.assertEqual(result["failed"][0]["code"], "too_large")
        with self.assertRaisesRegex(Rejected, "too_large"):
            self.command("sync.start", leader=self.room.ref,
                         members=[c.ref for c in members] + [self.pc.ref])

    def test_leave_rejoin_invalidates_old_membership_and_queued_pause(self):
        group = self.group(self.speaker, self.pc, self.room)
        previous = group["members"][0]
        self.command("playback.next", target=self.ref(group), commandId="prior")
        self.command("playback.pause", actor=self.pc, target=self.ref(group))
        self.command("sync.leave", actor=self.pc, target=self.ref(group), member=previous)
        current = self.account.groups.find(self.speaker.name)
        self.command("sync.join", target=self.ref(current), members=[self.pc.ref])
        prep = self.sent("sync.prepare", self.pc)[-1]
        self.call(self.pc, "sync.ready", dict(groupId=group["groupId"],
                                              membershipId=prep["membershipId"], success=True))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("sync.leave", actor=self.pc, target=self.ref(group), member=previous)
        self.result(self.speaker, "prior")
        self.assertFalse(self.sent("playback.pause"))
        self.assertNotEqual(self.account.groups.scope(self.pc)["membershipId"], previous["membershipId"])

    def test_old_snapshot_is_not_a_new_play_or_a_group_baseline(self):
        self.command("queue.playNow", target=self.speaker.target, commandId="old-play",
                     songIds=["A"], startIndex=0)
        self.result(self.speaker, "old-play", snapshot=deepcopy(self.speaker.state))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("sync.start", leader=self.speaker.ref, members=[self.pc.ref],
                         playCommandId="old-play")
        self.assertFalse(self.sent("sync.prepare"))

    def test_delayed_readiness_cannot_revive_a_superseded_group_start(self):
        first = self.command("sync.start", leader=self.speaker.ref, members=[self.pc.ref])
        ready = self.sent("sync.prepare", self.pc)[0]
        other = self.group(self.room, self.speaker)
        self.command("sync.stop", target=self.ref(other))
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.call(self.pc, "sync.ready", dict(groupId=first["groupId"],
                                                  membershipId=ready["membershipId"], success=True))
        self.assertFalse(self.account.groups.active)
        self.assertFalse(self.account.listing(self.pc)["pending"])

    def test_offline_player_can_only_leave_its_exact_previous_membership(self):
        group = self.group(self.speaker, self.pc)
        self.account.detach(self.pc)
        newer = Client("new", dict(self.pc.profile, deviceSessionId="new-pc", roles=["player"]))
        self.account.attach(newer)
        member = group["members"][0]
        with self.assertRaisesRegex(Rejected, "target_changed"):
            self.command("sync.leave", actor=newer, target=self.ref(group),
                         member=dict(member, membershipId="old"))
        self.command("sync.leave", actor=newer, target=self.ref(group), member=member)
        self.assertFalse(self.account.groups.active)

    def test_d8_common_timestamp_preview_does_not_change_real_playback(self):
        self.report(self.speaker, playbackStatus="paused")
        group = self.group(self.speaker, self.pc, self.room)
        other = self.group(self.desk, self.phone)
        original = deepcopy(self.speaker.state)
        self.out.clear()
        self.command("playback.play", target=self.ref(group), commandId="scheduled")
        command, = self.sent("playback.play", self.speaker)
        self.assertEqual(command["effectiveAtServerMs"], self.account.now() + 300)
        self.assertEqual(command["basis"], dict(queueRev=9, intentRev=12, currentItemId="a2"))
        for member in (self.pc, self.room):
            preview, = self.sent("sync.state.push", member)
            for key in ("effectiveAtServerMs", "planId", "basis"):
                self.assertEqual(preview[key], command[key])
            self.assertEqual(preview["membershipId"], self.account.groups.scope(member)["membershipId"])
            self.assertEqual(preview["snapshot"]["sampledAtServerMs"], command["effectiveAtServerMs"])
            self.assertEqual(preview["snapshot"]["positionMs"], 74000)
            self.assertEqual(preview["snapshot"]["intentRev"], original["intentRev"] + 1)
            self.assertEqual(preview["snapshot"]["stateSeq"], original["stateSeq"])
            self.assertEqual(preview["snapshot"]["playbackStatus"], "playing")
        self.assertEqual(self.speaker.state, original)
        self.assertFalse(self.sent("command.result"))
        self.assertFalse(self.sent("sync.state.push", self.phone))
        self.assertEqual(self.account.groups.find(self.phone.name), other)
        # Clients cannot inject server-only planning fields.
        with self.assertRaises(Rejected):
            self.command("playback.play", target=self.ref(group), planId="fake", effectiveAtServerMs=1)
        self.now = .31
        self.result(self.speaker, "scheduled", snapshot=dict(original, stateSeq=80, intentRev=13,
                                                            playbackStatus="playing"))
        actual = self.sent("sync.state.push", self.pc)[-1]
        self.assertNotIn("planId", actual)
        self.assertEqual(actual["effectiveAtServerMs"], self.account.now())
        self.assertTrue(self.sent("command.result", self.ha)[-1]["success"])

    def test_d8_disconnect_inside_dispatch_never_reissues_cancelled_preview(self):
        for event in ("playback.play", "sync.state.push", "device.state.changed"):
            with self.subTest(event=event):
                self.setUp()
                self.report(self.speaker, playbackStatus="paused")
                group = self.group(self.speaker, self.pc, self.room)
                self.out.clear()

                def emit(sid, kind, action, data):
                    self.out.append((sid, kind, action, data))
                    if action == event and self.account.current(self.speaker):
                        self.account.detach(self.speaker)

                self.account.emit = emit
                self.command("playback.play", target=self.ref(group), commandId="dispatch")
                if event == "device.state.changed":
                    self.now = .31
                    self.result(self.speaker, "dispatch", snapshot=dict(
                        self.speaker.state, stateSeq=90, intentRev=13, playbackStatus="playing",
                    ))
                else:
                    cancel, = self.sent("sync.plan.cancel", self.room)
                    self.assertEqual(cancel["planId"], self.sent("playback.play")[0]["planId"])
                    self.assertFalse(self.sent("sync.state.push", self.room))
                self.assertFalse(self.account.current(self.speaker))
                self.assertNotIn(self.speaker, self.account.commands)
                self.assertEqual(len(self.sent("command.result", self.ha)), 1)

    def test_d8_replacement_cancels_old_start_before_the_new_order(self):
        for action, fields in (("playback.pause", {}),
                               ("playback.seek", dict(positionMs=900, currentItemId="a2")),
                               ("queue.playItem", dict(itemId="a1")),
                               ("queue.playItem", dict(itemId="a2"))):
            with self.subTest(action=action, fields=fields):
                self.setUp()
                self.report(self.speaker, playbackStatus="paused")
                group = self.group(self.speaker, self.pc)
                self.out.clear()
                self.command("playback.play", target=self.ref(group), commandId="old")
                previous = self.sent("playback.play")[0]["planId"]
                self.now = .1
                self.report(self.speaker, positionMs=74000)
                self.call(self.pc, "device.volume.report", dict(self.pc.ref, volume=51))
                self.assertFalse(self.sent("sync.plan.cancel"))
                self.command(action, target=self.ref(group), commandId="new", **fields)
                new, = self.sent(action, self.speaker)
                self.assertNotEqual(previous, new["planId"])
                self.assertEqual(self.sent("command.result", self.ha)[0]["code"], "superseded")
                for client in (self.pc, self.speaker):
                    cancelled, = self.sent("sync.plan.cancel", client)
                    self.assertEqual(cancelled["planId"], previous)
                    self.assertEqual(cancelled, dict(self.account.groups.scope(client), planId=previous))
                    actions = [name for sid, _, name, _ in self.out if sid == client.sid]
                    self.assertEqual(actions[-2], "sync.plan.cancel")
                self.assertFalse(self.sent("sync.plan.cancel", self.room))
                latest = self.sent("sync.state.push", self.pc)[-1]
                if action == "queue.playItem":
                    self.assertEqual(latest["snapshot"]["currentItemId"], fields["itemId"])
                    self.assertEqual(latest["snapshot"]["positionMs"], 0)
                if action == "playback.seek":
                    self.assertEqual(latest["snapshot"]["positionMs"], 900)
                # Delayed feedback from the old ticket cannot commit its preview.
                self.result(self.speaker, "old", snapshot=dict(self.speaker.state, stateSeq=99,
                                                              playbackStatus="playing"))
                self.assertEqual(self.speaker.state["playbackStatus"], "paused")
                self.assertEqual(self.account.commands[self.speaker][0].ticket.command_id, "new")

    def test_d8_two_relative_steps_are_not_coalesced_and_use_real_item(self):
        self.report(self.speaker, currentIndex=0, currentItemId="a1")
        group = self.group(self.speaker, self.pc)
        self.out.clear()
        for cid in ("one", "two"):
            self.command("playback.next", target=self.ref(group), commandId=cid)
        first, = self.sent("sync.state.push", self.pc)
        self.assertEqual(first["snapshot"]["currentItemId"], "b")
        self.assertEqual(len(self.sent("playback.next", self.speaker)), 1)
        self.now = .31
        self.result(self.speaker, "one", snapshot=dict(self.speaker.state, stateSeq=50,
                    currentIndex=1, currentItemId="b", positionMs=0, intentRev=13))
        second = self.sent("sync.state.push", self.pc)[-1]
        self.assertEqual(second["basis"]["currentItemId"], "b")
        self.assertEqual(second["snapshot"]["currentItemId"], "a2")
        self.assertEqual(len(self.sent("playback.next", self.speaker)), 2)
        self.assertFalse(self.sent("sync.plan.cancel"))

    def test_d8_unknown_or_stale_baseline_never_fans_out(self):
        group = self.group(self.speaker, self.pc, report=False)
        self.out.clear()
        # A progress-only packet cannot establish a new group baseline by
        # inheriting the complete queue from the older independent session.
        self.call(self.speaker, "device.state.report", dict(
            VECTORS["progress"], syncGroupId=group["groupId"], syncRole="leader", groupRev=1,
        ))
        self.command("playback.pause", target=self.ref(group), commandId="old")
        self.assertNotIn("planId", self.sent("playback.pause")[0])
        self.assertFalse(self.sent("sync.state.push"))
        self.result(self.speaker, "old")
        self.report(self.speaker, syncGroupId=group["groupId"], syncRole="leader",
                    groupRev=group["groupRev"], positionMs=179900, sampledAtServerMs=self.account.now())
        self.out.clear()
        self.command("playback.next", target=self.ref(group), commandId="edge")
        self.assertNotIn("planId", self.sent("playback.next")[0])
        self.assertFalse(self.sent("sync.state.push"))
        self.result(self.speaker, "edge")
        self.now = 6
        self.command("playback.setRate", target=self.ref(group), playbackRate=1.75)
        self.assertNotIn("planId", self.sent("playback.setRate")[0])
        self.assertFalse(self.sent("sync.state.push"))

    def test_d8_unpredictable_steps_fall_back_to_actual_leader_report(self):
        for change in ("unknown_duration", "paused", "stopped"):
            with self.subTest(change=change):
                self.setUp()
                if change == "unknown_duration":
                    queue = [{k: item[k] for k in ("itemId", "songId")} for item in self.speaker.state["queue"]]
                    self.report(self.speaker, queue=queue, durationMs=None)
                else:
                    self.report(self.speaker, playbackStatus=change)
                group = self.group(self.speaker, self.pc)
                self.out.clear()
                self.command("playback.prev", target=self.ref(group), commandId="step")
                self.assertNotIn("planId", self.sent("playback.prev")[0])
                self.assertFalse(self.sent("sync.state.push"))
                self.result(self.speaker, "step", snapshot=dict(self.speaker.state, currentItemId="b",
                            currentIndex=1, stateSeq=60, intentRev=13, positionMs=0))
                actual, = self.sent("sync.state.push")
                self.assertEqual(actual["snapshot"]["currentItemId"], "b")
                self.assertEqual(actual["effectiveAtServerMs"], self.account.now())
                self.assertNotIn("planId", actual)

    def test_d8_plan_cancelled_on_group_change_local_intent_or_failed_execution(self):
        for change in ("stop", "local", "failure", "disconnect"):
            with self.subTest(change=change):
                self.setUp()
                group = self.group(self.speaker, self.pc)
                self.out.clear()
                self.command("playback.setRate", target=self.ref(group), playbackRate=1.5, commandId="act")
                preview, = self.sent("sync.state.push", self.pc)
                self.assertEqual(preview["snapshot"]["positionMs"], 74300)
                self.assertEqual(preview["snapshot"]["playbackRate"], 1.5)
                self.now = .15
                if change == "stop":
                    self.command("sync.stop", target=self.ref(group))
                elif change == "local":
                    self.report(self.speaker, intentRev=14, positionMs=500)
                elif change == "disconnect":
                    self.account.detach(self.speaker)
                else:
                    self.call(self.speaker, "command.result", dict(commandId="act", source=self.ha.ref,
                                                                 success=False, code="prepare_failed"))
                cancelled, = self.sent("sync.plan.cancel", self.pc)
                self.assertEqual(cancelled["planId"], preview["planId"])
                self.assertEqual(self.speaker.state["playbackRate"], 1)
                self.assertFalse(self.sent("command.result", self.ha)[0]["success"])

    def test_paused_group_anchor_and_actual_clear(self):
        self.report(self.speaker, playbackStatus="paused", intentRev=13)
        group = self.group(self.speaker, self.pc)
        anchor = self.sent("sync.state.push", self.pc)[0]
        self.assertEqual(anchor["effectiveAtServerMs"], self.account.now() + 300)
        self.assertEqual(anchor["snapshot"]["playbackStatus"], "paused")
        self.command("queue.clear", queueRev=9, target=self.ref(group), mode="all")
        self.assertEqual(self.account.groups.find("pc"), group)
        self.report(self.speaker, queue=[], originalItemIds=[], currentItemId=None, currentIndex=-1,
                    positionMs=0, playbackStatus="idle", queueRev=10, intentRev=14)
        self.assertFalse(self.account.groups.active)
        self.assertFalse(self.account.groups.retained)
