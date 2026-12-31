import hashlib
import json
import shutil
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from mediafile import MediaFile

from supysonic import db
from supysonic.album_discovery_candidates import (
    AlbumDiscoveryCandidate,
    AlbumDiscoveryCandidates,
    AlbumDiscoveryEvidence,
)
from supysonic.album_discovery_catalog import CatalogAlbum, CatalogTrack
from supysonic.album_discovery_daily import get_ready_discovery_selections, select_daily_discovery
from supysonic.album_discovery_oracle import DeliveryFile, DeliveryManifest, OracleAlbumState
from supysonic.album_discovery_quota import get_album_download_order, get_album_download_quota
from supysonic.album_discovery_service import AlbumDiscoveryError, AlbumDiscoveryService
from supysonic.album_discovery_settings import StoragePolicyError, load_album_discovery_runtime
from supysonic.album_discovery_storage import orders_missing_release, snapshot
from supysonic.config import DefaultConfig
from supysonic.scanner import Scanner


def candidate(album_id: str) -> AlbumDiscoveryCandidate:
    song_id = album_id + "01"
    return AlbumDiscoveryCandidate(
        CatalogAlbum(
            album_id, "Edition " + album_id, "Artist " + album_id,
            "https://music.apple.com/cn/album/edition/" + album_id,
            (CatalogTrack(song_id, "Track " + album_id, "Artist " + album_id, 1, 1, 205000),),
        ),
        song_id,
        (AlbumDiscoveryEvidence(
            str(uuid4()), "Seed", "Seed artist", "1", album_id, "Artist " + album_id,
            song_id, "Track " + album_id, True,
        ),),
    )


class FakeCatalog:
    def __init__(self, *candidates: AlbumDiscoveryCandidate) -> None:
        self.releases = {item.album.album_id: item.album for item in candidates}
        self.refreshed = []

    def get_release(self, album_id: str, *, refresh: bool = False):
        if refresh:
            self.refreshed.append(album_id)
        return self.releases.get(album_id)


class FakeOracle:
    def __init__(self) -> None:
        self.attempts = []
        self.accepted = {}
        self.external = {}
        self.timeout = set()
        self.reject = set()
        self.return_rejection = set()
        self.manifests = {}
        self.closed = []

    def inspect(self, album_id, album_url, *, task_id=None, order_id=None) -> OracleAlbumState:
        if order_id and order_id in self.accepted:
            return OracleAlbumState(
                "submitted", self.accepted[order_id], self.manifests.get(album_id, ()),
            )
        if order_id and album_id in self.return_rejection:
            return OracleAlbumState("rejected")
        if album_id in self.external:
            return OracleAlbumState("associated", self.external[album_id])
        return OracleAlbumState("absent")

    def submit(self, album_id, album_url, order_id) -> OracleAlbumState:
        self.attempts.append((album_id, album_url, order_id))
        if album_id in self.reject:
            return OracleAlbumState("rejected")
        task = self.accepted.setdefault(order_id, "oracle-" + album_id)
        if album_id in self.timeout:
            return OracleAlbumState("unknown", detail="oracle_unavailable")
        return OracleAlbumState("submitted", task)

    def close_if_unaccepted(self, album_id, album_url, order_id) -> OracleAlbumState:
        self.closed.append((album_id, album_url, order_id))
        state = self.inspect(album_id, album_url, order_id=order_id)
        return OracleAlbumState("rejected") if state.status == "absent" else state


class AlbumDiscoveryServiceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_uri = "sqlite:///" + (self.root / "service.sqlite").as_posix()
        db.init_database(self.db_uri)
        self.addCleanup(db.release_database)
        self.settings_file = self.root / "settings.json"
        self.config = DefaultConfig()
        self.config.ALBUM_DISCOVERY = {
            "library_key": "main", "target_user": "listener", "library_root": str(self.root),
            "settings_file": str(self.settings_file),
        }
        self.user = db.User.create(name="listener", password="password", salt="salt")
        self.other = db.User.create(name="another", password="password", salt="salt")
        self.now = datetime(2026, 11, 26, 13, tzinfo=timezone.utc)
        self.candidates = tuple(candidate(str(album_id)) for album_id in range(101, 106))
        self.catalog = FakeCatalog(*self.candidates)
        self.oracle = FakeOracle()
        self.service = self.make_service()
        self.write_policy(3, False)
        preferences = patch(
            "supysonic.album_discovery_service.album_discovery_candidate_allowed",
            return_value=True,
        )
        self.preferences = preferences.start()
        self.addCleanup(preferences.stop)

    def make_service(self) -> AlbumDiscoveryService:
        return AlbumDiscoveryService(
            self.config, load_album_discovery_runtime(self.config),
            catalog=self.catalog, oracle=self.oracle,
        )

    def write_policy(self, max_albums: int, auto_submit: bool, storefront: str = "cn") -> None:
        payload = {"aiDiscovery": {
            "maxAlbumsPerDay": max_albums, "autoSubmit": auto_submit, "storefront": storefront,
        }}
        self.settings_file.write_text(json.dumps(payload), encoding="utf-8")

    def preview(self):
        candidates = AlbumDiscoveryCandidates(candidates=self.candidates)
        with patch(
            "supysonic.album_discovery_service.discover_album_candidates", return_value=candidates,
        ):
            return self.service.preview(self.user, generate=True, now=self.now)

    def confirm(self, preview, album_id: str):
        return self.service.confirm(self.user, preview.preview_id, album_id, now=self.now)

    def test_preview_is_read_only_and_confirmation_checks_owner_release_and_policy(self) -> None:
        preview = self.preview()
        self.assertEqual(len(preview.assessments), 5)
        self.assertTrue(all(item.action == "new_order" for item in preview.assessments))
        self.assertEqual(preview.availability.quota.remaining, 3)
        self.assertFalse(self.oracle.attempts)
        for model in (db.AlbumDiscoveryOrder, db.AlbumDiscoverySelection, db.Playlist):
            self.assertEqual(model.select().count(), 0)
        with self.assertRaisesRegex(AlbumDiscoveryError, "account"):
            self.service.confirm(self.other, preview.preview_id, "101", now=self.now)
        with self.assertRaisesRegex(AlbumDiscoveryError, "not in"):
            self.confirm(preview, "777")
        with self.assertRaisesRegex(AlbumDiscoveryError, "new preview"):
            self.service.confirm(
                self.user, preview.preview_id, "101", now=self.now + timedelta(days=1)
            )

        self.write_policy(0, False)
        self.assertEqual(self.confirm(preview, "101").status, "limit_reached")
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 0)
        self.assertFalse(self.oracle.attempts)
        self.write_policy(3, False)
        with patch.object(self.catalog, "get_release", return_value=None):
            with self.assertRaisesRegex(AlbumDiscoveryError, "unavailable"):
                self.confirm(preview, "101")
        self.preferences.return_value = False
        with self.assertRaisesRegex(AlbumDiscoveryError, "current feedback"):
            self.confirm(preview, "101")
        self.preferences.return_value = True
        self.assertEqual(self.confirm(preview, "102").status, "submitted")
        self.assertEqual(self.confirm(preview, "102").status, "submitted")
        self.assertEqual([call[0] for call in self.oracle.attempts], ["102"])
        self.assertNotIn("?", self.oracle.attempts[0][1])
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 1)

    def storage(self, **changes):
        policy = dict(enabled=True, **changes)
        self.settings_file.write_text(json.dumps({"aiDiscovery": {
            "autoSubmit": True, "maxAlbumsPerDay": 13, "storagePolicy": policy}}))

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_storage_recovery_reuse_and_partial_budget(self, disk):
        self.storage(maxDownloadGBPerDay=0.05)
        preview = self.preview()
        disk.return_value.free = 50 * 1024**3
        self.oracle.external["105"] = "subscription-105"
        result = self.service.run_nightly(now=self.now)
        self.assertEqual(result["free_space_limit"], 4)
        self.assertEqual(result["associated"], 1)
        self.assertFalse(self.oracle.attempts)
        disk.return_value.free = 250 * 1024**3
        self.assertEqual(self.confirm(preview, "101").status, "submitted")
        result = self.make_service().run_nightly(now=self.now)
        self.assertEqual(result["daily_size_limit"], 3)
        self.assertEqual(len(self.oracle.attempts), 1)
        self.assertEqual(get_album_download_quota("main", 13, now=self.now).remaining, 12)

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_storage_blocks_oversized_album_and_library_and_unreadable_root(self, disk):
        disk.return_value.free = 250 * 1024**3
        preview = self.preview()
        self.storage(maxAlbumSizeGB=0.01)
        self.assertEqual(self.confirm(preview, "101").status, "album_size_limit")
        self.storage(maxLibrarySizeGB=0.01)
        self.assertEqual(self.confirm(preview, "101").status, "library_size_limit")
        with patch("supysonic.album_discovery_storage._directory_bytes", side_effect=OSError):
            self.assertEqual(self.confirm(preview, "101").status, "storage_unavailable")
        self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
        self.assertFalse(self.oracle.attempts)

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_pending_from_previous_day_counts_against_free_space_not_daily(self, disk):
        self.storage(maxDownloadGBPerDay=0.05)
        preview = self.preview()
        disk.return_value.free = 250 * 1024**3
        self.assertEqual(self.confirm(preview, "101").status, "submitted")
        self.now += timedelta(days=1)
        preview = self.preview()
        disk.return_value.free = int(50.05 * 1024**3)
        self.assertEqual(self.confirm(preview, "102").status, "free_space_limit")
        disk.return_value.free = 250 * 1024**3
        self.assertEqual(self.confirm(preview, "102").status, "submitted")

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_byte_budget_concurrent_manual_requests(self, disk):
        self.storage(maxDownloadGBPerDay=0.05)
        disk.return_value.free = 250 * 1024**3
        preview = self.preview()
        barrier = Barrier(2, timeout=5)

        def confirm(album):
            barrier.wait()
            return self.confirm(preview, album).status

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(confirm, ["101", "102"]), ["submitted", "daily_size_limit"])
        self.assertEqual(len(self.oracle.attempts), 1)

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_adaptive_count_and_hot_reload(self, disk):
        self.storage()
        self.preview()
        disk.return_value.free = 80 * 1024**3
        result = self.service.run_nightly(now=self.now)
        self.assertEqual((result["submitted"], result["adaptive_limit"]), (3, 2))
        self.storage(adaptiveQuota=False)
        self.assertEqual(self.service.run_nightly(now=self.now)["submitted"], 2)

    def test_nightly_and_manual_share_three_slots_across_wakeups(self) -> None:
        preview = self.preview()
        self.assertEqual(self.service.run_nightly(now=self.now), {"status": "paused"})
        self.assertEqual(self.confirm(preview, "103").status, "submitted")
        self.write_policy(3, True)
        self.oracle.external["105"] = "subscription-105"
        first = self.service.run_nightly(now=self.now)
        self.assertEqual(first["submitted"], 2)
        self.assertEqual(first["limit_reached"], 1)
        self.assertEqual(first["associated"], 1)
        self.service.run_nightly(now=self.now + timedelta(minutes=5))
        self.assertEqual(self.confirm(preview, "104").status, "limit_reached")
        self.assertEqual([call[0] for call in self.oracle.attempts], ["103", "101", "102"])
        self.assertEqual(get_album_download_quota("main", 3, now=self.now).remaining, 0)

    def test_zero_quota_reuses_later_local_and_inflight_albums(self) -> None:
        item = self.candidates[3]
        source = Path(__file__).parents[1] / "assets" / "formats" / "silence.flac"
        duration = MediaFile(str(source)).length
        expected = replace(item.album.tracks[0], duration_ms=round(duration * 1000))
        album = replace(item.album, tracks=(expected,))
        self.candidates = (*self.candidates[:3], replace(item, album=album), self.candidates[4])
        self.catalog.releases[album.album_id] = album
        path = self.root / album.artist / album.title / "01 track.flac"
        path.parent.mkdir(parents=True)
        shutil.copyfile(source, path)
        media = MediaFile(str(path))
        media.title, media.album = expected.title, album.title
        media.artist = media.albumartist = album.artist
        media.disc, media.track = 1, 1
        media.save()
        folder = db.Folder.create(name="Test library", path=str(self.root), root=True)
        artist = db.Artist.create(name=album.artist)
        local_album = db.Album.create(name=album.title, artist=artist)
        db.Track.create(
            title=expected.title, disc=1, number=1, album=local_album, artist=artist,
            root_folder=folder, folder=folder, path=str(path), duration=round(duration),
            bitrate=320, last_modification=1,
        )
        self.oracle.external["105"] = "subscription-105"
        self.preview()
        self.write_policy(0, True)
        result = self.service.run_nightly(now=self.now)
        self.assertEqual(result, {"status": "complete", "limit_reached": 3, "ready": 1, "associated": 1})
        self.assertFalse(self.oracle.attempts)
        self.assertIsNone(get_album_download_order("main", album.album_id))
        self.assertEqual(get_album_download_order("main", "105").status, "associated")
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 2)

    def test_nightly_and_manual_race_can_send_only_one_new_oracle_request(self) -> None:
        preview = self.preview()
        self.write_policy(1, True)
        start = Barrier(2, timeout=5)

        def manual():
            start.wait()
            return self.confirm(preview, "102")

        def automatic():
            start.wait()
            return self.service.run_nightly(now=self.now)

        with ThreadPoolExecutor(max_workers=2) as pool:
            manual_result = pool.submit(manual)
            automatic_result = pool.submit(automatic)
            manual_result.result()
            automatic_result.result()
        self.assertEqual(len(self.oracle.attempts), 1)
        self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 1)
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 1)

    def test_preview_cannot_reserve_for_tomorrow_if_confirmation_crosses_midnight(self) -> None:
        preview = self.preview()
        with patch(
            "supysonic.album_discovery_service._current_time",
            side_effect=(self.now, self.now + timedelta(days=1)),
        ):
            with self.assertRaisesRegex(AlbumDiscoveryError, "date changed"):
                self.service.confirm(self.user, preview.preview_id, "101")
        self.assertFalse(self.oracle.attempts)
        self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 0)

    def test_explicit_alternate_must_have_preview_evidence_and_current_cn_availability(self) -> None:
        first = self.candidates[0]
        alternate = replace(first.album.tracks[0], song_id="10102", track_number=2, title="Alternate")
        evidence = replace(first.evidence[0], song_id=alternate.song_id, song_title=alternate.title)
        offered = replace(first, album=replace(first.album, tracks=first.album.tracks + (alternate,)),
                          evidence=first.evidence + (evidence,))
        self.candidates = (offered,)
        preview = self.preview()
        self.catalog.releases[first.album.album_id] = replace(first.album, tracks=(alternate,))
        with self.assertRaisesRegex(AlbumDiscoveryError, "alternate"):
            self.service.confirm(
                self.user, preview.preview_id, first.album.album_id,
                representative_song_id="777", now=self.now,
            )
        with self.assertRaisesRegex(AlbumDiscoveryError, "unavailable"):
            self.confirm(preview, first.album.album_id)
        response = self.service.confirm(
            self.user, preview.preview_id, first.album.album_id,
            representative_song_id=alternate.song_id, now=self.now,
        )
        self.assertEqual(response.status, "submitted")
        self.assertEqual(db.AlbumDiscoverySelection.get().representative_song_id, alternate.song_id)

    def test_provider_and_budget_failures_leave_the_ordinary_daily_playlist_available(self) -> None:
        from supysonic.openai_recommendations import OpenAIRecommendationError
        from supysonic.recommend import getRecommendedPlaylistForDay, refreshDailyRecommendPlaylists

        folder = db.Folder.create(name="Test library", path=str(self.root), root=True)
        artist = db.Artist.create(name="Local artist")
        album = db.Album.create(name="Local edition", artist=artist)
        track = db.Track.create(
            disc=1, number=1, title="Local track", album=album, artist=artist,
            folder=folder, root_folder=folder, path=str(self.root / "local.flac"),
            duration=200, bitrate=320, last_modification=1,
        )
        seed = db.Track.create(
            disc=1, number=2, title="Played seed", album=album, artist=artist,
            folder=folder, root_folder=folder, path=str(self.root / "seed.flac"),
            duration=200, bitrate=320, last_modification=1,
        )
        db.User_Play_Activity.create(user=self.user, track=seed)
        self.write_policy(3, True)
        for reason in ("catalog_unavailable", "ranking_unavailable", "ranking_budget"):
            with patch(
                "supysonic.album_discovery_service.discover_album_candidates",
                return_value=AlbumDiscoveryCandidates(reason=reason),
            ):
                self.assertEqual(self.service.run_nightly(now=self.now), {"status": reason})
        self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
        day = self.now.date().isoformat()
        self.assertGreater(refreshDailyRecommendPlaylists(num_songs=1, day=day, config=self.config), 0)
        playlist = getRecommendedPlaylistForDay(self.user, day)
        self.assertEqual(playlist.get_tracks(), [track])
        next_day = (self.now + timedelta(days=1)).date().isoformat()
        with patch("supysonic.recommend.openai_daily_selection_enabled", return_value=True), patch(
            "supysonic.recommend.select_openai_daily_tracks",
            side_effect=OpenAIRecommendationError("Budget exhausted", reason="budget"),
        ):
            self.assertGreater(
                refreshDailyRecommendPlaylists(num_songs=1, day=next_day, config=self.config), 0,
            )
        self.assertEqual(getRecommendedPlaylistForDay(self.user, next_day).get_tracks(), [track])

    def test_timeout_restart_cross_midnight_and_zero_still_settle_original(self) -> None:
        preview = self.preview()
        self.oracle.timeout.add("101")
        self.assertEqual(self.confirm(preview, "101").status, "unknown")
        original = get_album_download_order("main", "101")
        self.assertEqual(original.status, "reserved")
        self.assertEqual(db.AlbumDiscoverySelection.select().count(), 1)

        db.release_database()
        db.init_database(self.db_uri)
        self.service = self.make_service()
        self.write_policy(0, True)
        next_day = self.now + timedelta(days=1)
        self.assertEqual(self.service.run_nightly(now=next_day), {"status": "no_seeds"})
        self.assertEqual(self.service.reconcile_orders()["checked"], 1)
        settled = get_album_download_order("main", "101")
        self.assertEqual((settled.id, settled.status, settled.quota_date), (
            original.id, "submitted", original.quota_date,
        ))
        self.assertEqual(settled.oracle_task_id, "oracle-101")
        self.assertEqual(get_album_download_quota("main", 0, now=next_day).submitted, 0)
        self.assertEqual(len(self.oracle.attempts), 1)

    def test_pre_upgrade_evening_preview_is_not_regenerated(self):
        self.write_policy(13, True, "tr")
        existing = AlbumDiscoveryCandidates(reason="no_selection", diagnostics={
            "listening": {"end": "2026-11-26T20:01:21+08:00"}})
        db.AlbumDiscoveryPreview.create(user=self.user, library_key="main", storefront="tr",
            day=self.now.date(), payload=json.dumps(existing.to_payload()))
        with patch("supysonic.album_discovery_service.discover_regional_candidates") as discover:
            self.assertEqual(self.service.run_nightly(now=self.now), {"status": "no_selection"})
            discover.assert_not_called()

    def test_early_manual_preview_survives_one_evening_refresh(self):
        self.write_policy(3, True, "tr")
        early = AlbumDiscoveryCandidates(reason="no_candidates")
        late = AlbumDiscoveryCandidates(reason="no_selection")
        with patch("supysonic.album_discovery_service.discover_regional_candidates",
                   side_effect=[early, late]) as discover:
            view = self.service.preview(self.user, generate=True, now=self.now - timedelta(hours=4))
            for _ in range(2):
                self.assertEqual(self.service.run_nightly(now=self.now), {"status": "no_selection"})
            self.assertEqual(discover.call_count, 2)
            row = db.AlbumDiscoveryPreview.get_by_id(view.preview_id)
            self.assertEqual(self.service._preview_candidates(row), early)

    def test_storefront_switch_keeps_independent_previews_and_orders_for_a_shared_id(self) -> None:
        cn = self.preview()
        self.assertEqual(self.confirm(cn, "101").status, "submitted")
        original = get_album_download_order("main", "101")
        item = self.candidates[0]
        for storefront in ("tr", "jp"):
            self.write_policy(3, True, storefront)
            audio = replace(item.album.tracks[0], title=f"{storefront} recording")
            album = replace(item.album, url=item.album.url.replace("/cn/", f"/{storefront}/"), tracks=(audio,))
            discovery = AlbumDiscoveryCandidates(candidates=(replace(item, album=album),))
            with patch(
                "supysonic.album_discovery_service.discover_regional_candidates", return_value=discovery,
            ) as discover, patch("supysonic.album_discovery_service.lookup_release", return_value=album) as lookup:
                with self.assertRaisesRegex(AlbumDiscoveryError, "new preview"):
                    self.confirm(cn, album.album_id)
                self.assertEqual(self.service.run_nightly(now=self.now), {"status": "complete", "submitted": 1})
                discover.assert_called_once()
                self.assertEqual(discover.call_args.args[2], storefront)
                lookup.assert_called_once_with(album.album_id, storefront)
            tracked, = self.service.tracked_releases(self.user)
            self.assertEqual(tracked.album, album)
            self.assertEqual(tracked.order.storefront, storefront)
            self.assertNotEqual(tracked.order.id, original.id)
        self.assertEqual(get_album_download_order("main", "101"), original)
        self.assertEqual(db.AlbumDiscoveryPreview.select().count(), 3)
        self.assertEqual(db.AlbumDiscoveryRelease.select().count(), 3)
        self.assertEqual(get_album_download_quota("main", 3, now=self.now).remaining, 0)

    def test_reconcile_does_not_close_a_manual_confirmation_in_progress(self) -> None:
        preview = self.preview()
        entered, resume = Event(), Event()
        original_submit = self.oracle.submit

        def submit(*args):
            entered.set()
            if not resume.wait(timeout=6):
                raise AssertionError("confirmation did not resume")
            return original_submit(*args)

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.oracle, "submit", side_effect=submit):
            confirmation = pool.submit(self.confirm, preview, "101")
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(self.service.reconcile_orders(now=self.now), {"checked": 0, "ready": 0})
                self.assertFalse(self.oracle.closed)
            finally:
                resume.set()
            self.assertEqual(confirmation.result().status, "submitted")

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_recovery_rechecks_space_without_double_charging_its_reservation(self, disk):
        self.storage(maxDownloadGBPerDay=0.05)
        disk.return_value.free = 250 * 1024**3
        preview = self.preview()
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.confirm(preview, "101")
        original = get_album_download_order("main", "101")
        disk.return_value.free = 40 * 1024**3
        self.service.reconcile_orders(now=self.now)
        self.assertFalse(self.oracle.attempts)
        self.assertEqual(get_album_download_order("main", "101"), original)
        disk.return_value.free = 250 * 1024**3
        self.service.reconcile_orders(now=self.now)
        self.assertEqual([call[-1] for call in self.oracle.attempts], [str(original.id)])

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_replay_uses_post_walk_limits_and_original_reservation(self, disk) -> None:
        disk.return_value.free = 90 * 1024**3
        self.storage()
        preview = self.preview()
        self.assertEqual(self.confirm(preview, "101").status, "submitted")
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.confirm(preview, "102")
        original = get_album_download_order("main", "102")
        for change in (
            {"minFreeSpaceGB": 100}, {"maxAlbumSizeGB": 0.01}, {"maxDownloadGBPerDay": 0.01},
            {"maxLibrarySizeGB": 0.01}, {"maxAlbumSizeGB": 0}, {"maxAlbumsPerDay": 1},
        ):
            def tighten(root: Path):
                self.assertFalse(db.db.in_transaction())
                if "maxAlbumsPerDay" in change:
                    self.write_policy(1, True)
                else:
                    self.storage(**change)
                return snapshot(root)

            self.storage()
            with self.subTest(change=change), patch(
                "supysonic.album_discovery_service.snapshot", side_effect=tighten,
            ) as walk:
                self.service.reconcile_orders(now=self.now)
                walk.assert_called_once()
                self.assertEqual(get_album_download_order("main", "102"), original)
                self.assertEqual(len(self.oracle.attempts), 1)
                self.assertFalse(self.oracle.closed)
        with self.assertRaisesRegex(StoragePolicyError, "maxAlbumSizeGB"):
            self.storage(maxAlbumSizeGB=0)
            self.confirm(preview, "103")
        self.assertIsNone(get_album_download_order("main", "103"))
        self.storage()
        self.service.reconcile_orders(now=self.now)
        self.service.reconcile_orders(now=self.now)
        self.assertEqual([x[-1] for x in self.oracle.attempts[1:]], [str(original.id)])

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_replay_crossing_shanghai_midnight_fences_old_reservation(self, disk) -> None:
        disk.return_value.free = 250 * 1024**3
        self.storage()
        before = self.now.replace(hour=15, minute=59, second=59)
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                self.confirm(self.preview(), "101")
        original = get_album_download_order("main", "101")
        clock = before.astimezone(timezone(timedelta(hours=8)))

        def cross_midnight(root: Path):
            nonlocal clock
            clock += timedelta(seconds=2)
            return snapshot(root)

        with patch("supysonic.album_discovery_service._current_time", side_effect=lambda _: clock), patch(
            "supysonic.album_discovery_service.snapshot", side_effect=cross_midnight,
        ):
            self.service.reconcile_orders()
        self.assertFalse(self.oracle.attempts)
        self.assertEqual([x[-1] for x in self.oracle.closed], [str(original.id)])

    @patch("supysonic.album_discovery_storage.shutil.disk_usage")
    def test_deferred_reservations_rotate_and_share_only_the_walk(self, disk) -> None:
        self.write_policy(64, True)
        self.candidates = tuple(candidate(str(i)) for i in range(101, 133))
        self.catalog.releases.update({item.album.album_id: item.album for item in self.candidates})
        preview = self.preview()
        first = self.confirm(preview, "101")
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            for i in range(102, 133):
                with self.assertRaises(RuntimeError):
                    self.confirm(preview, str(i))
        self.settings_file.write_text(json.dumps({"aiDiscovery": {
            "autoSubmit": True, "maxAlbumsPerDay": 64, "storagePolicy": {"enabled": True},
        }}))
        disk.return_value.free = 30 * 1024**3
        with patch("supysonic.album_discovery_service.snapshot", wraps=snapshot) as walk, patch.object(
            self.oracle, "inspect", wraps=self.oracle.inspect,
        ) as inspect:
            for _ in range(2):
                self.service.reconcile_orders(now=self.now)
            self.assertEqual(walk.call_count, 2)
            calls = [call.kwargs["order_id"] for call in inspect.call_args_list]
            self.assertIn(str(first.order_id), calls)
            self.assertEqual(len(set(calls)), 32)
            self.assertEqual(disk.call_count, len(calls) - calls.count(str(first.order_id)))
        self.assertEqual(len(self.oracle.attempts), 1)
        self.assertFalse(db.AlbumDiscoveryRelease.select().where(
            db.AlbumDiscoveryRelease.checked_at.is_null(),
        ).exists())
        self.assertEqual(get_album_download_quota("main", 64, now=self.now).reserved, 31)

    def test_pause_fences_an_interrupted_unaccepted_order(self) -> None:
        preview = self.preview()
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.confirm(preview, "101")
        order = get_album_download_order("main", "101")
        self.write_policy(0, True)
        self.service.reconcile_orders(now=self.now)
        self.assertEqual(self.oracle.closed[-1][-1], str(order.id))
        self.assertIsNone(get_album_download_order("main", "101"))
        self.assertEqual(get_album_download_quota("main", 1, now=self.now).remaining, 1)
        self.assertFalse(self.oracle.attempts)

    def test_reconciliation_preserves_inactive_storefront_orders_and_releases(self) -> None:
        preview = self.preview()
        self.assertEqual(self.confirm(preview, "101").status, "submitted")
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.confirm(preview, "102")
        orders = list(db.AlbumDiscoveryOrder.select().order_by(db.AlbumDiscoveryOrder.id).dicts())
        releases = list(db.AlbumDiscoveryRelease.select().order_by(db.AlbumDiscoveryRelease.id).dicts())

        self.write_policy(3, True, "tr")
        with patch.object(self.oracle, "inspect", wraps=self.oracle.inspect) as inspect:
            self.assertEqual(self.service.reconcile_orders(now=self.now), {"checked": 0, "ready": 0})
            inspect.assert_not_called()
        self.assertFalse(self.oracle.closed)
        self.assertEqual([call[0] for call in self.oracle.attempts], ["101"])
        self.assertEqual(list(db.AlbumDiscoveryOrder.select().order_by(db.AlbumDiscoveryOrder.id).dicts()), orders)
        self.assertEqual(list(db.AlbumDiscoveryRelease.select().order_by(db.AlbumDiscoveryRelease.id).dicts()), releases)
        self.assertEqual(get_album_download_quota("main", 3, now=self.now).remaining, 1)

    def test_reconciliation_stops_if_storefront_changes_during_inspection(self) -> None:
        preview = self.preview()
        with patch.object(self.oracle, "submit", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.confirm(preview, "101")
        order = get_album_download_order("main", "101")

        def switch_storefront(*args, **kwargs):
            self.write_policy(3, True, "tr")
            return OracleAlbumState("absent")

        with patch.object(self.oracle, "inspect", side_effect=switch_storefront) as inspect:
            self.assertEqual(self.service.reconcile_orders(now=self.now), {"checked": 0, "ready": 0})
            inspect.assert_called_once()
        self.assertEqual(get_album_download_order("main", "101"), order)
        self.assertFalse(self.oracle.closed)
        self.assertFalse(self.oracle.attempts)

    def test_receipt_and_late_index_make_an_existing_order_ready_while_paused(self) -> None:
        source = Path(__file__).parents[1] / "assets" / "formats" / "silence.flac"
        initial = self.candidates[0]
        duration = MediaFile(str(source)).length
        expected = replace(initial.album.tracks[0], duration_ms=round(duration * 1000))
        album = replace(initial.album, tracks=(expected,))
        self.candidates = (replace(initial, album=album),)
        self.catalog.releases[album.album_id] = album
        preview = self.preview()
        self.assertEqual(self.confirm(preview, album.album_id).status, "submitted")
        self.write_policy(0, True)

        path = self.root / album.artist / album.title / ("1-01 " + expected.title + ".flac")
        path.parent.mkdir(parents=True)
        shutil.copyfile(source, path)
        media = MediaFile(str(path))
        media.title, media.album = expected.title, album.title
        media.artist = media.albumartist = album.artist
        media.disc, media.track = 1, 1
        media.save()
        receipt = DeliveryFile(
            path.relative_to(self.root).as_posix(),
            path.stat().st_size,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        batch = DeliveryManifest("delivery-101", album.url, "cleaned", (receipt,), "a" * 64)
        self.oracle.manifests[album.album_id] = (batch,)
        self.assertEqual(self.service.reconcile_orders(), {"checked": 1, "ready": 0})
        tracked = self.service.tracked_releases(self.user)[0]
        self.assertEqual(tracked.reconciliation.missing[0].reason, "waiting_for_index")

        folder = db.Folder.create(name="Test library", path=str(self.root), root=True)
        artist = db.Artist.create(name=album.artist)
        local_album = db.Album.create(name=album.title, artist=artist)
        local_track = db.Track.create(
            disc=1, number=1, title=expected.title, album=local_album, artist=artist,
            folder=folder, root_folder=folder, path=str(path), duration=round(duration),
            bitrate=320, last_modification=1,
        )
        self.oracle.manifests.clear()
        result = self.service.reconcile_orders()
        tracked = self.service.tracked_releases(self.user)[0]
        self.assertEqual(result, {"checked": 1, "ready": 1}, tracked.reconciliation.missing)
        self.assertEqual(db.AlbumDiscoverySelection.get().representative_track_id, local_track.id)
        self.assertEqual(self.service.tracked_releases(self.user)[0].status, "ready")
        self.assertEqual(len(self.oracle.attempts), 1)

    @patch("supysonic.album_discovery_credits.normalize_ready_artists")
    def test_scanned_guest_reconciles_existing_order_from_saved_receipt(self, normalize) -> None:
        source = Path(__file__).parents[1] / "assets" / "formats" / "silence.flac"
        initial = self.candidates[0]
        song = replace(initial.album.tracks[0], artist="Lead, Second, Third & Guest",
                       duration_ms=round(MediaFile(str(source)).length * 1000))
        album = replace(initial.album, artist="Lead, Second & Third", tracks=(song,),
                        url=initial.album.url.replace("/cn/", "/tr/"))
        discovery = AlbumDiscoveryCandidates(candidates=(replace(initial, album=album),))
        self.write_policy(3, True, "tr")
        with patch("supysonic.album_discovery_service.discover_regional_candidates",
                   return_value=discovery), patch(
            "supysonic.album_discovery_service.lookup_release", return_value=album,
        ):
            self.assertEqual(self.service.run_nightly(now=self.now), {"status": "complete", "submitted": 1})
        original = get_album_download_order("main", album.album_id, storefront="tr")
        release = db.AlbumDiscoveryRelease.get()
        selection = db.AlbumDiscoverySelection.get()
        path = self.root / album.artist / album.title / "01.flac"
        path.parent.mkdir(parents=True)
        shutil.copyfile(source, path)
        media = MediaFile(str(path))
        media.title, media.album = song.title, album.title
        media.artist, media.albumartist = song.artist, album.artist
        media.track = media.disc = 1
        media.save()
        path.with_name("album.nfo").write_text(
            "<album><albumartist>Lead, Second, Third</albumartist>"
            "<artist>Lead, Second, Third, Guest</artist>"
            f"<track><cdnum>1</cdnum><position>1</position><title>{song.title}</title>"
            "<artist>Lead,Second,Third,Guest</artist></track></album>", encoding="utf-8",
        )
        db.Folder.create(name="library", root=True, path=str(self.root))
        Scanner().scan_file(str(path))
        indexed = db.Track.get(db.Track.path == str(path))
        self.assertEqual(indexed.album.artist.name, "Lead")

        def links():
            return (set(db.AlbumArtist.select().tuples()), set(db.TrackArtist.select().tuples()))

        before = links()
        self.assertEqual([len(group) for group in before], [4, 4])
        # Persist the old conflict as it stood after the remote delivery was archived.
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        release.reconciliation = json.dumps({
            "ready": False, "local_album_id": None, "representative_track_id": None,
            "tracks": [{
                "song_id": song.song_id, "disc_number": 1, "track_number": 1,
                "status": "missing", "reason": "index_conflict", "batch_id": "archived",
                "sha256": digest, "size": path.stat().st_size,
                "path": path.relative_to(self.root).as_posix(),
            }],
        })
        release.save(only=[db.AlbumDiscoveryRelease.reconciliation])
        self.write_policy(0, False, "cn")
        self.assertEqual(self.service.reconcile_orders(), {"checked": 0, "ready": 0})
        self.write_policy(0, False, "tr")
        self.assertEqual(self.service.reconcile_orders(), {"checked": 1, "ready": 1})
        self.assertEqual(self.service.reconcile_orders(), {"checked": 0, "ready": 0})
        self.assertEqual(get_album_download_order("main", album.album_id, storefront="tr"), original)
        self.assertEqual(len(self.oracle.attempts), 1)
        self.assertEqual(self.oracle.closed, [])
        self.assertEqual(links(), before)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        normalize.assert_called_once_with(self.config, [release.id])
        result = self.service.tracked_releases(self.user)[0].reconciliation
        self.assertEqual(result.verified[0].batch_id, "archived")
        self.assertEqual(result.representative_track_id, str(indexed.id))
        day = db.AlbumDiscoveryRelease.get_by_id(release.id).ready_at.date() + timedelta(days=1)
        choices = get_ready_discovery_selections(self.user, day, storefront="tr", library_key="main")
        self.assertEqual([row.id for row in choices], [selection.id])
        daily = select_daily_discovery(self.user, choices, [indexed], 1, set())
        self.assertEqual([row.representative_track_id for row in daily.selections], [indexed.id])

    def test_existing_remote_and_explicit_rejection_never_charge_a_new_slot(self) -> None:
        self.oracle.external["101"] = "subscription-101"
        preview = self.preview()
        self.write_policy(0, False)
        self.assertEqual(self.confirm(preview, "101").status, "associated")
        order = get_album_download_order("main", "101")
        self.assertEqual((order.status, order.oracle_task_id), ("associated", "subscription-101"))
        self.assertFalse(self.oracle.attempts)

        self.oracle.reject.add("102")
        self.write_policy(1, True)
        self.assertEqual(self.confirm(preview, "102").status, "rejected")
        self.assertIsNone(get_album_download_order("main", "102"))
        self.assertEqual(get_album_download_quota("main", 1, now=self.now).remaining, 1)
        self.assertEqual(self.confirm(preview, "103").status, "submitted")

    def test_previous_quota_schema_upgrades_with_order_intact(self) -> None:
        preview = self.preview()
        self.confirm(preview, "101")
        original = get_album_download_order("main", "101")
        db.db.drop_tables([
            db.AlbumDiscoveryPlacement, db.AlbumDiscoverySelection,
            db.AlbumDiscoveryPreview, db.AlbumDiscoveryRelease,
        ])
        db.Meta.update(value="20261126").where(db.Meta.key == "schema_version").execute()
        db.release_database()
        db.init_database(self.db_uri)
        self.assertEqual(db.Meta["schema_version"].value, db.SCHEMA_VERSION)
        self.assertEqual(get_album_download_order("main", "101"), original)
        self.assertTrue(db.AlbumDiscoveryPlacement.table_exists())
        self.assertEqual([row.id for row in orders_missing_release("main")], [original.id])
        self.assertEqual(self.confirm(self.preview(), "101").status, "missing_release")
        self.assertFalse(db.AlbumDiscoveryRelease.select().exists())
        self.service.restore_order_release(self.user, original.id)
        self.assertFalse(orders_missing_release("main"))
        self.assertEqual(get_album_download_order("main", "101"), original)
        self.assertEqual(len(self.oracle.attempts), 1)
        self.assertFalse(db.AlbumDiscoverySelection.select().exists())

    def test_legacy_order_repairs_only_verified_release_and_preserves_identity(self) -> None:
        for status, album_id in (("associated", "101"), ("reserved", "102"), ("submitted", "103")):
            row = db.AlbumDiscoveryOrder.create(
                library_key="main", storefront="cn", album_id=album_id, quota_date=self.now.date(),
                status=status, oracle_task_id=None if status == "reserved" else "original-task",
            )
            with self.subTest(status=status):
                original = get_album_download_order("main", album_id)
                self.write_policy(3, True, "tr")
                with self.assertRaises(AlbumDiscoveryError):
                    self.service.restore_order_release(self.user, row.id)
                self.write_policy(3, True)
                with self.assertRaises(AlbumDiscoveryError):
                    self.service.restore_order_release(self.other, row.id)
                with patch.object(self.oracle, "inspect", return_value=OracleAlbumState("unknown")):
                    with self.assertRaises(AlbumDiscoveryError):
                        self.service.restore_order_release(self.user, row.id)
                if status != "reserved":
                    with patch.object(self.oracle, "inspect", return_value=OracleAlbumState(status, "other")):
                        with self.assertRaises(AlbumDiscoveryError):
                            self.service.restore_order_release(self.user, row.id)
                self.assertEqual([item.id for item in orders_missing_release("main")], [row.id])
                if status == "associated":
                    self.oracle.external[album_id] = row.oracle_task_id
                elif status == "submitted":
                    self.oracle.accepted[str(row.id)] = row.oracle_task_id
                self.service.restore_order_release(self.user, row.id)
                self.assertFalse(orders_missing_release("main"))
                self.assertEqual(get_album_download_order("main", album_id), original)
                with self.assertRaises(AlbumDiscoveryError):
                    self.service.restore_order_release(self.user, row.id)
        self.assertFalse(self.oracle.closed)
        self.assertFalse(self.oracle.attempts)
        self.service.reconcile_orders(now=self.now)
        self.assertEqual([x[0] for x in self.oracle.closed], ["102"])
        self.assertFalse(self.oracle.attempts)
        self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 2)
