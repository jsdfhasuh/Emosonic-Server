import json
from datetime import datetime, timedelta
from pathlib import Path

from supysonic.db import (
    Album, AlbumDiscoveryPlacement, AlbumDiscoveryRelease, AlbumDiscoverySelection, Artist,
    Folder, Playlist, StarredTrack, Track, User, User_Play_Activity,
)
from supysonic.longitudinal_review import longitudinal_review
from supysonic.recommend import (
    _archive_recommended_playlist, _get_recommend_playlist_archive_root, getRecommendPlaylistName,
)

from ..testbase import TestBase


class LongitudinalReviewTest(TestBase):
    __with_api__ = True

    def setUp(self):
        super().setUp()
        self.user = User.get(User.name == "alice")
        self.other = User.get(User.name == "bob")
        artist = Artist.create(name="Artist")
        album = Album.create(artist=artist, name="Album")
        root = Folder.create(root=True, name="Music", path="/music")
        self.song, self.sibling = [
            Track.create(disc=1, number=n, duration=180, title=title, artist=artist, album=album,
                         path=f"/music/{n}.flac", bitrate=320, last_modification=1,
                         root_folder=root, folder=root)
            for n, title in enumerate(("Song", "Sibling"), 1)
        ]
        self.begin = datetime(2026, 12, 1, 2)
        self.listing = Playlist.create(
            user=self.user, name=getRecommendPlaylistName(self.user, "2026-12-01"),
            comment="recommended", created=self.begin, tracks=f"{self.song.id},bad-id",
        )

    def _play(self, days, song=None, user=None):
        User_Play_Activity.create(user=user or self.user, track=song or self.song,
                                  time=self.begin + timedelta(days=days))

    def _review(self, age):
        stamp = (self.begin + timedelta(days=age)).replace(hour=0)
        return longitudinal_review(self.user, stamp.date().isoformat(), stamp, self.config)

    def _archive(self):
        self.listing.tracks = str(self.song.id)
        path = _archive_recommended_playlist(self.listing, _get_recommend_playlist_archive_root(self.config))
        self.listing.delete_instance()
        return Path(path)

    def _discover(self):
        release = AlbumDiscoveryRelease.create(
            library_key="main", album_id="1", album_url="https://example.com/1",
            title="Album", artist="Artist", expected_tracks="{}",
        )
        choice = AlbumDiscoverySelection.create(
            release=release, user=self.user, representative_song_id="2",
            representative_track=self.song, evidence="[]", priority=0,
        )
        AlbumDiscoveryPlacement.create(
            selection=choice, user=self.user, playlist_id=self.listing.id, track_id=self.song.id,
            day=self.begin.date(), position=1, created_at=self.begin,
        )

    def test_complete_windows_only_and_no_future_or_private_data(self):
        self._play(1, user=self.other)
        self._play(6)
        self._play(7)
        self._play(29)
        self._play(30)
        StarredTrack.create(user=self.user, starred=self.song, date=self.begin + timedelta(days=7))
        self.assertIsNone(self._review(6))
        self.assertIsNone(longitudinal_review(self.user, "2026-12-08", self.begin))
        self.assertIsNone(longitudinal_review(self.other, "2026-12-08", datetime(2026, 12, 8)))
        early = self._review(7)["windows"]
        self.assertEqual(len(early), 1)
        self.assertEqual(early[0]["groups"][0]["firstObservedHere"], 1)
        self.assertEqual(early[0]["groups"][0]["newStars"], 0)
        self.assertEqual(early[0]["examples"][0]["observedDays"], 1)
        self.assertEqual(len(self._review(29)["windows"]), 1)
        later = self._review(30)["windows"][1]
        self.assertEqual(later["groups"][0]["newStars"], 1)
        self.assertEqual(later["groups"][0]["returnedOnLaterDay"], 1)
        self.assertEqual(later["examples"][0]["observedDays"], 2)
        self.assertIsNone(self._review(43))
        for private in (str(self.song.id), self.user.name, "/music", "skip"):
            self.assertNotIn(private, json.dumps(later))
        self.assertEqual(Playlist.get_by_id(self.listing.id).tracks, self.listing.tracks)

    def test_archive_survives_rotation_and_deduplicates_same_day(self):
        self._discover()
        self._archive()
        self._play(-100)
        self._play(0)
        self._play(2, self.sibling)
        early = self._review(7)["windows"][0]
        self.assertEqual(early["discoveryOnlyDays"], 0)
        self.assertEqual(early["fullPlaylistDays"], 1)
        group = early["groups"][0]
        self.assertEqual(group["source"], "albumDiscovery")
        self.assertTrue(group["priorPlay"])
        self.assertEqual(group["observed"], 0)
        self.assertEqual(group["followedByOtherAlbumTracks"], 1)

    def test_placement_only_has_no_full_playlist_denominator(self):
        self._discover()
        self.listing.delete_instance()
        self._play(0)
        self._play(6)
        early = self._review(7)["windows"][0]
        self.assertEqual((early["discoveryOnlyDays"], early["fullPlaylistDays"]), (1, 0))
        self.assertEqual(early["groups"][0]["returnedOnLaterDay"], 1)

    def test_latest_eligible_listing_counts_once(self):
        self._play(0)
        self._play(4)
        Playlist.create(user=self.user, name=getRecommendPlaylistName(self.user, "2026-12-03"),
                        comment="recommended", created=self.begin + timedelta(days=2),
                        tracks=str(self.song.id))
        self.assertFalse(self._review(7)["windows"][0]["groups"][0]["priorPlay"])
        later = self._review(9)["windows"][0]
        self.assertEqual(len(later["groups"]), 1)
        self.assertTrue(later["groups"][0]["priorPlay"])
        self.assertEqual(later["groups"][0]["listed"], 1)
        self.assertEqual(later["groups"][0]["observed"], 1)

    def test_damaged_or_misplaced_archives_are_ignored(self):
        path = self._archive()
        good = json.loads(path.read_text())
        for field, bad in (("user", self.other.name), ("created", "2026-12-02T00:00:00"),
                           ("playlist_id", "bad-id"), ("track_ids", ["bad-id"]),
                           ("recommendation_day", "2026-11-30")):
            with self.subTest(field=field):
                path.write_text(json.dumps(dict(good, **{field: bad})), encoding="utf-8")
                self.assertIsNone(self._review(7))
        path.write_text("{", encoding="utf-8")
        self.assertIsNone(self._review(7))

    def test_symlink_to_a_different_account_is_never_read(self):
        path = self._archive()
        target = path.parent.parent / "elsewhere.json"
        path.rename(target)
        try:
            path.symlink_to(target)
        except OSError:
            self.skipTest("Symbolic links unavailable to this test account")
        self.assertIsNone(self._review(7))
