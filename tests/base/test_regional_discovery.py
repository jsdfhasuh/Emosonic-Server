"""Regional discovery and queue tests with synthetic catalog and SQLite data."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from time import time
from types import SimpleNamespace
from unittest.mock import patch

from supysonic import db, regional_discovery as discovery
from supysonic.album_discovery_candidates import AlbumDiscoveryCandidates
from supysonic.album_discovery_catalog import CatalogAlbum, CatalogError, CatalogTrack
from supysonic.album_discovery_quota import SHANGHAI
from supysonic.album_discovery_settings import AlbumDiscoverySettingsError
from supysonic.bilibili_discovery.history import HistoryError
from supysonic.regional_listening import _prior_releases
from supysonic.regional_preview import build_pool
from tests.base.test_regional_preview import seed, song


class RegionalDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.current = datetime(2026, 12, 11, 20, tzinfo=SHANGHAI)
        self.user = SimpleNamespace(name="listener", id="user-id")
        self.seed = {**seed(1), "track_id": "local-id", "album": "Local", "play_dates": ("2026-12-11",)}
        self.listens = {"seeds": [self.seed], "library": [], "hidden_songs": [], "stats": {"plays": 6}}
        self.bili = {"songs": [{"title": "Song 2", "artist": "Guest",
                               "source_url": "https://www.bilibili.com/video/BVabcdefghij/"}],
                     "artists": [], "stats": {"events": 1}}
        self.catalog = {"tr": [song(1), song(2, "Guest")], "stats": {}}
        self.releases = {
            str(1000 + i): CatalogAlbum(
                str(1000 + i), f"Album {i}", "Artist", f"https://music.apple.com/tr/album/{1000 + i}",
                (CatalogTrack(str(i), f"Verified Song {i}", "Artist", 1, 3, 180000),),
            ) for i in (1, 2)
        }
        for name, value in (
            ("collect_listening", self.listens), ("collect_bilibili", self.bili),
            ("collect_catalog", self.catalog), ("lookup_releases", self.releases),
            ("request_recommendation_json", {"ranking": [2, 1]}),
        ):
            patcher = patch.object(discovery, name, return_value=value)
            self.addCleanup(patcher.stop)
            setattr(self, name, patcher.start())

    def test_interest_roundtrip_and_model_privacy(self):
        self.seed.update(interest_day="2026-12-11", interest=51, returns_today=2, plays_today=3,
                         artist_tracks_today=9, starred_today=True)
        result = discovery.discover_regional_candidates({}, self.user, "tr", now=self.current)
        saved = AlbumDiscoveryCandidates.from_payload(result.to_payload())
        self.assertEqual(saved.candidates[0].evidence[0].listening["returns_today"], 2)
        prompt = self.request_recommendation_json.call_args.args[1][1]["content"]
        self.assertNotIn("local-id", prompt)
        self.assertNotIn("2026-12-11", prompt)
        self.assertEqual(json.loads(prompt)["seeds"][0]["artist_tracks_today"], 9)

    def test_source_mix_and_shortage(self):
        from collections import Counter
        rows = []
        for reason, source in [("style", {}), ("bilibili_song", {}), ("listening", {}),
                               ("listening", {"days7": 2}), ("listening", {"interest_day": "today", "interest": 40})]:
            for i in range(8):
                rows.append(dict(reason=reason, sources=[source], artist=str(i), index=len(rows)))
        mixed = discovery._mix(rows)
        self.assertCountEqual([row["index"] for row in mixed], range(40))
        self.assertEqual(Counter(map(discovery._bucket, mixed[:13])),
                         dict(today=5, last7Days=3, longTerm=2, bilibili=2, exploration=1))
        self.assertEqual(len(discovery._mix(rows[:15])[:13]), 13)

        allocation = discovery.AlbumAllocation(2, 1, 1, 1, 0)
        custom = discovery._mix(rows, allocation)
        self.assertEqual(Counter(map(discovery._bucket, custom[:20])),
                         dict(today=8, last7Days=4, longTerm=4, bilibili=4))
        self.assertNotIn("exploration", map(discovery._bucket, custom))

    def test_disabled_listening_cannot_backfill(self):
        only_bili = discovery.AlbumAllocation(0, 0, 0, 1, 0)
        weak = dict(reason="listening", sources=[dict(days7=1, plays_today=1)], artist="One")
        self.assertEqual(discovery._mix([weak], only_bili), [])
        self.assertEqual(discovery._mix([weak]), [weak])

    def test_weights_reload_between_generations(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            config = {"ALBUM_DISCOVERY": {"settings_file": str(path)}}
            for today in (50, 60):
                path.write_text(json.dumps({"aiDiscovery": {"storefront": "tr",
                    "interestWeights": {"today": today}, "behaviorWeights": {"revisit": 22},
                    "albumAllocation": {"bilibili": 30}}}))
                result = discovery.discover_regional_candidates(config, self.user, "tr", now=self.current)
                self.assertEqual(result.candidates[0].evidence[0].relation, "bilibili")
                settings = self.collect_listening.call_args.kwargs["settings"]
                self.assertEqual(settings.interest_weights.today, today)
                prompt = json.loads(self.request_recommendation_json.call_args.args[1][1]["content"])
                self.assertEqual(prompt["interestWeights"]["today"], today)
                self.assertEqual(prompt["behaviorWeights"]["revisit"], 22)
                self.assertEqual(prompt["albumAllocation"]["bilibili"], 30)

    def test_ranking_order_and_verified_bilibili_and_listening_provenance(self):
        result = discovery.discover_regional_candidates({}, self.user, "tr", now=self.current)
        self.assertEqual(result.seeds[0].track_id, "local-id")
        self.assertEqual([row.representative_song_id for row in result.candidates], ["1", "2"])
        listening, bilibili = [row.evidence[0] for row in result.candidates]
        self.assertEqual((listening.relation, listening.seed_track_id), ("listening", "local-id"))
        self.assertEqual((bilibili.relation, bilibili.seed_track_id, bilibili.seed_title), ("bilibili", "", ""))
        self.assertEqual(bilibili.source_song_title, "Song 2")
        self.assertEqual(bilibili.source_url, self.bili["songs"][0]["source_url"])
        self.assertEqual(bilibili.song_title, "Verified Song 2")
        self.assertEqual(AlbumDiscoveryCandidates.from_payload(result.to_payload()), result)

    def test_history_failure_preserves_listening_and_lookup_failure_is_unavailable(self):
        self.collect_bilibili.side_effect = HistoryError("history unavailable")
        self.request_recommendation_json.return_value = {"ranking": [1]}
        result = discovery.discover_regional_candidates({}, self.user, "tr", now=self.current)
        self.assertEqual([item.representative_song_id for item in result.candidates], ["1"])
        self.assertTrue(result.diagnostics["bilibili"]["unavailable"])
        self.lookup_releases.side_effect = CatalogError("lookup unavailable")
        result = discovery.discover_regional_candidates({}, self.user, "tr", now=self.current)
        self.assertEqual(result.reason, "catalog_unavailable")
        self.assertEqual(result.candidates, ())

    def test_catalog_search_failure_does_not_rank_or_persist_an_empty_preview(self):
        self.collect_catalog.return_value = {"tr": [], "stats": {"tr_errors": 1}}
        result = discovery.discover_regional_candidates({}, self.user, "tr", now=self.current)
        self.assertEqual(result.reason, "catalog_unavailable")
        self.request_recommendation_json.assert_not_called()


class RegionalQueueAndDedupTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        db.init_database("sqlite:///" + (root / "regional.sqlite").as_posix())
        self.addCleanup(db.release_database)
        self.user = db.User.create(name="listener", password="password", salt="salt")
        settings_file = root / "settings.json"
        settings_file.write_text('{"aiDiscovery":{"storefront":"tr"}}', encoding="utf-8")
        self.config = {"ALBUM_DISCOVERY": {
            "target_user": self.user.name, "library_root": str(root), "settings_file": str(settings_file),
        }}
        self.current = datetime(2026, 12, 11, 20, tzinfo=SHANGHAI)
        clock = patch.object(discovery, "datetime")
        self.addCleanup(clock.stop)
        clock.start().now.return_value = self.current

    def request_preview(self) -> dict:
        return discovery.preview_status(self.config, self.user, request_preview=True, storefront="tr")

    def status(self) -> dict:
        return discovery.preview_status(self.config, self.user, storefront="tr")

    def test_manual_queue_scopes_status_and_uses_service_without_cn_catalog(self):
        self.assertEqual(self.request_preview(), {"status": "pending"})
        for storefront, current in (("jp", self.current), ("tr", self.current + timedelta(days=1))):
            key = discovery._cache_key(self.config, storefront, current)
            self.assertIsNone(discovery.get_cached_recommendation_agent_payload(self.user, key))
        with patch("supysonic.album_discovery_service.AlbumDiscoveryService.from_config") as service:
            load = service.return_value._load_preview
            load.return_value = (object(), AlbumDiscoveryCandidates())
            ready = {"status": "ready", "albums": 0}
            self.assertEqual(discovery.run_requested_preview(self.config), ready)
            service.assert_called_once_with(self.config, with_catalog=False)
            load.assert_called_once_with(self.user, self.current, generate=True, storefront="tr")
            self.assertEqual(self.status(), ready)

    def test_invalid_settings_and_transient_catalog_failure_clear_running(self):
        with patch("supysonic.album_discovery_service.AlbumDiscoveryService.from_config") as service:
            load = service.return_value._load_preview
            for exc in (AlbumDiscoverySettingsError("invalid settings"), CatalogError("catalog unavailable")):
                with self.subTest(error=type(exc).__name__):
                    self.assertEqual(self.request_preview(), {"status": "pending"})
                    load.side_effect = exc
                    with self.assertLogs(discovery.logger, "WARNING"):
                        self.assertEqual(discovery.run_requested_preview(self.config), {"status": "unavailable"})
                    self.assertEqual(self.status(), {"status": "unavailable"})

    def test_running_queue_recovered_after_worker_lease_expires(self):
        self.request_preview()
        key = discovery._cache_key(self.config, "tr", self.current)
        lease_key = f"regional-preview-queue/{self.user.id}/{key}"
        discovery._save(self.user, key, {"status": "running"})
        with (
            discovery.recommendation_lease(lease_key, ttl_seconds=discovery._QUEUE_LEASE_SECONDS) as acquired,
            patch("supysonic.album_discovery_service.AlbumDiscoveryService.from_config") as service,
        ):
            self.assertTrue(acquired)
            self.assertEqual(discovery.run_requested_preview(self.config), {"status": "busy"})
            self.assertEqual(self.status(), {"status": "running"})
            service.assert_not_called()
            service.return_value._load_preview.return_value = (object(), AlbumDiscoveryCandidates())
            after_expiry = time() + discovery._QUEUE_LEASE_SECONDS + 1
            with patch("supysonic.openai_recommendations.time.time", return_value=after_expiry):
                self.assertEqual(discovery.run_requested_preview(self.config), {"status": "ready", "albums": 0})
        self.assertEqual(self.status(), {"status": "ready", "albums": 0})

    def test_dedup_uses_only_live_orders_and_ready_releases_for_storefront_and_library(self):
        old = self.current - timedelta(days=1)
        for i, status, storefront, library in (
            (1, "reserved", "tr", "main"), (2, "submitted", "tr", "main"),
            (3, "associated", "tr", "main"), (4, "submitted", "cn", "main"),
            (5, "reserved", "tr", "elsewhere"),
        ):
            db.AlbumDiscoveryOrder.create(
                library_key=library, storefront=storefront, album_id=str(1000 + i),
                quota_date=old.date(), status=status,
            )
        for i, storefront, library, ready_at in (
            (6, "tr", "main", old.replace(tzinfo=None)), (7, "tr", "main", None),
            (8, "jp", "main", old.replace(tzinfo=None)), (9, "tr", "elsewhere", old.replace(tzinfo=None)),
        ):
            db.AlbumDiscoveryRelease.create(
                library_key=library, storefront=storefront, album_id=str(1000 + i),
                album_url=f"https://music.apple.com/{storefront}/album/{1000 + i}", title=f"Album {i}",
                artist="Artist 1", expected_tracks="[]", ready_at=ready_at,
            )
        db.AlbumDiscoveryPreview.create(
            user=self.user, library_key="main", storefront="tr", day=old.date(),
            payload=json.dumps({"candidates": [{"album": {
                "album_id": "1010", "url": "https://music.apple.com/tr/album/1010",
                "title": "Album 10", "artist": "Artist 1",
            }}]}), created_at=old.astimezone().replace(tzinfo=None),
        )
        historical = _prior_releases("main", "tr")
        self.assertEqual({row["album_id"] for row in historical}, {"1001", "1002", "1003", "1006"})
        pool, _ = build_pool(
            {"seeds": [seed(1)], "library": [], "hidden_songs": [], "historical": historical},
            {"songs": [], "artists": []}, {"tr": [song(i) for i in range(1, 11)]}, storefront="tr",
        )
        self.assertEqual({row["track_id"] for row in pool}, {"4", "5", "7", "8", "9", "10"})
