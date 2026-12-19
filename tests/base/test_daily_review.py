from datetime import datetime, timedelta
import json
from unittest.mock import patch

from supysonic.daily_review import daily_review
from supysonic.db import (
    Album, AlbumDiscoveryPlacement, AlbumDiscoveryRelease, AlbumDiscoverySelection,
    Artist, Folder, Playlist, StarredTrack, Track, TrackArtist, User, User_Play_Activity,
)
from supysonic.library_quality import library_quality_report, log_weekly_library_report
from supysonic.metadata_pricing import MODEL, PROFILE_MODEL
from supysonic.recommend import getRecommendPlaylistName
from supysonic.recommendation_feedback import set_recommendation_feedback
from supysonic.recommendation_openai_daily import _daily_context

from ..testbase import TestBase


class DailyReviewTest(TestBase):
    __with_api__ = True

    def setUp(self):
        super().setUp()
        self.user = User.get(User.name == "alice")
        self.folder = Folder.create(root=True, name="root", path="/music")
        self.artist = Artist.create(name="Singer")
        self.album = Album.create(artist=self.artist, name="Album")
        self.day = "2026-12-19"
        self.end = datetime(2026, 12, 19)
        self.start = datetime(2026, 12, 18, 2)
        self.a = self._song("Song", 1)
        self.b = self._song("Other", 2)
        self.playlist = Playlist.create(
            user=self.user, name=getRecommendPlaylistName(self.user, "2026-12-18"),
            comment="recommended", created=self.start, tracks=f"{self.a.id},bad-id,{self.b.id}",
        )

    def _song(self, title, number, album=None):
        album = album or self.album
        return Track.create(
            disc=1, number=number, duration=180, title=title, artist=album.artist, album=album,
            path=f"/music/{number}.flac", bitrate=320, last_modification=1,
            folder=self.folder, root_folder=self.folder,
        )

    def test_review_observations_not_intent_or_skips(self):
        release = AlbumDiscoveryRelease.create(
            library_key="main", album_id="12", album_url="https://example.com/12",
            title="Album", artist="Singer", expected_tracks="{}",
        )
        selection = AlbumDiscoverySelection.create(
            release=release, user=self.user, representative_song_id="1",
            representative_track=self.a, evidence="[]", priority=0,
        )
        AlbumDiscoveryPlacement.create(
            selection=selection, user=self.user, playlist_id=self.playlist.id, track_id=self.a.id,
            day=self.start.date(), position=3, created_at=self.start,
        )
        for track, stamp in [
            (self.a, self.start - timedelta(seconds=1)), (self.a, self.start),
            (self.a, self.start), (self.b, self.start + timedelta(hours=1)), (self.a, self.end),
        ]:
            User_Play_Activity.create(user=self.user, track=track, time=stamp)
        User_Play_Activity.create(user=User.get(User.name == "bob"), track=self.a,
                                  time=self.start + timedelta(minutes=5))
        StarredTrack.create(user=self.user, starred=self.a, date=self.start)
        with patch("supysonic.recommendation_feedback.now", return_value=self.start):
            set_recommendation_feedback(self.user, str(self.b.id), "dislike")
        review = daily_review(self.user, self.day, self.end)
        self.assertEqual(review["playbackSource"], "unknown")
        self.assertEqual(review["sameDayOutcomes"], [{
            "daysAgo": 1, "listed": 2, "observed": 2, "repeated": 0, "newStars": 1,
            "disliked": 1, "likeMore": 0, "discoveries": 1, "discoveryObserved": 1,
            "otherAlbumTracksObservedLater": 1,
        }])
        for private in (str(self.a.id), self.user.name, "/music", "skipped"):
            self.assertNotIn(private, json.dumps(review))
        self.assertEqual(Playlist.get_by_id(self.playlist.id).tracks, self.playlist.tracks)

    def test_sol_review_only_and_retained_completed_days(self):
        with patch("supysonic.recommendation_openai_daily.now", return_value=self.end):
            args = (self.user, [self.b], 1, self.day, set(), 0)
            self.assertNotIn("dailyReview", _daily_context(*args, model=MODEL))
            review = _daily_context(*args, model=PROFILE_MODEL)["dailyReview"]
        self.assertEqual(review["sameDayOutcomes"][0]["observed"], 0)
        self.assertEqual(review["examples"], [])
        self.assertIsNone(daily_review(self.user, self.day, self.start))
        self.assertIsNone(daily_review(self.user, "2026-12-28", datetime(2026, 12, 28)))

    def test_weekly_report_resolves_aliases_without_merging_releases(self):
        alias = Artist.create(name="别名", real_artist=self.artist)
        edition = Album.create(name="ＡＬＢＵＭ", artist=alias)
        self._song(" ＳＯＮＧ ", 3, edition)
        other = Album.create(name="Album", artist=Artist.create(name="Ｓｉｎｇｅｒ"))
        self._song("Song", 4, other)
        TrackArtist.create(track_id=self.a, artist_id=alias, position=1)
        TrackArtist.create(track_id=self.b, artist_id=other.artist, position=1)
        report = library_quality_report(self.start.date())
        self.assertEqual(report["sameArtistNames"]["groups"], 1)
        self.assertEqual(report["sameAlbumNamesByArtist"]["entities"], 2)
        self.assertEqual(report["sameSongNamesByArtist"]["entities"], 2)
        self.assertEqual(report["tracksWithoutRelations"], 2)
        self.assertEqual(report["tracksMissingLeadInRelations"], 1)
        self.assertEqual(Album.select().count(), 3)
        self.assertEqual(Track.select().count(), 4)

    @patch("supysonic.library_quality.library_quality_report")
    def test_mondays_only_and_isolated_errors(self, report):
        log_weekly_library_report("2026-12-19")
        report.assert_not_called()
        report.side_effect = ValueError("broken metadata")
        with self.assertLogs("supysonic.library_quality", level="WARNING"):
            log_weekly_library_report("2026-12-21")
        report.assert_called_once()
