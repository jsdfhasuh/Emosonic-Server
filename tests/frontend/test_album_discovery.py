import json
import tempfile
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Dict, Tuple
from unittest.mock import patch

from flask import current_app
from lxml import html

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

    def _restore_form(self) -> Tuple[str, Dict[str, str]]:
        row = db.AlbumDiscoveryOrder.create(
            library_key="main", storefront="cn", album_id="101", quota_date=date(2026, 11, 26),
            status="submitted", oracle_task_id="old-task",
        )
        self.oracle.accepted[str(row.id)] = row.oracle_task_id
        url = "/recommendations/discovery"
        action = f"{url}/orders/{row.id}/restore"
        self._login("alice", "Alic3")
        with patch.object(AlbumDiscoveryService, "from_config", return_value=self.service):
            page = self.client.get(url)
        self.assertIn("old-task", page.data)
        form, = html.fromstring(page.data).xpath("//form[@action=$url]", url=action)
        self.assertEqual(form.method, "POST")
        return action, dict(form.form_values())

    def test_missing_release_can_only_be_verified_by_its_configured_account(self) -> None:
        action, fields = self._restore_form()
        original = db.AlbumDiscoveryOrder.select().dicts().get()
        with patch.object(AlbumDiscoveryService, "from_config", return_value=self.service):
            for name in ("csrf", "_csrf"):
                for value in (None, "invalid"):
                    with self.subTest(field=name, value=value):
                        data = fields.copy()
                        if value is None:
                            del data[name]
                        else:
                            data[name] = value
                        response = self.client.post(action, data=data, with_csrf=False)
                        self.assertEqual(response.status_code, 403)
                        self.assertFalse(db.AlbumDiscoveryRelease.select().exists())

            self.assertEqual(self.client.post(action, data=fields, with_csrf=False).status_code, 303)
            self.assertNotIn(action, self.client.get("/recommendations/discovery").data)
            self.assertEqual(db.AlbumDiscoveryRelease.get().album_id, "101")
            self.assertEqual(db.AlbumDiscoveryOrder.select().dicts().get(), original)
            self.assertFalse(self.oracle.attempts)

    def test_other_account_cannot_restore_order_with_its_own_session(self) -> None:
        action, fields = self._restore_form()
        self._logout()
        home = self._login("bob", "B0b")
        fields["_csrf"], = html.fromstring(home.data).xpath('//meta[@name="web-csrf"]/@content')
        self.assertEqual(self.client.post(action, data=fields, with_csrf=False).status_code, 404)
        self.assertFalse(db.AlbumDiscoveryRelease.select().exists())

    def test_restore_rejects_changed_storefront_or_task_without_writing(self) -> None:
        action, fields = self._restore_form()
        config = self.service.config["ALBUM_DISCOVERY"]
        path = Path(config["library_root"]) / "settings.json"
        with patch.object(AlbumDiscoveryService, "from_config", return_value=self.service):
            original = db.AlbumDiscoveryOrder.select().dicts().get()
            for storefront, task in (("tr", "old-task"), ("cn", "wrong-task")):
                with self.subTest(storefront=storefront, task=task):
                    path.write_text(json.dumps({"aiDiscovery": {"storefront": storefront}}))
                    self.oracle.accepted[str(original["id"])] = task
                    with patch.dict(config, settings_file=str(path)):
                        response = self.client.post(action, data=fields, with_csrf=False)
                    self.assertEqual(response.status_code, 303)
                    self.assertFalse(db.AlbumDiscoveryRelease.select().exists())
                    self.assertEqual(db.AlbumDiscoveryOrder.select().dicts().get(), original)
                    self.assertFalse(self.oracle.attempts)
                    self.assertFalse(self.oracle.closed)

    def test_regional_console_queues_preview_and_confirms_through_service(self) -> None:
        from supysonic.album_discovery_service import AlbumDiscoveryConfirmation
        from supysonic.daemon.server import Daemon

        url = "/recommendations/discovery"
        self._login("alice", "Alic3")
        with self.app_context():
            config = current_app.config
            path = Path(config["ALBUM_DISCOVERY"]["library_root"]) / "settings.json"
            path.write_text('{"aiDiscovery":{"storefront":"tr","autoSubmit":true,"maxAlbumsPerDay":13}}')
            config["ALBUM_DISCOVERY"]["settings_file"] = str(path)

        discovery = AlbumDiscoveryCandidates(candidates=(self.item,))
        with patch.object(AlbumDiscoveryService, "from_config", return_value=self.service) as service_factory, patch.object(
            self.service, "_load_preview", return_value=(None, None),
        ) as load_preview, patch.object(
            self.service, "confirm", return_value=AlbumDiscoveryConfirmation("101", "ready"),
        ) as confirm, patch.object(
            self.service, "run_nightly", return_value={"status": "ready"},
        ) as nightly, patch.object(
            self.service, "reconcile_orders", return_value={"checked": 1, "ready": 1},
        ) as reconcile:
            page = self.client.get(url)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            self.assertIn("土耳其区专辑发现", page.data)
            self.assertIn("每日上限 13 张", page.data)
            self.assertNotIn("国区专辑发现", page.data)
            self.assertEqual(self.client.post(url).status_code, 403)
            with self.client.session_transaction() as session:
                token = session["album_discovery_csrf"]
            path_to_confirm = url + "/00000000-0000-0000-0000-000000000001/confirm"
            self.assertEqual(self.client.post(path_to_confirm, data={"csrf": token, "album_id": "101"}).status_code, 303)
            confirm.assert_called_once()
            self.assertIn("已排队", self.client.post(url, data={"csrf": token}).data)
            service_factory.assert_called_with(config, with_catalog=False)
            self.assertFalse(any(call.kwargs["generate"] for call in load_preview.call_args_list))
            with self.app_context():
                daemon = Daemon(config)
                self.assertEqual(daemon._Daemon__run_bilibili_discovery()["status"], "paused")
                self.assertEqual(daemon._Daemon__run_album_discovery()["status"], "ready")
                nightly.assert_called_once()
                load_preview.return_value = (object(), discovery)
                self.assertEqual(daemon._Daemon__run_regional_preview()["status"], "ready")
                load_preview.return_value = (None, None)
                self.assertEqual(daemon._Daemon__run_regional_preview()["status"], "paused")
            self.assertIn("土耳其区预演已完成", self.client.get(url).data)
            path.write_text('{"aiDiscovery":{"storefront":"tr","maxAlbumsPerDay":0}}')
            self.assertEqual(daemon._Daemon__run_album_discovery()["status"], "paused")
            self.assertEqual(daemon._Daemon__reconcile_album_discovery()["ready"], 1)
            path.unlink()
            self.assertEqual(daemon._Daemon__run_album_discovery()["status"], "unavailable")
            self.assertEqual(daemon._Daemon__reconcile_album_discovery()["ready"], 1)
            self.assertEqual(reconcile.call_count, 2)
            self.assertEqual(db.AlbumDiscoveryOrder.select().count(), 0)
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
