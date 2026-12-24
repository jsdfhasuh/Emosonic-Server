from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from threading import Barrier
import unittest
from uuid import uuid4

from peewee import IntegrityError, Table
from playhouse.db_url import connect as connect_database

from supysonic import db
from supysonic.album_discovery_quota import (
    AlbumReservationResult,
    get_album_download_quota,
    mark_album_download_submitted,
    reserve_album_download,
)
from supysonic.db_layer.schema import get_resource_text
from supysonic.emo.ws_store import (
    listCoreStartupRecoveries,
    recoverPendingPlaybackControlsForStartup,
)


class EmoSchemaMigrationTestCase(unittest.TestCase):
    DISCOVERY_INDEX_NAME = "idx_emo_playback_context_binding"
    DISCOVERY_INDEX_COLUMNS = (
        "user_name",
        "lifecycle",
        "authority_client_id",
        "authority_device_session_id",
    )
    DECOMMISSION_MODELS = (
        db.EmoBroadcastRecoveryAbandon,
        db.EmoPermanentDeviceDecommission,
    )
    BROADCAST_MODELS = (
        db.EmoBroadcast,
        db.EmoBroadcastIntentOutcome,
        db.EmoBroadcastFence,
        db.EmoBroadcastParticipant,
        db.EmoBroadcastRevision,
        db.EmoBroadcastDelivery,
        db.EmoBroadcastFeedbackSettlement,
        db.EmoBroadcastTerminalRecovery,
    ) + DECOMMISSION_MODELS
    BROADCAST_TIME_FIELDS = {
        "emo_broadcast": ("created_at", "updated_at"),
        "emo_broadcast_intent_outcome": ("created_at", "updated_at"),
        "emo_broadcast_fence": ("created_at", "updated_at"),
        "emo_broadcast_participant": ("created_at", "updated_at"),
        "emo_broadcast_revision": ("created_at",),
        "emo_broadcast_delivery": ("created_at", "updated_at"),
        "emo_broadcast_feedback_settlement": ("created_at",),
        "emo_broadcast_terminal_recovery": ("created_at", "updated_at"),
    }
    DECOMMISSION_TIME_FIELDS = {
        "emo_broadcast_recovery_abandon": ("created_at", "updated_at"),
        "emo_permanent_device_decommission": ("created_at", "updated_at"),
    }
    DECOMMISSION_INDEXES = (
        "idx_emo_broadcast_abandon_time",
        "idx_emo_permanent_decommission_time",
    )
    CORE_MODELS = (
        db.EmoPlaybackContext,
        db.EmoPlaybackControlTransaction,
        db.EmoPlaybackControlReconciliation,
        db.EmoCoreStartupRecovery,
        db.EmoFollowSafetyLease,
        db.EmoPlaybackLocalIntent,
        db.EmoPlaybackHandoff,
    )
    HANDOFF_GENERATION_FIELDS = (
        "source_device_session_id",
        "source_connection_nonce",
        "source_connection_epoch",
        "target_device_session_id",
        "target_connection_nonce",
        "target_connection_epoch",
    )
    HANDOFF_PROVISIONAL_FIELDS = (
        "context_epoch",
        "provisional_control_version",
    )
    HANDOFF_PROVISIONAL_INDEX = "idx_emo_handoff_provisional_lane"
    CLOSE_FIELDS = (
        "close_action",
        "close_request_fingerprint",
        "close_expected_epoch",
        "close_base_version",
        "closed_from_epoch",
        "closed_from_version",
        "final_epoch",
        "final_version",
        "final_queue_revision",
        "final_control_version",
        "close_outcome_json",
    )
    CONTROL_NEW_FIELDS = (
        "requesting_device_session_id",
        "requesting_connection_nonce",
        "requesting_connection_epoch",
        "effective_at_server_ms",
        "execution_eligible_at_ms",
        "error_message",
        "reconciled_by_control_version",
    )
    REQUEST_INDEX = "idx_emo_control_request_generation"
    AUTHORITY_INDEX = "idx_emo_control_authority_generation"
    RECONCILIATION_INDEX = "idx_emo_reconcile_gap"
    RECOVERY_INDEX = "idx_emo_core_recovery_status_completed"
    FOLLOW_USER_INDEX = "idx_emo_follow_user_phase_deadline"
    FOLLOW_SOURCE_INDEX = "idx_emo_follow_source_phase"
    RETENTION_INDEXES = {
        "idx_emo_context_close_retention": (
            "emo_playback_context",
            ("lifecycle", "closed_at", "playback_context_id"),
        ),
        "idx_emo_control_retention": (
            "emo_playback_control_transaction",
            (
                "playback_context_id",
                "status",
                "terminal_at_ms",
                "epoch",
                "command_control_version",
            ),
        ),
        "idx_emo_control_dependency_ref": (
            "emo_playback_control_transaction",
            ("playback_context_id", "epoch", "depends_on_control_version"),
        ),
        "idx_emo_control_reconciliation_ref": (
            "emo_playback_control_transaction",
            ("playback_context_id", "epoch", "reconciled_by_control_version"),
        ),
        "idx_emo_reconcile_retention": (
            "emo_playback_control_reconciliation",
            (
                "playback_context_id",
                "server_updated_at_ms",
                "epoch",
                "reconciliation_control_version",
            ),
        ),
        "idx_emo_reconcile_trigger_ref": (
            "emo_playback_control_reconciliation",
            (
                "playback_context_id",
                "epoch",
                "trigger_command_control_version",
            ),
        ),
        "idx_emo_local_intent_retention": (
            "emo_playback_local_intent",
            ("playback_context_id", "created_at", "epoch", "control_version"),
        ),
        "idx_emo_core_recovery_retention": (
            "emo_core_startup_recovery",
            ("status", "completed_at_ms", "recovery_fingerprint"),
        ),
    }

    @staticmethod
    def _sql_identifier_tokens(sql: str) -> set[str]:
        sql_without_comments = re.sub(
            r"--[^\r\n]*|/\*.*?\*/",
            " ",
            sql,
            flags=re.DOTALL,
        )
        return {
            token.upper()
            for token in re.findall(
                r"[A-Za-z_][A-Za-z0-9_]*",
                sql_without_comments,
            )
        }

    @staticmethod
    def _record_external_evidence(
        provider: str,
        phase: str,
        schema_version: str,
    ) -> None:
        evidence_path = os.environ.get("SUPYSONIC_MIGRATION_EVIDENCE_FILE")
        if not evidence_path:
            return
        with open(evidence_path, "a", encoding="utf-8") as evidence_file:
            evidence_file.write(
                "%s %s schema_version=%s\n"
                % (provider, phase, schema_version)
            )

    @staticmethod
    def _reset_external_database(provider: str, database_uri: str) -> None:
        database = connect_database(database_uri)
        database.connect()
        try:
            if provider == "postgres":
                database.execute_sql("DROP SCHEMA public CASCADE")
                database.execute_sql("CREATE SCHEMA public")
                database.execute_sql("CREATE EXTENSION IF NOT EXISTS citext")
            else:
                database.execute_sql("SET FOREIGN_KEY_CHECKS = 0")
                tables = database.execute_sql("SHOW TABLES").fetchall()
                for (table_name,) in tables:
                    escaped_name = table_name.replace("`", "``")
                    database.execute_sql("DROP TABLE `%s`" % escaped_name)
                database.execute_sql("SET FOREIGN_KEY_CHECKS = 1")
        finally:
            database.close()

    @staticmethod
    def _create_library_tables(provider: str, database) -> None:
        # These tables predate the playback fixtures and are now referenced by
        # the discovery migration. Use the real provider DDL for types and collations.
        core = re.compile(r'CREATE TABLE IF NOT EXISTS "?(?:folder|artist|album|track|user)"?\s*\(')
        for statement in get_resource_text(f"schema/{provider}.sql").split(";"):
            if core.match(statement.strip()):
                database.execute_sql(statement)

    @staticmethod
    def _create_external_upgrade_fixture(
        provider: str,
        database_uri: str,
    ) -> None:
        database = connect_database(database_uri)
        database.connect()
        try:
            EmoSchemaMigrationTestCase._create_library_tables(provider, database)
            key_column = '"key"' if provider == "postgres" else "`key`"
            database.execute_sql(
                "CREATE TABLE meta ("
                "%s VARCHAR(32) PRIMARY KEY, value VARCHAR(256) NOT NULL)"
                % key_column
            )
            database.execute_sql(
                "INSERT INTO meta (%s, value) "
                "VALUES ('schema_version', '20260708')" % key_column
            )
            id_type = "UUID" if provider == "postgres" else "CHAR(36)"
            timestamp_type = "TIMESTAMP" if provider == "postgres" else "DATETIME"
            database.execute_sql(
                """
                CREATE TABLE emo_playback_context (
                    id %s PRIMARY KEY,
                    playback_context_id VARCHAR(128) NOT NULL UNIQUE,
                    user_name VARCHAR(64) NOT NULL,
                    authority_client_id VARCHAR(128),
                    origin_client_id VARCHAR(128),
                    queue_json TEXT NOT NULL,
                    current_index INTEGER NOT NULL DEFAULT 0,
                    track_id VARCHAR(128),
                    state VARCHAR(32) NOT NULL DEFAULT 'stopped',
                    position_ms INTEGER NOT NULL DEFAULT 0,
                    volume INTEGER,
                    queue_revision INTEGER NOT NULL DEFAULT 1,
                    control_version INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    epoch INTEGER NOT NULL DEFAULT 1,
                    playback_json TEXT,
                    created_at %s NOT NULL,
                    updated_at %s NOT NULL
                )
                """ % (id_type, timestamp_type, timestamp_type)
            )
            database.execute_sql(
                """
                INSERT INTO emo_playback_context (
                    id, playback_context_id, user_name, authority_client_id,
                    origin_client_id, queue_json, current_index, track_id,
                    state, position_ms, queue_revision, control_version,
                    version, epoch, created_at, updated_at
                ) VALUES (
                    '00000000-0000-0000-0000-000000000001',
                    'context-1', 'alice', 'phone-1', 'phone-1',
                    '[\"song-2\",\"song-1\"]', 0, 'song-2', 'closed', 1200,
                    0, 0, 0, 0,
                    '2026-07-08 00:00:00', '2026-07-08 00:01:00'
                )
                """
            )
            database.execute_sql(
                """
                CREATE TABLE emo_device_playback_state (
                    id %s PRIMARY KEY,
                    playback_context_id VARCHAR(128) NOT NULL,
                    device_session_id VARCHAR(128) NOT NULL,
                    owner_client_id VARCHAR(128) NOT NULL,
                    user_name VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    track_id VARCHAR(128),
                    position_ms INTEGER NOT NULL DEFAULT 0,
                    volume INTEGER,
                    is_authority INTEGER NOT NULL DEFAULT 0,
                    mode VARCHAR(32) NOT NULL DEFAULT 'normal',
                    playback_json TEXT,
                    created_at %s NOT NULL,
                    updated_at %s NOT NULL,
                    UNIQUE(playback_context_id, owner_client_id)
                )
                """ % (id_type, timestamp_type, timestamp_type)
            )
            database.execute_sql(
                """
                CREATE TABLE emo_playback_handoff (
                    id %s PRIMARY KEY,
                    handoff_id VARCHAR(128) NOT NULL UNIQUE,
                    request_id VARCHAR(128),
                    playback_context_id VARCHAR(128) NOT NULL,
                    user_name VARCHAR(64) NOT NULL,
                    source_client_id VARCHAR(128) NOT NULL,
                    target_client_id VARCHAR(128) NOT NULL,
                    origin_client_id VARCHAR(128),
                    status VARCHAR(32) NOT NULL,
                    base_control_version INTEGER NOT NULL DEFAULT 0,
                    snapshot_json TEXT,
                    error_code VARCHAR(64),
                    error_message TEXT,
                    created_at %s NOT NULL,
                    updated_at %s NOT NULL
                )
                """ % (id_type, timestamp_type, timestamp_type)
            )
        finally:
            database.close()

    def _assert_external_provider_migration(
        self,
        provider: str,
        database_uri: str,
    ) -> None:
        required_fields = {
            "authority_device_session_id",
            "timeline_id",
            "creation_fingerprint",
            "lifecycle",
            "closed_at",
        }
        initialized = False
        database_available = False
        try:
            self._reset_external_database(provider, database_uri)
            database_available = True
            db.init_database(database_uri)
            initialized = True
            columns = {
                row[0]
                for row in db.db.execute_sql(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'emo_playback_context'"
                ).fetchall()
            }
            self.assertTrue(required_fields.issubset(columns))
            self._assert_external_discovery_index(provider)
            self._assert_external_r11_transaction_schema()
            self._assert_external_r18_broadcast_schema()
            self._assert_external_core_schema_parity(provider)
            self._assert_external_album_discovery_quota()
            self._assert_bilibili_schema_behavior(provider)
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self._record_external_evidence(
                provider,
                "clean",
                db.Meta["schema_version"].value,
            )
            db.release_database()
            initialized = False

            self._reset_external_database(provider, database_uri)
            self._create_external_upgrade_fixture(provider, database_uri)
            db.init_database(database_uri)
            initialized = True
            row = db.db.execute_sql(
                "SELECT authority_device_session_id, timeline_id, "
                "creation_fingerprint, lifecycle, state, queue_revision, "
                "control_version, version, epoch, closed_at "
                "FROM emo_playback_context "
                "WHERE playback_context_id = 'context-1'"
            ).fetchone()

            self.assertIsNone(row[0])
            self.assertEqual(row[1], "playback:context-1")
            self.assertIsNone(row[2])
            self.assertEqual(row[3], "closed")
            self.assertEqual(row[4], "stopped")
            self.assertEqual(row[5:9], (1, 1, 1, 1))
            self.assertIsNotNone(row[9])
            self._assert_external_discovery_index(provider)
            self._assert_external_r11_transaction_schema()
            self._assert_external_r18_broadcast_schema()
            self._assert_external_core_schema_parity(provider)
            self._assert_external_album_discovery_quota()
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self._record_external_evidence(
                provider,
                "upgrade_from_20260708",
                db.Meta["schema_version"].value,
            )
            db.release_database()
            initialized = False
            self._run_20260728_non_empty_upgrade(provider, database_uri)
            self._run_bilibili_20261127_upgrade(provider, database_uri)
        finally:
            if initialized:
                db.release_database()
            if database_available:
                self._reset_external_database(provider, database_uri)

    def _bilibili_library_track(self, provider: str, path: str) -> db.Track:
        artist = db.Artist.create(name="Migration artist")
        album = db.Album.create(name="Migration album", artist=artist)
        folder = db.Folder.create(root=True, name="Migration folder", path=path)
        track = db.Track(
            title="Migration track", artist=artist, album=album, folder=folder,
            root_folder=folder, path=path + "/example.flac", disc=1, number=1,
            duration=173, bitrate=1000, last_modification=0,
        )
        if provider == "mysql":
            # The MySQL base includes this older, unmapped required column.
            fields = db.Track._meta.fields
            row = {
                fields[name].column_name: fields[name].db_value(value)
                for name, value in track.__data__.items()
            }
            row["content_hash"] = "0" * 40
            Table("track", tuple(row)).bind(db.db).insert(row).execute()
        else:
            track.save(force_insert=True)
        return track

    def _assert_bilibili_schema_behavior(self, provider: str) -> None:
        user = db.User.create(name="migration-bilibili", password="test", salt="test")
        track = self._bilibili_library_track(provider, "/migration")
        release = db.AlbumDiscoveryRelease.create(
            library_key="migration", album_id="876", album_url="https://music.apple.com/cn/album/a/876",
            title="Migration album", artist="Migration artist", expected_tracks="[]",
        )
        source_day = datetime(2026, 11, 27).date()
        run = db.BilibiliDiscoveryRun.create(user=user, source_day=source_day)
        self.assertIsNone(run.snapshot_json)
        with self.assertRaises(IntegrityError), db.db.atomic():
            db.BilibiliDiscoveryRun.create(user=user, source_day=source_day)
        snapshot = '[{"title":"' + "歌" * 30000 + '"}]'
        db.BilibiliDiscoveryRun.update(snapshot_json=snapshot).where(
            db.BilibiliDiscoveryRun.id == run.id
        ).execute()
        self.assertEqual(db.BilibiliDiscoveryRun[run.id].snapshot_json, snapshot)
        fields = {
            "run": run, "identity_key": "test", "title": track.title,
            "artist": track.artist.name, "version": "studio",
        }
        candidate = db.BilibiliDiscoveryCandidate.create(**fields, release=release, track=track)
        with self.assertRaises(IntegrityError), db.db.atomic():
            db.BilibiliDiscoveryCandidate.create(**fields)
        track.delete_instance()
        release.delete_instance()
        candidate = db.BilibiliDiscoveryCandidate[candidate.id]
        self.assertIsNone(candidate.track_id)
        self.assertIsNone(candidate.release_id)
        run.delete_instance()
        self.assertFalse(db.BilibiliDiscoveryCandidate.get_or_none(id=candidate.id))

    def _run_bilibili_20261127_upgrade(self, provider: str, database_uri: str) -> None:
        initialized = False
        try:
            db.init_database(database_uri)
            initialized = True
            db.db.drop_tables([db.BilibiliDiscoveryCandidate, db.BilibiliDiscoveryRun])
            db.Meta.update(value="20261127").where(db.Meta.key == "schema_version").execute()
            user = db.User.create(name="r3-upgrade", password="test", salt="test")
            track = self._bilibili_library_track(provider, "/preserved")
            order = db.AlbumDiscoveryOrder.create(
                library_key="r3-upgrade", storefront="cn", album_id="456",
                quota_date=datetime(2026, 11, 27).date(), status="submitted", oracle_task_id="test-task",
            )
            playlist = db.Playlist.create(user=user, name="Existing playlist", tracks=str(track.id))
            db.release_database()
            initialized = False

            db.init_database(database_uri)
            initialized = True
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self.assertEqual(db.User[user.id].name, user.name)
            self.assertEqual(db.Track[track.id].title, track.title)
            self.assertEqual(db.AlbumDiscoveryOrder[order.id].oracle_task_id, "test-task")
            self.assertEqual(db.Playlist[playlist.id].tracks, str(track.id))
            self._assert_bilibili_schema_behavior(provider)
            self._record_external_evidence(provider, "upgrade_from_20261127", db.SCHEMA_VERSION)
        finally:
            if initialized:
                db.release_database()

    def test_sqlite_bilibili_clean_schema_and_20261127_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            database_uri = "sqlite:///" + (Path(directory) / "clean.sqlite").as_posix()
            db.init_database(database_uri)
            try:
                self._assert_bilibili_schema_behavior("sqlite")
            finally:
                db.release_database()
            self._run_bilibili_20261127_upgrade(
                "sqlite", "sqlite:///" + (Path(directory) / "upgrade.sqlite").as_posix()
            )

    def _assert_external_album_discovery_quota(self) -> None:
        self.assertTrue(db.db.table_exists("album_discovery_quota_lock"))
        self.assertTrue(db.db.table_exists("album_discovery_order"))
        now = datetime(2026, 11, 26, tzinfo=timezone.utc)
        start = Barrier(2, timeout=5)

        def reserve(storefront: str) -> AlbumReservationResult:
            start.wait()
            return reserve_album_download(
                "migration-test", "101", lambda: (1, True), storefront=storefront, now=now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, ("cn", "tr")))
        self.assertCountEqual(
            [result.status for result in results], ["reserved", "limit_reached"]
        )
        order = next(result.order for result in results if result.order is not None)
        self.assertTrue(mark_album_download_submitted(order, "oracle-test"))
        repeat = reserve_album_download(
            "migration-test", order.album_id, lambda: (0, True), storefront=order.storefront, now=now,
        )
        self.assertEqual(repeat.status, "existing")
        self.assertEqual(repeat.order.id, order.id)
        snapshot = get_album_download_quota("migration-test", 1, now=now)
        self.assertEqual(
            (snapshot.reserved, snapshot.submitted, snapshot.remaining), (0, 1, 0)
        )
        other = "tr" if order.storefront == "cn" else "cn"
        self.assertEqual(reserve_album_download(
            "migration-test", order.album_id, lambda: (2, True), storefront=other, now=now,
        ).status, "reserved")
        user = db.User.create(name="album-discovery-ci", password="test", salt="test")
        preview = db.AlbumDiscoveryPreview.create(
            user=user, library_key="migration-test", day=now.date(), payload="{}",
        )
        db.AlbumDiscoveryPreview.create(
            user=user, library_key="migration-test", storefront="tr", day=now.date(), payload="{}",
        )
        release = db.AlbumDiscoveryRelease.create(
            library_key="migration-test", album_id=order.album_id,
            album_url="https://music.apple.com/cn/album/" + order.album_id,
            title="Test release", artist="Test artist", expected_tracks='{"tracks":[]}',
        )
        db.AlbumDiscoveryRelease.create(
            library_key="migration-test", album_id=order.album_id, storefront="tr",
            album_url="https://music.apple.com/tr/album/" + order.album_id,
            title="Test release", artist="Test artist", expected_tracks='{"tracks":[]}',
        )
        selection = db.AlbumDiscoverySelection.create(
            user=user, release=release, representative_song_id="10101", evidence="[]", priority=0,
        )
        placement = db.AlbumDiscoveryPlacement.create(
            user=user, selection=selection, playlist_id=uuid4(),
            day=now.date(), track_id=uuid4(), position=4,
        )
        self.assertEqual(db.AlbumDiscoveryPlacement[placement.id].selection_id, selection.id)
        self.assertEqual(db.AlbumDiscoveryPreview[preview.id].payload, "{}")

    def _assert_external_discovery_index(self, provider: str) -> None:
        if provider == "postgres":
            row = db.db.execute_sql(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'emo_playback_context' "
                "AND indexname = %s",
                (self.DISCOVERY_INDEX_NAME,),
            ).fetchone()
            self.assertIsNotNone(row)
            for column_name in self.DISCOVERY_INDEX_COLUMNS:
                self.assertIn(column_name, row[0])
            return

        rows = db.db.execute_sql(
            "SELECT column_name FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() "
            "AND table_name = 'emo_playback_context' "
            "AND index_name = %s ORDER BY seq_in_index",
            (self.DISCOVERY_INDEX_NAME,),
        ).fetchall()
        self.assertEqual(
            tuple(row[0] for row in rows),
                self.DISCOVERY_INDEX_COLUMNS,
        )

    def _assert_external_r11_transaction_schema(self) -> None:
        device_columns = {
            row[0]
            for row in db.db.execute_sql(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'emo_device_playback_state'"
            ).fetchall()
        }
        self.assertTrue(
            {"context_epoch", "applied_control_version", "client_seq"}.issubset(
                device_columns
            )
        )
        tables = {
            row[0]
            for row in db.db.execute_sql(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name IN ("
                "'emo_playback_control_transaction', "
                "'emo_playback_prepare_transaction', "
                "'emo_playback_local_intent')"
            ).fetchall()
        }
        self.assertEqual(
            tables,
            {
                "emo_playback_control_transaction",
                "emo_playback_prepare_transaction",
                "emo_playback_local_intent",
            },
        )

    def _assert_external_r18_broadcast_schema(self) -> None:
        expected_tables = {
            model._meta.table_name for model in self.BROADCAST_MODELS
        }
        placeholders = ", ".join(["%s"] * len(expected_tables))
        rows = db.db.execute_sql(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_name IN (%s)" % placeholders,
            tuple(sorted(expected_tables)),
        ).fetchall()
        self.assertEqual({row[0] for row in rows}, expected_tables)
        for model in self.BROADCAST_MODELS:
            columns = {
                row[0]
                for row in db.db.execute_sql(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = %s",
                    (model._meta.table_name,),
                ).fetchall()
            }
            self.assertEqual(
                columns,
                {field.column_name for field in model._meta.sorted_fields},
                model._meta.table_name,
            )

    def _assert_external_columns_and_nullability(self, provider: str, model) -> None:
        if provider == "postgres":
            rows = db.db.execute_sql(
                "SELECT column_name, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (model._meta.table_name,),
            ).fetchall()
        else:
            rows = db.db.execute_sql(
                "SELECT column_name, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s",
                (model._meta.table_name,),
            ).fetchall()
        actual = {row[0]: row[1] for row in rows}
        expected = {
            field.column_name: field
            for field in model._meta.sorted_fields
        }
        self.assertEqual(set(actual), set(expected), model._meta.table_name)
        for column_name, field in expected.items():
            if field.primary_key:
                self.assertEqual(actual[column_name], "NO")
            elif field.null:
                self.assertEqual(actual[column_name], "YES", column_name)
            else:
                self.assertEqual(actual[column_name], "NO", column_name)

    def _assert_external_named_index(
        self,
        provider: str,
        table_name: str,
        index_name: str,
        columns,
    ) -> None:
        if provider == "postgres":
            row = db.db.execute_sql(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = 'public' AND tablename = %s "
                "AND indexname = %s",
                (table_name, index_name),
            ).fetchone()
            self.assertIsNotNone(row, index_name)
            index_definition = row[0].lower()
            for column_name in columns:
                self.assertIn(column_name, index_definition)
            return

        rows = db.db.execute_sql(
            "SELECT column_name FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = %s "
            "AND index_name = %s ORDER BY seq_in_index",
            (table_name, index_name),
        ).fetchall()
        self.assertEqual(tuple(row[0] for row in rows), tuple(columns), index_name)

    def _assert_external_unique_index(self, provider: str, table_name: str, columns):
        if provider == "postgres":
            rows = db.db.execute_sql(
                "SELECT tc.constraint_name, kcu.column_name, "
                "kcu.ordinal_position "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu "
                "ON tc.constraint_name = kcu.constraint_name "
                "AND tc.table_schema = kcu.table_schema "
                "AND tc.table_name = kcu.table_name "
                "WHERE tc.table_schema = 'public' AND tc.table_name = %s "
                "AND tc.constraint_type = 'UNIQUE' "
                "ORDER BY tc.constraint_name, kcu.ordinal_position",
                (table_name,),
            ).fetchall()
        else:
            rows = db.db.execute_sql(
                "SELECT index_name, column_name, seq_in_index "
                "FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = %s "
                "AND non_unique = 0 ORDER BY index_name, seq_in_index",
                (table_name,),
            ).fetchall()
        grouped = {}
        for row in rows:
            name = row[0]
            column_name = row[1]
            grouped.setdefault(name, []).append(column_name)
        self.assertIn(tuple(columns), {tuple(value) for value in grouped.values()})

    def _assert_external_core_schema_parity(self, provider: str) -> None:
        for model in self.CORE_MODELS:
            with self.subTest(provider=provider, table=model._meta.table_name):
                self._assert_external_columns_and_nullability(provider, model)
        self._assert_external_named_index(
            provider,
            "emo_playback_control_transaction",
            self.REQUEST_INDEX,
            (
                "requesting_client_id",
                "requesting_device_session_id",
                "requesting_connection_nonce",
                "requesting_connection_epoch",
                "status",
            ),
        )
        self._assert_external_named_index(
            provider,
            "emo_playback_control_transaction",
            self.AUTHORITY_INDEX,
            (
                "authority_client_id",
                "authority_device_session_id",
                "routed_connection_nonce",
                "routed_connection_epoch",
                "status",
            ),
        )
        self._assert_external_named_index(
            provider,
            "emo_playback_control_reconciliation",
            self.RECONCILIATION_INDEX,
            (
                "playback_context_id",
                "epoch",
                "through_control_version",
            ),
        )
        self._assert_external_unique_index(
            provider,
            "emo_playback_control_reconciliation",
            (
                "playback_context_id",
                "epoch",
                "reconciliation_control_version",
            ),
        )
        self._assert_external_named_index(
            provider,
            "emo_core_startup_recovery",
            self.RECOVERY_INDEX,
            ("status", "completed_at_ms"),
        )
        self._assert_external_unique_index(
            provider,
            "emo_core_startup_recovery",
            ("recovery_fingerprint",),
        )
        self._assert_external_named_index(
            provider,
            "emo_follow_safety_lease",
            self.FOLLOW_USER_INDEX,
            (
                "user_name",
                "phase",
                "follow_reconnect_grace_expires_at_ms",
            ),
        )
        self._assert_external_named_index(
            provider,
            "emo_follow_safety_lease",
            self.FOLLOW_SOURCE_INDEX,
            ("source_playback_context_id", "phase"),
        )
        for columns in (
            ("lease_fingerprint",),
            (
                "user_name",
                "follower_client_id",
                "follower_device_session_id",
            ),
            ("user_name", "suspended_playback_context_id"),
        ):
            self._assert_external_unique_index(
                provider,
                "emo_follow_safety_lease",
                columns,
            )
        for index_name, (table_name, columns) in self.RETENTION_INDEXES.items():
            self._assert_external_named_index(
                provider,
                table_name,
                index_name,
                columns,
            )
        self._assert_external_named_index(
            provider,
            "emo_playback_handoff",
            self.HANDOFF_PROVISIONAL_INDEX,
            ("playback_context_id", "context_epoch", "handoff_id"),
        )

    def _assert_sqlite_core_schema_parity(self) -> None:
        for model in self.CORE_MODELS:
            table_name = model._meta.table_name
            with self.subTest(table=table_name):
                table_info = db.db.execute_sql(
                    "PRAGMA table_info('%s')" % table_name
                ).fetchall()
                actual_columns = {row[1] for row in table_info}
                expected_fields = {
                    field.column_name: field
                    for field in model._meta.sorted_fields
                }
                self.assertEqual(actual_columns, set(expected_fields))
                self.assertEqual(
                    {row[1] for row in table_info if row[5]},
                    {field.column_name for field in expected_fields.values() if field.primary_key},
                )
                for row in table_info:
                    field = expected_fields[row[1]]
                    if field.primary_key:
                        continue
                    self.assertEqual(bool(row[3]), not field.null, row[1])

        def index_columns(index_name):
            return tuple(
                row[2]
                for row in db.db.execute_sql(
                    "PRAGMA index_info('%s')" % index_name
                ).fetchall()
            )

        self.assertEqual(
            index_columns(self.REQUEST_INDEX),
            (
                "requesting_client_id",
                "requesting_device_session_id",
                "requesting_connection_nonce",
                "requesting_connection_epoch",
                "status",
            ),
        )
        self.assertEqual(
            index_columns(self.AUTHORITY_INDEX),
            (
                "authority_client_id",
                "authority_device_session_id",
                "routed_connection_nonce",
                "routed_connection_epoch",
                "status",
            ),
        )
        self.assertEqual(
            index_columns(self.RECONCILIATION_INDEX),
            (
                "playback_context_id",
                "epoch",
                "through_control_version",
            ),
        )
        self.assertEqual(
            index_columns(self.RECOVERY_INDEX),
            ("status", "completed_at_ms"),
        )
        self.assertEqual(
            index_columns(self.FOLLOW_USER_INDEX),
            (
                "user_name",
                "phase",
                "follow_reconnect_grace_expires_at_ms",
            ),
        )
        self.assertEqual(
            index_columns(self.FOLLOW_SOURCE_INDEX),
            ("source_playback_context_id", "phase"),
        )
        for index_name, (_table_name, columns) in self.RETENTION_INDEXES.items():
            self.assertEqual(index_columns(index_name), columns, index_name)
        self.assertEqual(
            index_columns(self.HANDOFF_PROVISIONAL_INDEX),
            ("playback_context_id", "context_epoch", "handoff_id"),
        )

        for table_name, unique_columns in (
            (
                "emo_playback_control_transaction",
                ("playback_context_id", "epoch", "command_control_version"),
            ),
            (
                "emo_playback_control_reconciliation",
                (
                    "playback_context_id",
                    "epoch",
                    "reconciliation_control_version",
                ),
            ),
            (
                "emo_core_startup_recovery",
                ("recovery_fingerprint",),
            ),
            (
                "emo_follow_safety_lease",
                ("lease_fingerprint",),
            ),
            (
                "emo_follow_safety_lease",
                (
                    "user_name",
                    "follower_client_id",
                    "follower_device_session_id",
                ),
            ),
            (
                "emo_follow_safety_lease",
                ("user_name", "suspended_playback_context_id"),
            ),
        ):
            indexes = db.db.execute_sql(
                "PRAGMA index_list('%s')" % table_name
            ).fetchall()
            self.assertIn(
                unique_columns,
                {
                    index_columns(row[1])
                    for row in indexes
                    if row[2]
                },
            )

    @staticmethod
    def _legacy_id(provider: str, number: int) -> str:
        if provider == "postgres":
            return "00000000-0000-0000-0000-%012d" % number
        if provider == "mysql":
            return "%032d" % number
        return "00000000-0000-0000-0000-%012d" % number

    def _create_20260728_fixture(self, provider: str, database) -> None:
        self._create_library_tables(provider, database)
        key_column = '"key"' if provider == "postgres" else "`key`" if provider == "mysql" else "key"
        id_type = "UUID" if provider == "postgres" else "CHAR(32)" if provider == "mysql" else "CHAR(36)"
        timestamp_type = "TIMESTAMP" if provider == "postgres" else "DATETIME"
        context_id = self._legacy_id(provider, 1)
        root_id = self._legacy_id(provider, 2)
        dependent_id = self._legacy_id(provider, 3)
        terminal_id = self._legacy_id(provider, 4)
        local_intent_id = self._legacy_id(provider, 6)
        handoff_id = self._legacy_id(provider, 7)
        statements = [
            "CREATE TABLE meta (%s VARCHAR(32) PRIMARY KEY, value VARCHAR(256) NOT NULL)" % key_column,
            "INSERT INTO meta (%s, value) VALUES ('schema_version', '20260728')" % key_column,
            """
            CREATE TABLE emo_playback_context (
                id %s PRIMARY KEY,
                playback_context_id VARCHAR(128) NOT NULL UNIQUE,
                user_name VARCHAR(64) NOT NULL,
                authority_client_id VARCHAR(128),
                authority_device_session_id VARCHAR(128),
                origin_client_id VARCHAR(128),
                timeline_id VARCHAR(128),
                creation_fingerprint VARCHAR(64),
                lifecycle VARCHAR(16) NOT NULL DEFAULT 'active',
                queue_json TEXT NOT NULL,
                current_index INTEGER NOT NULL DEFAULT 0,
                track_id VARCHAR(128),
                state VARCHAR(32) NOT NULL DEFAULT 'idle',
                position_ms INTEGER NOT NULL DEFAULT 0,
                volume INTEGER,
                queue_revision INTEGER NOT NULL DEFAULT 1,
                control_version INTEGER NOT NULL DEFAULT 1,
                version INTEGER NOT NULL DEFAULT 1,
                epoch INTEGER NOT NULL DEFAULT 1,
                playback_json TEXT,
                closed_at %s,
                created_at %s NOT NULL,
                updated_at %s NOT NULL
            )
            """ % (id_type, timestamp_type, timestamp_type, timestamp_type),
            """
            CREATE TABLE emo_playback_control_transaction (
                id %s PRIMARY KEY,
                playback_context_id VARCHAR(128) NOT NULL,
                user_name VARCHAR(64) NOT NULL,
                epoch INTEGER NOT NULL,
                command_control_version INTEGER NOT NULL,
                requesting_client_id VARCHAR(128) NOT NULL,
                authority_client_id VARCHAR(128) NOT NULL,
                authority_device_session_id VARCHAR(128) NOT NULL,
                routed_connection_nonce VARCHAR(128) NOT NULL,
                routed_connection_epoch INTEGER NOT NULL DEFAULT 1,
                action VARCHAR(64) NOT NULL,
                accepted_target_json TEXT NOT NULL,
                status VARCHAR(32) NOT NULL DEFAULT 'pending',
                error_code VARCHAR(64),
                depends_on_control_version INTEGER,
                accepted_at_ms BIGINT NOT NULL,
                execution_timeout_ms INTEGER NOT NULL,
                watchdog_deadline_at_ms BIGINT NOT NULL,
                applied_control_version INTEGER,
                terminal_fingerprint VARCHAR(64),
                terminal_at_ms BIGINT,
                created_at %s NOT NULL,
                updated_at %s NOT NULL,
                UNIQUE(playback_context_id, epoch, command_control_version)
            )
            """ % (id_type, timestamp_type, timestamp_type),
            """
            CREATE TABLE emo_playback_local_intent (
                id %s PRIMARY KEY,
                playback_context_id VARCHAR(128) NOT NULL,
                user_name VARCHAR(64) NOT NULL,
                epoch INTEGER NOT NULL,
                intent_id VARCHAR(128) NOT NULL,
                authority_client_id VARCHAR(128) NOT NULL,
                authority_device_session_id VARCHAR(128) NOT NULL,
                request_fingerprint VARCHAR(64) NOT NULL,
                canonical_update_json TEXT NOT NULL,
                control_version INTEGER NOT NULL,
                superseded_through_control_version INTEGER NOT NULL,
                created_at %s NOT NULL,
                updated_at %s NOT NULL,
                UNIQUE(playback_context_id, epoch, intent_id)
            )
            """ % (id_type, timestamp_type, timestamp_type),
            """
            CREATE TABLE emo_playback_handoff (
                id %s PRIMARY KEY,
                handoff_id VARCHAR(128) NOT NULL UNIQUE,
                request_id VARCHAR(128),
                playback_context_id VARCHAR(128) NOT NULL,
                user_name VARCHAR(64) NOT NULL,
                source_client_id VARCHAR(128) NOT NULL,
                target_client_id VARCHAR(128) NOT NULL,
                origin_client_id VARCHAR(128),
                status VARCHAR(32) NOT NULL,
                base_control_version INTEGER NOT NULL DEFAULT 0,
                snapshot_json TEXT,
                error_code VARCHAR(64),
                error_message TEXT,
                created_at %s NOT NULL,
                updated_at %s NOT NULL
            )
            """ % (id_type, timestamp_type, timestamp_type),
            """
            INSERT INTO emo_playback_handoff (
                id, handoff_id, request_id, playback_context_id, user_name,
                source_client_id, target_client_id, origin_client_id, status,
                base_control_version, snapshot_json, error_code, error_message,
                created_at, updated_at
            ) VALUES (
                '%s', 'legacy-handoff-1', 'legacy-handoff-request-1',
                'context-active', 'alice', 'player-1', 'player-2',
                'controller-1', 'failed', 10, '{}', 'restart',
                'legacy terminal', '2026-08-07 00:02:40',
                '2026-08-07 00:02:40'
            )
            """ % handoff_id,
            """
            INSERT INTO emo_playback_local_intent (
                id, playback_context_id, user_name, epoch, intent_id,
                authority_client_id, authority_device_session_id,
                request_fingerprint, canonical_update_json, control_version,
                superseded_through_control_version, created_at, updated_at
            ) VALUES (
                '%s', 'context-active', 'alice', 2, 'legacy-intent-1',
                'player-1', 'device-1',
                'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',
                '{"state":"paused"}', 9, 8,
                '2026-08-07 00:02:30', '2026-08-07 00:02:30'
            )
            """ % local_intent_id,
            """
            INSERT INTO emo_playback_context (
                id, playback_context_id, user_name, authority_client_id,
                authority_device_session_id, origin_client_id, timeline_id,
                creation_fingerprint, lifecycle, queue_json, current_index,
                track_id, state, position_ms, queue_revision, control_version,
                version, epoch, created_at, updated_at
            ) VALUES (
                '%s', 'context-active', 'alice', 'player-1', 'device-1',
                'player-1', 'timeline-active', 'fingerprint-active', 'active',
                '["song-1"]', 0, 'song-1', 'paused', 0, 4, 10, 12, 2,
                '2026-08-07 00:00:00', '2026-08-07 00:01:00'
            )
            """ % context_id,
            """
            INSERT INTO emo_playback_context (
                id, playback_context_id, user_name, authority_client_id,
                authority_device_session_id, origin_client_id, timeline_id,
                creation_fingerprint, lifecycle, queue_json, current_index,
                track_id, state, position_ms, queue_revision, control_version,
                version, epoch, closed_at, created_at, updated_at
            ) VALUES (
                '%s', 'context-closed', 'alice', 'player-1', 'device-1',
                'player-1', 'timeline-closed', 'fingerprint-closed', 'closed',
                '[]', 0, NULL, 'idle', 0, 5, 13, 14, 3,
                '2026-08-07 00:02:00', '2026-08-07 00:00:00',
                '2026-08-07 00:02:00'
            )
            """ % self._legacy_id(provider, 5),
            """
            INSERT INTO emo_playback_control_transaction (
                id, playback_context_id, user_name, epoch,
                command_control_version, requesting_client_id,
                authority_client_id, authority_device_session_id,
                routed_connection_nonce, action, accepted_target_json,
                status, accepted_at_ms, execution_timeout_ms,
                watchdog_deadline_at_ms, created_at, updated_at
            ) VALUES (
                '%s', 'context-active', 'alice', 2, 10, 'controller-1',
                'player-1', 'device-1', 'routed-nonce-1', 'player.play',
                '{"state":"playing"}', 'pending', 1780000001000, 15000,
                1780000018000, '2026-08-07 00:03:00', '2026-08-07 00:03:00'
            )
            """ % root_id,
            """
            INSERT INTO emo_playback_control_transaction (
                id, playback_context_id, user_name, epoch,
                command_control_version, requesting_client_id,
                authority_client_id, authority_device_session_id,
                routed_connection_nonce, action, accepted_target_json,
                status, error_code, depends_on_control_version,
                accepted_at_ms, execution_timeout_ms,
                watchdog_deadline_at_ms, created_at, updated_at
            ) VALUES (
                '%s', 'context-active', 'alice', 2, 11, 'controller-1',
                'player-1', 'device-1', 'routed-nonce-1', 'player.pause',
                '{"state":"paused"}', 'pending', NULL, 10,
                1780000002000, 15000, 1780000019000,
                '2026-08-07 00:04:00', '2026-08-07 00:04:00'
            )
            """ % dependent_id,
            """
            INSERT INTO emo_playback_control_transaction (
                id, playback_context_id, user_name, epoch,
                command_control_version, requesting_client_id,
                authority_client_id, authority_device_session_id,
                routed_connection_nonce, action, accepted_target_json,
                status, error_code, accepted_at_ms, execution_timeout_ms,
                watchdog_deadline_at_ms, applied_control_version,
                terminal_fingerprint, terminal_at_ms, created_at, updated_at
            ) VALUES (
                '%s', 'context-active', 'alice', 2, 12, 'controller-2',
                'player-1', 'device-1', 'routed-nonce-2', 'player.seek',
                '{"positionMs":1000}', 'committed', NULL,
                1780000003000, 15000, 1780000020000, 12,
                'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
                1780000009000, '2026-08-07 00:05:00', '2026-08-07 00:05:00'
            )
            """ % terminal_id,
        ]
        for statement in statements:
            database.execute_sql(statement)

    def _assert_20260728_upgrade_rows(self) -> None:
        context_rows = db.db.execute_sql(
            "SELECT playback_context_id, lifecycle, epoch, version, "
            "queue_revision, control_version, closed_at, "
            "%s FROM emo_playback_context ORDER BY playback_context_id"
            % ", ".join(self.CLOSE_FIELDS)
        ).fetchall()
        self.assertEqual(len(context_rows), 2)
        for row in context_rows:
            self.assertTrue(all(value is None for value in row[7:]))
        self.assertEqual(context_rows[0][0], "context-active")
        self.assertEqual(context_rows[0][1:6], ("active", 2, 12, 4, 10))
        self.assertIsNone(context_rows[0][6])
        self.assertEqual(context_rows[1][0], "context-closed")
        self.assertEqual(context_rows[1][1:6], ("closed", 3, 14, 5, 13))
        self.assertIsNotNone(context_rows[1][6])

        control_rows = db.db.execute_sql(
            "SELECT command_control_version, status, "
            "depends_on_control_version, requesting_device_session_id, "
            "requesting_connection_nonce, requesting_connection_epoch, "
            "effective_at_server_ms, execution_eligible_at_ms, error_message, "
            "reconciled_by_control_version, accepted_at_ms, "
            "watchdog_deadline_at_ms, terminal_fingerprint, terminal_at_ms "
            "FROM emo_playback_control_transaction "
            "ORDER BY command_control_version"
        ).fetchall()
        self.assertEqual(len(control_rows), 3)
        self.assertEqual(
            tuple(row[0:3] for row in control_rows),
            ((10, "pending", None), (11, "pending", 10), (12, "committed", None)),
        )
        for row in control_rows:
            self.assertEqual(row[3:10], (None, None, None, None, None, None, None))
        self.assertEqual(control_rows[0][10:12], (1780000001000, 1780000018000))
        self.assertEqual(control_rows[1][10:12], (1780000002000, 1780000019000))
        self.assertEqual(control_rows[2][10:12], (1780000003000, 1780000020000))
        self.assertEqual(
            control_rows[2][12:],
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                1780000009000,
            ),
        )
        self.assertEqual(
            db.db.execute_sql(
                "SELECT COUNT(*) FROM emo_playback_control_reconciliation"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            db.db.execute_sql(
                "SELECT intent_id, control_version, "
                "superseded_through_control_version "
                "FROM emo_playback_local_intent"
            ).fetchone(),
            ("legacy-intent-1", 9, 8),
        )
        handoff_row = db.db.execute_sql(
            "SELECT handoff_id, status, source_client_id, target_client_id, "
            "%s FROM emo_playback_handoff WHERE handoff_id = "
            "'legacy-handoff-1'" % ", ".join(
                self.HANDOFF_GENERATION_FIELDS
                + self.HANDOFF_PROVISIONAL_FIELDS
            )
        ).fetchone()
        self.assertEqual(
            handoff_row[:4],
            ("legacy-handoff-1", "failed", "player-1", "player-2"),
        )
        self.assertEqual(handoff_row[4:], (None,) * 8)

    def _assert_large_epoch_round_trip(self) -> None:
        accepted_at_ms = 2**31 + 1000
        eligible_at_ms = 2**31 + 2000
        watchdog_at_ms = 2**31 + 17000
        terminal_at_ms = 2**31 + 18000
        record = db.EmoPlaybackControlTransaction.create(
            playback_context_id="context-active",
            user_name="alice",
            epoch=2,
            command_control_version=13,
            requesting_client_id="controller-large",
            authority_client_id="player-1",
            authority_device_session_id="device-1",
            routed_connection_nonce="routed-large",
            routed_connection_epoch=1,
            requesting_device_session_id="controller-device",
            requesting_connection_nonce="requester-large",
            requesting_connection_epoch=4,
            action="player.play",
            accepted_target_json='{"state":"playing"}',
            status="failed",
            error_code="execution_unknown",
            accepted_at_ms=accepted_at_ms,
            execution_timeout_ms=15000,
            watchdog_deadline_at_ms=watchdog_at_ms,
            effective_at_server_ms=eligible_at_ms,
            execution_eligible_at_ms=eligible_at_ms,
            terminal_fingerprint="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            terminal_at_ms=terminal_at_ms,
        )
        record = db.EmoPlaybackControlTransaction.get_by_id(record.id)
        self.assertEqual(record.accepted_at_ms, accepted_at_ms)
        self.assertEqual(record.effective_at_server_ms, eligible_at_ms)
        self.assertEqual(record.execution_eligible_at_ms, eligible_at_ms)
        self.assertEqual(record.watchdog_deadline_at_ms, watchdog_at_ms)
        self.assertEqual(record.terminal_at_ms, terminal_at_ms)

    def _assert_20260728_recovery_rows(self) -> None:
        rows = db.db.execute_sql(
            "SELECT command_control_version, status, error_code, "
            "depends_on_control_version, execution_eligible_at_ms, "
            "terminal_fingerprint, terminal_at_ms "
            "FROM emo_playback_control_transaction "
            "ORDER BY command_control_version"
        ).fetchall()
        self.assertEqual(
            tuple(row[0:4] for row in rows),
            (
                (10, "failed", "execution_unknown", None),
                (11, "failed", "dependency_failed", 10),
                (12, "committed", None, None),
            ),
        )
        self.assertIsNone(rows[0][4])
        self.assertIsNone(rows[1][4])
        self.assertIsNotNone(rows[0][5])
        self.assertIsNotNone(rows[1][5])
        self.assertIsNotNone(rows[0][6])
        self.assertEqual(rows[0][6], rows[1][6])
        self.assertEqual(
            rows[2][5:],
            (
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                1780000009000,
            ),
        )

    def test_sqlite_20260708_upgrade_preserves_context_and_normalizes_cursors(self):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        try:
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE meta (key CHAR(32) PRIMARY KEY, value CHAR(256) NOT NULL);
                INSERT INTO meta (key, value) VALUES ('schema_version', '20260708');
                CREATE TABLE emo_playback_context (
                    id CHAR(36) PRIMARY KEY,
                    playback_context_id VARCHAR(128) NOT NULL UNIQUE,
                    user_name VARCHAR(64) NOT NULL,
                    authority_client_id VARCHAR(128),
                    origin_client_id VARCHAR(128),
                    queue_json TEXT NOT NULL,
                    current_index INTEGER NOT NULL DEFAULT 0,
                    track_id VARCHAR(128),
                    state VARCHAR(32) NOT NULL DEFAULT 'stopped',
                    position_ms INTEGER NOT NULL DEFAULT 0,
                    volume INTEGER,
                    queue_revision INTEGER NOT NULL DEFAULT 1,
                    control_version INTEGER NOT NULL DEFAULT 1,
                    version INTEGER NOT NULL DEFAULT 1,
                    epoch INTEGER NOT NULL DEFAULT 1,
                    playback_json TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                );
                INSERT INTO emo_playback_context (
                    id, playback_context_id, user_name, authority_client_id,
                    origin_client_id, queue_json, current_index, track_id,
                    state, position_ms, queue_revision, control_version,
                    version, epoch, created_at, updated_at
                ) VALUES (
                    'context-row-1', 'context-1', 'alice', 'phone-1',
                    'phone-1', '["song-2","song-1"]', 0, 'song-2',
                    'closed', 1200, 0, 0, 0, 0,
                    '2026-07-08 00:00:00', '2026-07-08 00:01:00'
                );
                CREATE TABLE emo_device_playback_state (
                    id CHAR(36) PRIMARY KEY,
                    playback_context_id VARCHAR(128) NOT NULL,
                    device_session_id VARCHAR(128) NOT NULL,
                    owner_client_id VARCHAR(128) NOT NULL,
                    user_name VARCHAR(64) NOT NULL,
                    state VARCHAR(32) NOT NULL,
                    track_id VARCHAR(128),
                    position_ms INTEGER NOT NULL DEFAULT 0,
                    volume INTEGER,
                    is_authority INTEGER NOT NULL DEFAULT 0,
                    mode VARCHAR(32) NOT NULL DEFAULT 'normal',
                    playback_json TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    UNIQUE(playback_context_id, owner_client_id)
                );
                CREATE TABLE emo_playback_handoff (
                    id CHAR(36) PRIMARY KEY,
                    handoff_id VARCHAR(128) NOT NULL UNIQUE,
                    request_id VARCHAR(128),
                    playback_context_id VARCHAR(128) NOT NULL,
                    user_name VARCHAR(64) NOT NULL,
                    source_client_id VARCHAR(128) NOT NULL,
                    target_client_id VARCHAR(128) NOT NULL,
                    origin_client_id VARCHAR(128),
                    status VARCHAR(32) NOT NULL,
                    base_control_version INTEGER NOT NULL DEFAULT 0,
                    snapshot_json TEXT,
                    error_code VARCHAR(64),
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                );
                """
            )
            connection.close()

            db.init_database("sqlite:///" + path)
            row = db.db.execute_sql(
                "SELECT authority_device_session_id, timeline_id, "
                "creation_fingerprint, lifecycle, state, queue_revision, "
                "control_version, version, epoch, closed_at "
                "FROM emo_playback_context WHERE playback_context_id = 'context-1'"
            ).fetchone()

            self.assertIsNone(row[0])
            self.assertEqual(row[1], "playback:context-1")
            self.assertIsNone(row[2])
            self.assertEqual(row[3], "closed")
            self.assertEqual(row[4], "stopped")
            self.assertEqual(row[5:9], (1, 1, 1, 1))
            self.assertIsNotNone(row[9])
            index_columns = tuple(
                row[2]
                for row in db.db.execute_sql(
                    "PRAGMA index_info('%s')" % self.DISCOVERY_INDEX_NAME
                ).fetchall()
            )
            self.assertEqual(index_columns, self.DISCOVERY_INDEX_COLUMNS)
            device_columns = {
                row[1]
                for row in db.db.execute_sql(
                    "PRAGMA table_info('emo_device_playback_state')"
                ).fetchall()
            }
            self.assertTrue(
                {
                    "context_epoch",
                    "applied_control_version",
                    "client_seq",
                }.issubset(device_columns)
            )
            transaction_tables = {
                row[0]
                for row in db.db.execute_sql(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ("
                    "'emo_playback_control_transaction', "
                    "'emo_playback_control_reconciliation', "
                    "'emo_playback_prepare_transaction', "
                    "'emo_playback_local_intent')"
                ).fetchall()
            }
            self.assertEqual(
                transaction_tables,
                {
                    "emo_playback_control_transaction",
                    "emo_playback_control_reconciliation",
                    "emo_playback_prepare_transaction",
                    "emo_playback_local_intent",
                },
            )
            self._assert_sqlite_core_schema_parity()
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
        finally:
            db.release_database()
            os.remove(path)

    def test_all_provider_schemas_and_migrations_declare_strict_context_fields(self):
        root = Path(__file__).resolve().parents[2] / "supysonic" / "schema"
        required_fields = {
            "authority_device_session_id",
            "timeline_id",
            "creation_fingerprint",
            "lifecycle",
            "closed_at",
        }

        for provider in ("sqlite", "postgres", "mysql"):
            with self.subTest(provider=provider):
                base_schema = (root / (provider + ".sql")).read_text("utf-8")
                migration = (
                    root / "migration" / provider / "20260712.sql"
                ).read_text("utf-8")
                discovery_migration = (
                    root / "migration" / provider / "20260715.sql"
                ).read_text("utf-8")
                transaction_migration = (
                    root / "migration" / provider / "20260717.sql"
                ).read_text("utf-8")
                broadcast_migration = (
                    root / "migration" / provider / "20260726.sql"
                ).read_text("utf-8")
                feedback_migration = (
                    root / "migration" / provider / "20260727.sql"
                ).read_text("utf-8")
                intent_authority_migration = (
                    root / "migration" / provider / "20260728.sql"
                ).read_text("utf-8")
                phase2a_migration = (
                    root / "migration" / provider / "20260807.sql"
                ).read_text("utf-8")
                startup_recovery_migration = (
                    root / "migration" / provider / "20260809.sql"
                ).read_text("utf-8")
                retention_migration = (
                    root / "migration" / provider / "20260810.sql"
                ).read_text("utf-8")
                follow_migration = (
                    root / "migration" / provider / "20260811.sql"
                ).read_text("utf-8")
                handoff_migration = (
                    root / "migration" / provider / "20260812.sql"
                ).read_text("utf-8")
                handoff_lane_migration = (
                    root / "migration" / provider / "20260813.sql"
                ).read_text("utf-8")
                decommission_migration = (
                    root / "migration" / provider / "20260814.sql"
                ).read_text("utf-8")
                for field_name in required_fields:
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, migration)
                for field_name in self.CLOSE_FIELDS:
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, phase2a_migration)
                timestamp_type = "TIMESTAMP" if provider == "postgres" else "DATETIME"
                for time_fields, migration_name, migration_sql in (
                    (
                        self.BROADCAST_TIME_FIELDS,
                        "broadcast migration",
                        broadcast_migration,
                    ),
                    (
                        self.DECOMMISSION_TIME_FIELDS,
                        "decommission migration",
                        decommission_migration,
                    ),
                ):
                    for sql_name, sql in (
                        ("base schema", base_schema),
                        (migration_name, migration_sql),
                    ):
                        if provider == "postgres":
                            self.assertNotIn(
                                "DATETIME",
                                self._sql_identifier_tokens(sql),
                                "%s contains an independent DATETIME type token"
                                % sql_name,
                            )
                        for table_name, field_names in time_fields.items():
                            table_match = re.search(
                                r"CREATE TABLE IF NOT EXISTS\s+%s\s*\((.*?)\);"
                                % re.escape(table_name),
                                sql,
                                flags=re.DOTALL | re.IGNORECASE,
                            )
                            self.assertIsNotNone(table_match, table_name)
                            table_sql = table_match.group(1)
                            for field_name in field_names:
                                self.assertRegex(
                                    table_sql,
                                    r"\b%s\s+%s\b"
                                    % (re.escape(field_name), timestamp_type),
                                )
                self.assertIn("queue_revision", migration)
                self.assertIn("control_version", migration)
                self.assertIn("version", migration)
                self.assertIn("epoch", migration)
                self.assertIn(self.DISCOVERY_INDEX_NAME, base_schema)
                self.assertIn(
                    self.DISCOVERY_INDEX_NAME,
                    discovery_migration,
                )
                for column_name in self.DISCOVERY_INDEX_COLUMNS:
                    self.assertIn(column_name, discovery_migration)
                for field_name in (
                    "context_epoch",
                    "applied_control_version",
                    "client_seq",
                    "emo_playback_control_transaction",
                    "emo_playback_prepare_transaction",
                    "emo_playback_local_intent",
                    "requesting_client_id",
                    "watchdog_deadline_at_ms",
                    "request_fingerprint",
                    "superseded_through_control_version",
                ):
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, transaction_migration)
                for field_name in self.CONTROL_NEW_FIELDS:
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, phase2a_migration)
                for field_name in (
                    "emo_playback_control_reconciliation",
                    "reconciliation_control_version",
                    "from_applied_control_version",
                    "through_control_version",
                    "trigger_kind",
                    "trigger_command_control_version",
                    "actual_fact_fingerprint",
                    "actual_fact_json",
                    "canonical_update_json",
                    "server_updated_at_ms",
                ):
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, phase2a_migration)
                self.assertIn(self.REQUEST_INDEX, base_schema)
                self.assertIn(self.AUTHORITY_INDEX, base_schema)
                self.assertIn(self.RECONCILIATION_INDEX, base_schema)
                self.assertIn(self.REQUEST_INDEX, phase2a_migration)
                self.assertIn(self.AUTHORITY_INDEX, phase2a_migration)
                self.assertIn(self.RECONCILIATION_INDEX, phase2a_migration)
                for field in db.EmoCoreStartupRecovery._meta.sorted_fields:
                    self.assertIn(field.column_name, base_schema)
                    self.assertIn(
                        field.column_name,
                        startup_recovery_migration,
                    )
                self.assertIn(self.RECOVERY_INDEX, base_schema)
                self.assertIn(
                    self.RECOVERY_INDEX,
                    startup_recovery_migration,
                )
                for index_name, (_table_name, columns) in (
                    self.RETENTION_INDEXES.items()
                ):
                    self.assertIn(index_name, base_schema)
                    self.assertIn(index_name, retention_migration)
                    for column_name in columns:
                        self.assertIn(column_name, retention_migration)
                for field in db.EmoFollowSafetyLease._meta.sorted_fields:
                    self.assertIn(field.column_name, base_schema)
                    self.assertIn(field.column_name, follow_migration)
                for index_name in (
                    self.FOLLOW_USER_INDEX,
                    self.FOLLOW_SOURCE_INDEX,
                ):
                    self.assertIn(index_name, base_schema)
                    self.assertIn(index_name, follow_migration)
                for field_name in self.HANDOFF_GENERATION_FIELDS:
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, handoff_migration)
                for field_name in self.HANDOFF_PROVISIONAL_FIELDS:
                    self.assertIn(field_name, base_schema)
                    self.assertIn(field_name, handoff_lane_migration)
                self.assertIn(self.HANDOFF_PROVISIONAL_INDEX, base_schema)
                self.assertIn(
                    self.HANDOFF_PROVISIONAL_INDEX,
                    handoff_lane_migration,
                )
                for table_name in (
                    "emo_broadcast",
                    "emo_broadcast_intent_outcome",
                    "emo_broadcast_fence",
                    "emo_broadcast_participant",
                    "emo_broadcast_revision",
                    "emo_broadcast_delivery",
                    "emo_broadcast_feedback_settlement",
                    "emo_broadcast_terminal_recovery",
                ):
                    self.assertIn(table_name, base_schema)
                    self.assertIn(table_name, broadcast_migration)
                for table_name in self.DECOMMISSION_TIME_FIELDS:
                    self.assertIn(table_name, base_schema)
                    self.assertIn(table_name, decommission_migration)
                for index_name in self.DECOMMISSION_INDEXES:
                    self.assertIn(index_name, base_schema)
                    self.assertIn(index_name, decommission_migration)
                for model in self.BROADCAST_MODELS:
                    for field in model._meta.sorted_fields:
                        self.assertIn(field.column_name, base_schema)
                        if model in self.DECOMMISSION_MODELS:
                            migration = decommission_migration
                        elif field.column_name in {
                                "applied_at_server_ms",
                                "failed_error_message",
                                "timed_out_broadcast_revision",
                        }:
                            migration = feedback_migration
                        elif (
                            model is db.EmoBroadcastIntentOutcome
                            and field.column_name
                            in {
                                "authority_client_id",
                                "authority_device_session_id",
                            }
                        ):
                            migration = intent_authority_migration
                        else:
                            migration = broadcast_migration
                        self.assertIn(field.column_name, migration)

    def test_sqlite_broadcast_model_schema_parity(self):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        try:
            db.init_database("sqlite:///" + path)
            for model in self.BROADCAST_MODELS + self.CORE_MODELS:
                with self.subTest(table=model._meta.table_name):
                    columns = {
                        row[1]
                        for row in db.db.execute_sql(
                            "PRAGMA table_info('%s')" % model._meta.table_name
                        ).fetchall()
                    }
                    self.assertEqual(
                        columns,
                        {
                            field.column_name
                            for field in model._meta.sorted_fields
                        },
                    )
            self._assert_sqlite_core_schema_parity()
        finally:
            db.release_database()
            os.remove(path)

    def test_sqlite_retention_indexes_are_executable_query_plans(self):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        try:
            db.init_database("sqlite:///" + path)
            for index_name, (table_name, _columns) in (
                self.RETENTION_INDEXES.items()
            ):
                with self.subTest(index=index_name):
                    plan = db.db.execute_sql(
                        "EXPLAIN QUERY PLAN SELECT * FROM %s INDEXED BY %s LIMIT 1"
                        % (table_name, index_name)
                    ).fetchall()
                    self.assertIn(
                        index_name,
                        " ".join(str(value) for row in plan for value in row),
                    )
        finally:
            db.release_database()
            os.remove(path)

    def test_sqlite_20260810_forward_migration_creates_follow_lease_schema(self):
        handle, path = tempfile.mkstemp()
        os.close(handle)
        initialized = False
        try:
            database_uri = "sqlite:///" + path
            db.init_database(database_uri)
            initialized = True
            db.db.execute_sql("DROP TABLE emo_follow_safety_lease")
            db.db.execute_sql("DROP TABLE emo_playback_handoff")
            db.db.execute_sql(
                """
                CREATE TABLE emo_playback_handoff (
                    id CHAR(36) PRIMARY KEY,
                    handoff_id VARCHAR(128) NOT NULL UNIQUE,
                    request_id VARCHAR(128),
                    playback_context_id VARCHAR(128) NOT NULL,
                    user_name VARCHAR(64) NOT NULL,
                    source_client_id VARCHAR(128) NOT NULL,
                    target_client_id VARCHAR(128) NOT NULL,
                    origin_client_id VARCHAR(128),
                    status VARCHAR(32) NOT NULL,
                    base_control_version INTEGER NOT NULL DEFAULT 0,
                    snapshot_json TEXT,
                    error_code VARCHAR(64),
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
            (
                db.Meta.update(value="20260810")
                .where(db.Meta.key == "schema_version")
                .execute()
            )
            db.release_database()
            initialized = False

            db.init_database(database_uri)
            initialized = True
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self._assert_sqlite_core_schema_parity()
            self.assertEqual(db.EmoFollowSafetyLease.select().count(), 0)
        finally:
            if initialized:
                db.release_database()
            os.remove(path)

    def _run_20260728_non_empty_upgrade(self, provider: str, database_uri: str) -> None:
        database_available = False
        initialized = False
        try:
            if provider == "sqlite":
                handle, path = tempfile.mkstemp()
                os.close(handle)
                database_uri = "sqlite:///" + path
            else:
                self._reset_external_database(provider, database_uri)
            database = connect_database(database_uri)
            database.connect()
            database_available = True
            self._create_20260728_fixture(provider, database)
            database.close()

            db.init_database(database_uri)
            initialized = True
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self._assert_20260728_upgrade_rows()
            context_before = db.db.execute_sql(
                "SELECT playback_context_id, lifecycle, epoch, version, "
                "queue_revision, control_version, state, current_index, "
                "track_id, position_ms FROM emo_playback_context "
                "ORDER BY playback_context_id"
            ).fetchall()
            recovery = recoverPendingPlaybackControlsForStartup(1780000030000)
            self.assertTrue(recovery["mutated"])
            self.assertEqual(recovery["recovery"]["pendingCount"], 2)
            self.assertEqual(
                recovery["recovery"]["incompleteGenerationCount"],
                2,
            )
            self.assertEqual(recovery["recovery"]["recoveredRootCount"], 1)
            self.assertEqual(
                recovery["recovery"]["recoveredDependencyCount"],
                1,
            )
            self._assert_20260728_recovery_rows()
            self.assertEqual(
                db.db.execute_sql(
                    "SELECT playback_context_id, lifecycle, epoch, version, "
                    "queue_revision, control_version, state, current_index, "
                    "track_id, position_ms FROM emo_playback_context "
                    "ORDER BY playback_context_id"
                ).fetchall(),
                context_before,
            )
            db.release_database()
            initialized = False

            db.init_database(database_uri)
            initialized = True
            self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
            self._assert_20260728_recovery_rows()
            replay = recoverPendingPlaybackControlsForStartup(1780000040000)
            self.assertFalse(replay["mutated"])
            self.assertEqual(replay["recoveredTransactions"], [])
            marker_count = len(listCoreStartupRecoveries())
            self.assertEqual(marker_count, 2)
            second_replay = recoverPendingPlaybackControlsForStartup(
                1780000050000
            )
            self.assertFalse(second_replay["mutated"])
            self.assertEqual(len(listCoreStartupRecoveries()), marker_count)
            self._assert_large_epoch_round_trip()
        finally:
            if initialized:
                db.release_database()
            if provider == "sqlite":
                os.remove(database_uri[len("sqlite:///"):])
            elif database_available:
                self._reset_external_database(provider, database_uri)

    def test_sqlite_20260728_non_empty_upgrade_preserves_rows(self):
        self._run_20260728_non_empty_upgrade("sqlite", "")

    def test_postgres_runtime_clean_schema_and_20260708_upgrade(self):
        database_uri = os.environ.get("SUPYSONIC_TEST_POSTGRES_URI")
        if not database_uri:
            self.skipTest("SUPYSONIC_TEST_POSTGRES_URI is not configured")
        self._assert_external_provider_migration("postgres", database_uri)

    def test_mysql_runtime_clean_schema_and_20260708_upgrade(self):
        database_uri = os.environ.get("SUPYSONIC_TEST_MYSQL_URI")
        if not database_uri:
            self.skipTest("SUPYSONIC_TEST_MYSQL_URI is not configured")
        self._assert_external_provider_migration("mysql", database_uri)


if __name__ == "__main__":
    unittest.main()
