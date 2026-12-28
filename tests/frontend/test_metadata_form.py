from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from peewee import OperationalError
from PIL import Image

from supysonic.db import Album, AlbumArtist, Artist, Folder, Meta, Track, TrackArtist, User, db
from supysonic.tool import read_dict_from_json

from .frontendtestbase import FrontendTestBase
from ..testbase import MockResponse, TestConfig


class MetadataFormTestCase(FrontendTestBase):
    def setUp(self):
        self.logDir = tempfile.mkdtemp()
        TestConfig.WEBAPP = TestConfig.WEBAPP.copy()
        TestConfig.WEBAPP["log_dir"] = self.logDir
        TestConfig.WEBAPP["log_level"] = "INFO"
        super().setUp()
        self.client.application.config["BASE"]["tempdatafolder"] = self.logDir
        alice = User.get(User.name == "alice")
        with self.client.session_transaction() as session:
            session["userid"] = str(alice.id)
        self.artist = Artist.create(name="Primary Artist")
        self.root = Folder.create(root=True, name="Root", path="/tmp/root")
        self.folder = Folder.create(root=False, name="Album", path="/tmp/root/album", parent=self.root)

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.logDir)

    def readMetadataLog(self):
        with open(os.path.join(self.config.WEBAPP["log_dir"], "metadata.log"), "r", encoding="utf-8") as f:
            return f.read()

    def createImageUpload(self, color=(20, 40, 60)):
        imageBuffer = io.BytesIO()
        Image.new("RGB", (900, 900), color=color).save(imageBuffer, format="PNG")
        imageBuffer.seek(0)
        return imageBuffer

    def test_artists_form_updates_biography_and_photo(self):
        imageBuffer = self.createImageUpload()

        rv = self.client.post(
            "/artists",
            data={
                "action": "change_primary_artist",
                "id": str(self.artist.id),
                "name": self.artist.name,
                "primary_name": "",
                "biography": "Updated biography",
                "artist_photo": (imageBuffer, "artist.png"),
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(rv.status_code, 200)
        payload = rv.json
        self.assertEqual(payload["status"], "success")

        artist = Artist.get_by_id(self.artist.id)
        self.assertTrue(os.path.isfile(artist.artist_info_json))
        info = read_dict_from_json(artist.artist_info_json)
        self.assertEqual(info["biography"], "Updated biography")
        self.assertEqual(sorted(info["image"].keys()), ["large", "medium", "small"])
        log_content = self.readMetadataLog()
        self.assertIn("metadata event=artist_form_update", log_content)
        self.assertIn("result=success", log_content)
        self.assertIn("action=change_primary_artist", log_content)
        self.assertIn(f"artist_id={self.artist.id}", log_content)
        self.assertIn("biography_updated=true", log_content)
        self.assertIn("photo_updated=true", log_content)

    def test_artists_form_rejects_invalid_photo(self):
        rv = self.client.post(
            "/artists",
            data={
                "action": "change_primary_artist",
                "id": str(self.artist.id),
                "name": self.artist.name,
                "primary_name": "",
                "biography": "Updated biography",
                "artist_photo": (io.BytesIO(b"not-an-image"), "artist.txt"),
            },
            content_type="multipart/form-data",
        )

        self.assertEqual(rv.status_code, 400)
        self.assertEqual(rv.json["status"], "error")

    def test_artists_form_logs_no_change(self):
        rv = self.client.post(
            "/artists",
            json={
                "action": "change_primary_artist",
                "id": str(self.artist.id),
                "name": self.artist.name,
                "primary_name": "",
            },
        )

        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.json["message"], "no change needed")

        log_content = self.readMetadataLog()
        self.assertIn("metadata event=artist_form_update", log_content)
        self.assertIn("result=no_change", log_content)
        self.assertIn(f"artist_id={self.artist.id}", log_content)

    def _merge_fixture(self) -> tuple[Artist, Album, Track]:
        alias_artist = Artist.create(name="Alias Artist")
        album = Album.create(name="Merge Album", artist=alias_artist)
        track = Track.create(
            disc=1,
            number=1,
            title="Merge Track",
            duration=120,
            has_art=False,
            album=album,
            artist=alias_artist,
            bitrate=320,
            path="/tmp/root/album/merge-track.flac",
            last_modification=1,
            root_folder=self.root,
            folder=self.folder,
        )
        AlbumArtist.create(album_id=album, artist_id=alias_artist, position=1)
        AlbumArtist.create(album_id=album, artist_id=self.artist, position=2)
        TrackArtist.create(track_id=track, artist_id=alias_artist, position=1)
        TrackArtist.create(track_id=track, artist_id=self.artist, position=2)
        return alias_artist, album, track

    def test_artists_form_change_primary_artist_merges_existing_guest_relations(self):
        alias_artist, album, track = self._merge_fixture()
        rv = self.client.post(
            "/artists",
            json={
                "action": "change_primary_artist",
                "id": str(alias_artist.id),
                "name": alias_artist.name,
                "primary_name": self.artist.name,
            },
        )

        self.assertEqual(rv.status_code, 200)
        updated_album = Album.get_by_id(album.id)
        updated_track = Track.get_by_id(track.id)
        self.assertEqual(updated_album.artist_id, self.artist.id)
        self.assertEqual(updated_track.artist_id, self.artist.id)
        self.assertEqual(
            AlbumArtist.select().where(AlbumArtist.album_id == album, AlbumArtist.artist_id == self.artist).count(),
            1,
        )
        self.assertEqual(
            TrackArtist.select().where(TrackArtist.track_id == track, TrackArtist.artist_id == self.artist).count(),
            1,
        )

    def _photo(self, artist: Artist, target: str, photo: bytes, biography: str | None) -> MockResponse:
        data = {
            "action": "change_primary_artist", "id": str(artist.id), "name": artist.name,
            "primary_name": target, "artist_photo": (io.BytesIO(photo), "picture.jpg"),
        }
        if biography is not None:
            data["biography"] = biography
        return self.client.post("/artists", data=data)

    def _snapshot(self) -> tuple:
        rows = [set(model.select().tuples()) for model in
                (Artist, Album, Track, AlbumArtist, TrackArtist, Meta)]
        directory = Path(self.logDir) / "artist"
        files = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
        return rows, files

    def test_invalid_photo_preserves_profiles_credits_and_new_target_until_retry(self) -> None:
        source, album, track = self._merge_fixture()
        photo = (Path(__file__).parents[1] / "assets" / "cover.jpg").read_bytes()
        for artist in (source, self.artist):
            self.assertEqual(self._photo(artist, "", photo, artist.name).status_code, 200)
        before = self._snapshot()
        for target in ("", self.artist.name, "New target"):
            for biography in (None, "New biography"):
                with self.subTest(target=target, biography=biography):
                    response = self._photo(source, target, photo[:6], biography)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json["message"], "Invalid artist image")
                    self.assertEqual(self._snapshot(), before)
        retry = self._photo(source, self.artist.name, photo, None)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(Artist.get_by_id(source.id).real_artist_id, self.artist.id)
        self.assertEqual(Artist.get_by_id(self.artist.id).get_info()["biography"], self.artist.name)
        self.assertEqual(Album.get_by_id(album.id).artist_id, self.artist.id)
        self.assertEqual(Track.get_by_id(track.id).artist_id, self.artist.id)
        for model in (AlbumArtist, TrackArtist):
            self.assertEqual(list(model.select(model.artist_id, model.position).tuples()),
                             [(self.artist.id, 1)])

    def test_failure_during_file_replacement_restores_images_and_credits(self) -> None:
        source, _, _ = self._merge_fixture()
        original = self.createImageUpload().getvalue()
        self.assertEqual(self._photo(self.artist, "", original, "Keep me").status_code, 200)
        before = self._snapshot()
        replace = Path.replace

        def fail_second_image(path: Path, dest: Path) -> Path:
            if path.name == "medium.png":
                raise OSError("Simulated failure after the first image")
            return replace(path, dest)

        with patch.object(Path, "replace", fail_second_image):
            photo = self.createImageUpload((200, 100, 20)).getvalue()
            response = self._photo(source, self.artist.name, photo, "Replacement")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self._snapshot(), before)

    def test_commit_failure_restores_files_and_rolls_back_created_artist(self) -> None:
        source, _, _ = self._merge_fixture()
        original = self.createImageUpload().getvalue()
        self.assertEqual(self._photo(self.artist, "", original, "Keep me").status_code, 200)
        before = self._snapshot()
        photo = self.createImageUpload((200, 100, 20)).getvalue()
        for target in (self.artist.name, "New target"):
            with self.subTest(target=target):
                with patch.object(db.obj, "commit", side_effect=OperationalError("commit failed")) as commit:
                    response = self._photo(source, target, photo, "Replacement")
                commit.assert_called_once()
                self.assertEqual(response.status_code, 500)
                self.assertEqual(self._snapshot(), before)
