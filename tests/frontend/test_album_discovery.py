import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from flask import current_app

from supysonic import db
from supysonic.album_discovery_candidates import AlbumDiscoveryCandidates
from supysonic.album_discovery_service import AlbumDiscoveryService
from supysonic.album_discovery_settings import load_album_discovery_runtime
from tests.base.test_album_discovery_service import FakeCatalog, FakeOracle, candidate

from .frontendtestbase import FrontendTestBase


class AlbumDiscoveryFrontendTestCase(FrontendTestBase):
    def setUp(self) -> None:
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.item = candidate("101")
        self.oracle = FakeOracle()
        with self.app_context():
            config = current_app.config
            config["ALBUM_DISCOVERY"] = {
                "target_user": "alice", "library_root": str(Path(directory.name)),
            }
            self.service = AlbumDiscoveryService(
                config, load_album_discovery_runtime(config),
                catalog=FakeCatalog(self.item), oracle=self.oracle,
            )

    def test_authenticated_preview_and_single_album_confirmation(self) -> None:
        self.item = replace(self.item, evidence=(
            replace(self.item.evidence[0], relation="collaborator", source_song_id="1590847147",
                    source_song_title="I Need A Girl"),
            replace(self.item.evidence[0], relation="style", style="K-Pop",
                    supporting_seed_artist="Second artist", supporting_seed_title="Second seed",
                    style_source_url="https://music.apple.com/cn/curator/1019399551"),
        ))
        url = "/recommendations/discovery"
        self.assertEqual(self.client.get(url).status_code, 302)
        self._login("alice", "Alic3")
        with patch("supysonic.frontend.album_discovery.AlbumDiscoveryService.from_config",
                   return_value=self.service), patch(
                       "supysonic.album_discovery_service.discover_album_candidates",
                       return_value=AlbumDiscoveryCandidates(candidates=(self.item,)),
                   ) as discover, patch(
                       "supysonic.album_discovery_service.album_discovery_candidate_allowed",
                       return_value=True,
                   ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            discover.assert_not_called()
            self.assertEqual(self.client.post(url).status_code, 403)
            with self.client.session_transaction() as session:
                token = session["album_discovery_csrf"]
            response = self.client.post(url, data={"csrf": token})
            self.assertEqual(response.status_code, 200)
            self.assertIn("Edition 101", response.data)
            self.assertIn("Track 101", response.data)
            self.assertIn("合作艺人 Artist 101", response.data)
            self.assertIn("Second artist《Second seed》同属K-Pop", response.data)
            self.assertIn('href="https://music.apple.com/cn/song/1590847147"', response.data)
            self.assertIn("等待收件", response.data)
            self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
            self.assertEqual(db.Playlist.select().count(), 0)

            preview = db.AlbumDiscoveryPreview.get()
            confirm = f"{url}/{preview.id}/confirm"
            self.assertEqual(self.client.post(confirm, data={"album_id": "101"}).status_code, 403)
            multi = {"csrf": token, "album_id": ["101", "102"]}
            self.assertEqual(self.client.post(confirm, data=multi).status_code, 400)
            self.assertEqual(
                self.client.post(confirm, data={"csrf": token, "album_id": "102"}).status_code, 303,
            )
            self.assertFalse(self.oracle.attempts)
            result = self.client.post(confirm, data={"csrf": token, "album_id": "101"})
            self.assertEqual(result.status_code, 303)
            self.assertEqual(len(self.oracle.attempts), 1)
            self.assertIn("已确认的专辑", self.client.get(url).data)

            self._logout()
            self._login("bob", "B0b")
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.post(confirm, data={"csrf": token, "album_id": "101"}).status_code, 404)

    def test_turkish_preview_is_manual_and_rejects_old_confirmations(self) -> None:
        from supysonic.album_discovery_settings import load_album_discovery_settings
        from supysonic.daemon.server import Daemon
        from supysonic.regional_discovery import run_requested_preview

        url = "/recommendations/discovery"
        self._login("alice", "Alic3")
        with self.app_context():
            config = current_app.config
            path = Path(config["ALBUM_DISCOVERY"]["library_root"]) / "settings.json"
            path.write_text('{"aiDiscovery":{"storefront":"tr","autoSubmit":true,"maxAlbumsPerDay":13}}')
            config["ALBUM_DISCOVERY"]["settings_file"] = str(path)
            settings = load_album_discovery_settings(config)
            self.assertFalse(settings.auto_submit)
            self.assertEqual(settings.max_albums_per_day, 0)

        ready = {"status": "ready", "as_of": "2026-12-11T15:00:00+08:00", "albums": [
            {"album": "A test album", "artist": "A", "title": "B", "reason": "listening",
             "track_count": 5, "evidence": ["A", "C"]},
        ]}
        with patch.object(AlbumDiscoveryService, "from_config", side_effect=AssertionError), patch(
                "supysonic.regional_discovery.generate_preview", return_value=ready) as generate:
            page = self.client.get(url)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            self.assertIn("土耳其区专辑预演", page.data)
            self.assertEqual(self.client.post(url).status_code, 403)
            with self.client.session_transaction() as session:
                token = session["album_discovery_csrf"]
            old = url + "/00000000-0000-0000-0000-000000000001/confirm"
            self.assertEqual(self.client.post(old, data={"csrf": token, "album_id": "101"}).status_code, 409)
            self.assertIn("已排队", self.client.post(url, data={"csrf": token}).data)
            self.client.post(url, data={"csrf": token})
            generate.assert_not_called()
            with self.app_context():
                daemon = Daemon(config)
                self.assertEqual(daemon._Daemon__run_bilibili_discovery()["status"], "paused")
                self.assertEqual(daemon._Daemon__reconcile_album_discovery()["status"], "paused")
                self.assertEqual(daemon._Daemon__run_album_discovery()["status"], "ready")
                self.assertEqual(run_requested_preview(config)["status"], "paused")
            generate.assert_called_once()
            self.assertIn("A test album", self.client.get(url).data)
            self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
            self.assertEqual(db.AlbumDiscoveryPreview.select().count(), 0)
            self._logout()
            self._login("bob", "B0b")
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_preview_shows_candidates_when_model_abstains(self) -> None:
        url = "/recommendations/discovery"
        self._login("alice", "Alic3")
        discovery = AlbumDiscoveryCandidates(reason="no_selection", diagnostics={
            "proposals": [{"artist": "太阳", "album_title": "Solar", "song_title": "I Need A Girl"}],
            "ranking_count": 0,
        })
        with patch("supysonic.frontend.album_discovery.AlbumDiscoveryService.from_config",
                   return_value=self.service), patch(
                       "supysonic.album_discovery_service.discover_album_candidates",
                       return_value=discovery,
                   ):
            self.client.get(url)
            with self.client.session_transaction() as session:
                token = session["album_discovery_csrf"]
            self.client.post(url, data={"csrf": token})
            page = self.client.get(url)
            self.assertIn("模型选中 0 首", page.data)
            self.assertIn("《I Need A Girl》 · 专辑《Solar》", page.data)
            self.assertFalse(self.oracle.attempts)
