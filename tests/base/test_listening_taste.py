import json
from datetime import datetime, timedelta

from supysonic.album_discovery_quota import SHANGHAI
from supysonic.db import Album, Artist, Folder, Track, TrackMetadata, User, User_Play_Activity
from supysonic.listening_taste import album_gems, taste_evidence
from supysonic.recommendation_feedback import set_recommendation_feedback

from ..testbase import TestBase


REFERENCE = datetime(2026, 12, 20, 12, tzinfo=SHANGHAI)


class ListeningTasteTest(TestBase):
    def setUp(self):
        super().setUp()
        self.user = User.get(User.name == "alice")
        self.other = User.get(User.name == "bob")
        self.folder = Folder.create(root=True, name="Music", path="/private/music")
        self.number = 0

    def track(self, title, singer="One", album="First", tag="Synthpop", mood="bright",
              confidence=0.9, modified=1):
        self.number += 1
        artist, _ = Artist.get_or_create(name=singer)
        record, _ = Album.get_or_create(name=album, artist=artist)
        track = Track.create(title=title, artist=artist, album=record, genre="K-Pop",
                             disc=1, number=self.number, duration=160, bitrate=320,
                             path=f"/private/music/{self.number}.flac", last_modification=1,
                             root_folder=self.folder, folder=self.folder)
        TrackMetadata.create(track=track, track_last_modification=modified, provider="llm",
                             confidence=confidence, tags_json=json.dumps(["K-Pop", tag, tag]),
                             mood_json=json.dumps([mood]))
        return track

    def listen(self, track, days, user=None):
        for day in days:
            stamp = (REFERENCE - timedelta(days=day)).astimezone().replace(tzinfo=None)
            User_Play_Activity.create(user=user or self.user, track=track, time=stamp)

    def test_disjoint_windows_artist_support_and_redaction(self):
        first = self.track("First song")
        self.listen(first, [1, 1, 7, 8, 31, -1])
        self.listen(self.track("Another", "Two"), [2, 3, 8, 10])
        self.listen(self.track("Same day"), [2, 2])
        self.listen(self.track("Stale", modified=2), [1, 2])
        self.listen(self.track("Unreliable", confidence=0.3), [1, 2])
        self.listen(self.track("Other user"), [1, 2], self.other)
        hidden = self.track("Hidden")
        self.listen(hidden, [1, 2])
        set_recommendation_feedback(self.user, str(hidden.id), "dislike_song")
        evidence = taste_evidence(self.user, REFERENCE)
        self.assertEqual((evidence["crossDayTracks30"], evidence["withLabels"]), (4, 2))
        self.assertEqual(evidence["last7"]["tags"], [
            {"label": "synthpop", "artists": 2, "tracks": 2, "plays": 5},
        ])
        self.assertEqual(evidence["previous23"]["moods"][0]["plays"], 3)
        self.assertEqual(evidence["examples"][0]["playDays30"], 4)
        for text in ("Hidden", "Unreliable", "Stale", "Same day", "Other user",
                     "alice", str(first.id), str(self.user.id), "/private"):
            self.assertNotIn(text, json.dumps(evidence))

    def test_single_artist_is_not_cross_artist_evidence(self):
        self.listen(self.track("One"), [2, 3])
        self.listen(self.track("Two"), [2, 3])
        self.assertEqual(taste_evidence(self.user, REFERENCE)["last7"]["tags"], [])
        self.assertEqual(taste_evidence(self.other, REFERENCE), {})

    def test_gems_filter_history_variants_recent_feedback_and_bad_labels(self):
        anchor = self.track("Anchor")
        self.listen(anchor, [2, 3, 5])
        self.listen(self.track("Old", album="Original"), [120])
        self.track("Old (2026 Remaster)")
        self.track("Anchor - Live")
        self.track("Unrelated", tag="Funk", mood="dark")
        self.track("Stale", modified=2)
        self.track("Weak", confidence=0.1)
        blocked = self.track("Blocked")
        set_recommendation_feedback(self.user, str(blocked.id), "dislike_song")
        recent = self.track("Recent")
        expected = self.track("Hidden gem", mood="different")
        self.listen(expected, [1], self.other)
        tracks, signals = album_gems(self.user, REFERENCE, [str(recent.id)])
        self.assertEqual([row.id for row in tracks], [expected.id])
        self.assertEqual(tracks[0].last_modification, 1)
        self.assertEqual(signals, {str(expected.id): {
            "sourceArtist": "One", "sourceTitle": "Anchor", "sourcePlayDays30": 3,
            "sharedTags": ["synthpop"], "sharedMoods": [],
        }})
        self.assertEqual(album_gems(self.other, REFERENCE, []), ([], {}))

    def test_album_and_artist_diversity_and_limit(self):
        for singer, record in (("One", "A"), ("One", "B"), ("Two", "C")):
            self.listen(self.track("Anchor " + record, singer, record), [1, 4])
            self.track("New " + record, singer, record)
            self.track("Another " + record, singer, record)
        tracks, signals = album_gems(self.user, REFERENCE, [])
        self.assertEqual(len({row.artist_id for row in tracks}), 2)
        self.assertEqual(len(signals), 2)
        self.assertEqual(len(album_gems(self.user, REFERENCE, [], limit=1)[0]), 1)
        self.assertEqual(album_gems(self.user, REFERENCE, [], limit=0), ([], {}))
