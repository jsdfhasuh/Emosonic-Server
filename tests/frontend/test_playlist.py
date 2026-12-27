# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2017-2022 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

import unittest
import uuid

from supysonic.db import Folder, Artist, Album, Track, Playlist, User
from supysonic.frontend.playlist import playlist_revision
from supysonic.recommend import RECOMMENDED_PLAYLIST_COMMENT

from .frontendtestbase import FrontendTestBase


class PlaylistTestCase(FrontendTestBase):
    def setUp(self):
        super().setUp()

        folder = Folder.create(name="Root", path="tests/assets", root=True)
        artist = Artist.create(name="Artist!")
        album = Album.create(name="Album!", artist=artist)

        track = Track.create(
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

        playlist = Playlist.create(name="Playlist!", user=User.get(name="alice"))
        for _ in range(4):
            playlist.add(track)
        playlist.save()

        self.playlistid = playlist.id

    def test_web_read_policy_applies_to_details_export_and_play(self) -> None:
        url = f"/playlist/{self.playlistid}"
        urls = [url, url + "/export", f"/player/playlists/{self.playlistid}"]
        Playlist.update(public=False).where(Playlist.id == self.playlistid).execute()
        self._login("bob", "B0b")
        for route in urls:
            self.assertEqual(self.client.get(route).status_code, 404, route)
        Playlist.update(public=True).where(Playlist.id == self.playlistid).execute()
        for route in urls:
            self.assertEqual(self.client.get(route).status_code, 200, route)
        self.assertEqual(len(self.client.get(urls[-1]).json["tracks"]), 4)
        Playlist.update(public=False).where(Playlist.id == self.playlistid).execute()
        User.update(admin=True).where(User.name == "bob").execute()
        for route in urls:
            self.assertEqual(self.client.get(route).status_code, 200, route)
        self.client.post(url, data={"name": "Other"})
        self.assertEqual(Playlist[self.playlistid].name, "Playlist!")
        Playlist.update(comment=RECOMMENDED_PLAYLIST_COMMENT).where(Playlist.id == self.playlistid).execute()
        self.assertEqual(self.client.get(urls[-1]).status_code, 404)

    def test_positions_reject_stale_edits_and_preserve_missing_ids(self) -> None:
        self._login("alice", "Alic3")
        url = f"/playlist/{self.playlistid}"
        payload = {"action": "remove", "position": "1", "revision": playlist_revision(Playlist[self.playlistid])}
        self.assertEqual(self.client.post(url, data=payload, with_csrf=False).status_code, 403)
        self.assertEqual(self.client.post(url, data=payload, headers={"X-CSRF-Token": "wrong"}).status_code, 403)
        self.client.post(url, data=payload)
        self.client.post(url, data=payload)
        record = Playlist[self.playlistid]
        self.assertEqual(len(record.tracks.split(",")), 3)
        record.tracks += "," + str(uuid.uuid4())
        record.save()
        for route in ["/playlist",url,url + "/export"]:
            self.assertEqual(self.client.get(route).status_code, 200)
        for route in ["/playlist", url]:
            html = self.client.get(route).data
            self.assertIn("1 unavailable", html)
            self.assertNotIn('data-play="playPlaylist"', html)
            self.assertNotIn('data-play="enqueuePlaylist"', html)
        self.assertIn('value="remove"', self.client.get(url).data)
        self.assertEqual(self.client.get(f"/player/playlists/{self.playlistid}").status_code, 404)
        self.assertEqual(Playlist[self.playlistid].tracks, record.tracks)

    def test_index(self):
        self._login("alice", "Alic3")
        rv = self.client.get("/playlist")
        self.assertIn("My playlists", rv.data)

    def test_index_hides_recommended_playlists(self):
        playlist = Playlist.create(
            name="alice's 2026-05-01 recommend playlist",
            user=User.get(name="alice"),
            comment=RECOMMENDED_PLAYLIST_COMMENT,
        )
        playlist.add(Track.select().first())
        playlist.save()

        self._login("alice", "Alic3")
        rv = self.client.get("/playlist")

        self.assertIn("Playlist!", rv.data)
        self.assertNotIn("2026-05-01 recommend playlist", rv.data)

    def test_details(self):
        self._login("alice", "Alic3")
        rv = self.client.get("/playlist/string", follow_redirects=True)
        self.assertIn("Invalid", rv.data)
        rv = self.client.get("/playlist/" + str(uuid.uuid4()), follow_redirects=True)
        self.assertIn("Unknown", rv.data)
        rv = self.client.get("/playlist/" + str(self.playlistid))
        self.assertIn("Playlist!", rv.data)
        self.assertIn("23bytes", rv.data)
        self.assertIn("Artist!", rv.data)
        self.assertIn("Album!", rv.data)

    def test_update(self):
        self._login("bob", "B0b")
        rv = self.client.post("/playlist/string", follow_redirects=True)
        self.assertIn("Invalid", rv.data)
        rv = self.client.post("/playlist/" + str(uuid.uuid4()), follow_redirects=True)
        self.assertIn("Unknown", rv.data)
        rv = self.client.post(
            "/playlist/" + str(self.playlistid), follow_redirects=True
        )
        self.assertNotIn("updated", rv.data)
        self.assertIn("not allowed", rv.data)
        self._logout()

        self._login("alice", "Alic3")
        rv = self.client.post(
            "/playlist/" + str(self.playlistid), follow_redirects=True
        )
        self.assertNotIn("updated", rv.data)
        self.assertIn("Missing", rv.data)
        self.assertEqual(Playlist[self.playlistid].name, "Playlist!")

        rv = self.client.post(
            "/playlist/" + str(self.playlistid),
            data={"name": "abc", "public": True},
            follow_redirects=True,
        )
        self.assertIn("updated", rv.data)
        self.assertNotIn("not allowed", rv.data)
        playlist = Playlist[self.playlistid]
        self.assertEqual(playlist.name, "abc")
        self.assertTrue(playlist.public)

    def test_delete(self):
        self._login("bob", "B0b")
        rv = self.client.post("/playlist/del/string", follow_redirects=True)
        self.assertIn("Invalid", rv.data)
        rv = self.client.post(
            "/playlist/del/" + str(uuid.uuid4()), follow_redirects=True
        )
        self.assertIn("Unknown", rv.data)
        rv = self.client.post(
            "/playlist/del/" + str(self.playlistid), follow_redirects=True
        )
        self.assertIn("not allowed", rv.data)
        self.assertEqual(Playlist.select().count(), 1)
        self._logout()

        self._login("alice", "Alic3")
        rv = self.client.post(
            "/playlist/del/" + str(self.playlistid), follow_redirects=True
        )
        self.assertIn("deleted", rv.data)
        self.assertEqual(Playlist.select().count(), 0)


if __name__ == "__main__":
    unittest.main()
