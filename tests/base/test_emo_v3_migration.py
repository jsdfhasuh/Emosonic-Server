"""R6.1 A3/E1. Only temporary SQLite and per-device exports are used."""

import json
from pathlib import Path
import tempfile
import unittest

from supysonic import db
from supysonic.emo import ws_store
from supysonic.emo.v3_migration import archive_export, inventory_v2
from supysonic.emo.v3_sync import EmoSyncState, SyncStore


class CutoverTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.url = "sqlite:///" + str(self.home / "isolated.db")
        db.init_database(self.url)
        self.addCleanup(db.release_database)

    def test_close_old_restart_v3_then_read_with_old_store(self) -> None:
        ws_store.createStrictPlaybackContextState(
            "p", "alice", "speaker", "old", ["A", "B"], 1, 74000, "paused"
        )
        observed, = inventory_v2()
        self.assertIsNotNone(observed["row"])
        self.assertEqual(observed, {
            "table": db.EmoPlaybackContext._meta.table_name, "account": "alice",
            "record": "p", "client": "speaker", "session": "old", "state": "active",
            "row": observed["row"],
        })
        ws_store.closeStrictPlaybackContextState(
            "p", "alice", expected_epoch=1, base_version=1,
            requesting_client_id="speaker", requesting_device_session_id="old",
        )
        closed = inventory_v2()
        self.assertEqual(closed[0]["state"], "closed")
        with db.connection_scope(reuse=True):
            EmoSyncState.create_table(safe=True)
        keep = {"speaker": {"clientId": "speaker", "groupId": "group",
                            "membershipId": "join", "operationId": "promotion"}}
        SyncStore.save("alice", 0, {}, keep)
        db.release_database()
        db.init_database(self.url)
        self.assertEqual(SyncStore.load("alice"), (1, {}, keep))
        # Switching the data reader back does not restore an old whole DB.
        self.assertEqual(inventory_v2(), closed)
        ws_store.createStrictPlaybackContextState(
            "new-on-old-binary", "alice", "speaker", "other", ["D"], 0, 0, "paused"
        )
        self.assertEqual(SyncStore.load("alice"), (1, {}, keep))
        self.assertEqual({r["record"] for r in inventory_v2()}, {"new-on-old-binary", "p"})

    def test_offline_and_unknown_records_archived_without_overwrite(self) -> None:
        old, new = self.home / "v2", self.home / "v3"
        old.mkdir()
        new.mkdir()
        scope = {"scope": "owner", "session": "speaker"}
        for name, payload in (
            ("follow.json", {"scope": "owner", "bound": ["p", 1, "device", "speaker"]}),
            ("handoff.json", {"scope": "different", "localSession": "unknown"}),
            ("broadcast.json", {"scope": "owner", "localSession": "speaker",
                                "original": {"queueSongIds": ["X"]}}),
        ):
            (old / name).write_text(json.dumps(payload), encoding="utf-8")
        (old / "web-recovery.json").write_bytes(b"{")
        (old / "config.json").write_text("excluded", encoding="utf-8")
        rows = archive_export(old, self.home / "before", version=2, **scope)
        self.assertEqual({r["name"] for r in rows if r["disposition"] == "review"},
                         {"handoff.json", "web-recovery.json"})
        self.assertFalse((self.home / "before" / "config.json").exists())
        with self.assertRaises(FileExistsError):
            archive_export(old, self.home / "before", version=2, **scope)
        changed = new / "queue.json"
        changed.write_bytes(b'{"queue":["Y","Y"]}')
        (new / "pre-sync.json").write_bytes(b'{"membershipId":"new"}')
        archive_export(new, self.home / "after", version=3, **scope)
        (old / "broadcast.json").write_bytes(b'{"queue":["Z"]}')
        self.assertEqual(changed.read_bytes(), b'{"queue":["Y","Y"]}')
        self.assertEqual((self.home / "after" / "queue.json").read_bytes(), changed.read_bytes())
        self.assertIn(b'"X"', (self.home / "before" / "broadcast.json").read_bytes())

    def test_offline_participant_is_inventoried_but_never_auto_restored(self) -> None:
        with db.connection_scope(reuse=True):
            db.EmoBroadcastParticipant.create(
                broadcast_id="b", user_name="alice", client_id="speaker",
                device_session_id="offline", suspended_playback_context_id="solo",
                suspended_epoch=1, suspended_version=2, suspended_queue_revision=3,
                suspended_control_version=4, suspended_applied_control_version=4,
                restore_pending=1,
            )
        before = inventory_v2()
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0]["session"], "offline")
        self.assertEqual(before[0]["suspended_playback_context_id"], "solo")
        self.assertEqual(before[0]["restore_pending"], 1)
        self.assertFalse(before[0]["terminal_confirmed"])
        db.release_database()
        db.init_database(self.url)
        self.assertEqual(inventory_v2(), before)

    def test_scoped_speaker_queue_survives_downgrade_including_backup(self) -> None:
        from player.src.emosonic_player.config import recovery_scope
        from player.src.emosonic_player.queue_v3 import QueueFile, edit, empty

        device = ("https://unit.invalid", "alice", "speaker")
        store = QueueFile(str(self.home), *device)
        personal = edit(empty(), "queue.playNow", {"songIds": ["A", "A"], "startIndex": 1})
        joined = edit(empty(), "queue.playNow", {"songIds": ["B"], "startIndex": 0})
        backup = {"personal": personal, "membershipId": "member"}
        self.assertEqual(store.write("new", joined, backup, None), "written")
        other = QueueFile(str(self.home), device[0], "other", device[2])
        other.write("other", personal, None, None)
        scope = recovery_scope(*device)
        for session, disposition in (("old", "review"), ("new", "archived")):
            dest = self.home / session
            rows = archive_export(self.home, dest, version=3, scope=scope, session=session)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["name"], store.path.name)
            self.assertEqual(rows[0]["disposition"], disposition)
            self.assertEqual(QueueFile(str(dest), *device).read(), store.read())
            self.assertFalse((dest / other.path.name).exists())
        self.assertEqual(store.read()["backup"]["personal"], personal)

    def test_audit_without_owner_cannot_authorize_recovery(self) -> None:
        with db.connection_scope(reuse=True):
            db.EmoBroadcastRevision.create(
                broadcast_id="missing", broadcast_revision=9,
                snapshot_json='{"privatePayload": "excluded"}',
                canonical_action="detached", created_at_ms=555,
            )
        row, = inventory_v2()
        self.assertEqual(row["record"], "missing")
        self.assertEqual(row["state"], 9)
        self.assertIsNone(row["account"])
        self.assertIsNone(row["client"])
        self.assertIsNone(row["session"])
        self.assertNotIn("privatePayload", json.dumps(row))
