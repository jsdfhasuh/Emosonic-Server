import uuid
from pathlib import Path

from supysonic.db import Album, Artist, Folder, Image, SharedTrackLink, Track, User

from .frontendtestbase import FrontendTestBase


class ShareTrackTestCase(FrontendTestBase):
    def setUp(self):
        super().setUp()

        folder = Folder.create(name="Root", path="tests/assets", root=True)
        artist = Artist.create(name="Artist!")
        album = Album.create(name="Album!", artist=artist)

        self.track = Track.create(
            path="tests/assets/23bytes",
            title="23bytes",
            artist=artist,
            album=album,
            folder=folder,
            root_folder=folder,
            duration=2,
            disc=1,
            number=1,
            bitrate=320,
            last_modification=0,
        )

    def test_create_share_requires_login(self):
        rv = self.client.post(f"/track/{self.track.id}/share", follow_redirects=True)
        self.assertIn("Please login", rv.data)

    def test_create_and_open_share_link(self):
        self._login("alice", "Alic3")
        rv = self.client.post(f"/track/{self.track.id}/share")
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.json["status"], "success")
        self.assertEqual(SharedTrackLink.select().count(), 1)

        link = SharedTrackLink.select().first()
        self._logout()

        share_page = self.client.get(f"/share/track/{link.token}")
        self.assertIn("23bytes", share_page.data)
        self.assertIn("Artist!", share_page.data)

        stream = self.client.get(f"/share/track/{link.token}/stream")
        self.assertEqual(stream.status_code, 200)

    def test_share_index_and_disable(self):
        self._login("alice", "Alic3")
        self.client.post(f"/track/{self.track.id}/share")
        link = SharedTrackLink.select().first()

        rv = self.client.get("/share")
        self.assertIn("Shared tracks", rv.data)
        self.assertIn(link.token, rv.data)

        rv = self.client.post(f"/share/track/{link.token}/disable", follow_redirects=True)
        self.assertIn("disabled", rv.data)
        self.assertFalse(SharedTrackLink.get_by_id(link.id).enabled)

    def test_shared_album_cover_is_bound_to_link_and_revocable(self) -> None:
        path = Path("tests/assets/cover.jpg").resolve()
        Image.create(path=str(path), image_type="album", related_id=str(self.track.album_id))
        other = Album.create(name="Not shared", artist=self.track.artist)
        self._login("alice", "Alic3")
        self.client.post(f"/track/{self.track.id}/share")
        link = SharedTrackLink.get()
        self._logout()
        url = f"/share/track/{link.token}/cover/"
        eid = f"al-{self.track.album_id}"
        guest = self.client.application.test_client()
        with guest.get(url + eid) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, path.read_bytes())
            self.assertTrue(response.cache_control.no_store)
        self.assertEqual(self.client.get(url + f"al-{other.id}").status_code, 404)
        self.assertEqual(self.client.get(url + str(self.track.id)).status_code, 404)
        link.enabled = False
        link.save()
        self.assertEqual(self.client.get(url + eid).status_code, 404)

    def test_invalid_share_returns_404(self):
        rv = self.client.get(f"/share/track/{uuid.uuid4()}")
        self.assertEqual(rv.status_code, 404)
