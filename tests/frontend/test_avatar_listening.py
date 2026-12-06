import json
from datetime import datetime, timedelta

from supysonic.avatar_listening import AvatarListeningShift, build_avatar_listening_shift
from supysonic.db import Album, Artist, Folder, Track, TrackMetadata, User, User_Play_Activity

from .frontendtestbase import FrontendTestBase


class AvatarListeningTestCase(FrontendTestBase):
    def setUp(self):
        super().setUp()
        self.alice = User.get(User.name == "alice")
        self.bob = User.get(User.name == "bob")
        self.reference = datetime(2026, 12, 6, 8)
        self.folder = Folder.create(root=True, name="Avatar", path="/music/avatar")
        self.artist = Artist.create(name="Artist")
        self.album = Album.create(name="Album", artist=self.artist)

    def add_track(self, title, mood, scene):
        track = Track.create(
            disc=1, number=1, title=title, duration=180, has_art=False,
            album=self.album, artist=self.artist, genre="pop", bitrate=320,
            path=f"/music/avatar/{title}.flac", last_modification=1,
            root_folder=self.folder, folder=self.folder,
        )
        TrackMetadata.create(
            track=track, track_last_modification=1, mood_json=json.dumps([mood]),
            scene_json=json.dumps([scene]), language="zh", confidence=0.9,
            provider="llm", source="llm",
        )
        return track

    def add_plays(self, track, hours_ago, count=1, user=None):
        for _ in range(count):
            User_Play_Activity.create(
                user=user or self.alice, track=track,
                time=self.reference - timedelta(hours=hours_ago),
            )

    def test_uses_window_shares_and_a_newly_repeated_track(self):
        nostalgic = self.add_track("Old favorite", "Nostalgia", "Home")
        dusk = self.add_track("Hanging Sun", "Longing", "River")
        single = self.add_track("One play", "Calm", "Street")
        foreign = self.add_track("Another account", "Joy", "Mountains")
        self.add_plays(nostalgic, 24, 2)  # The 24-hour boundary is in the prior window.
        self.add_plays(nostalgic, 1, 6)
        self.add_plays(dusk, 23.5, 1)
        self.add_plays(dusk, 0, 2)  # The current timestamp is included.
        self.add_plays(single, 1)
        self.add_plays(foreign, 48, 20)  # Older boundary and future plays are excluded.
        self.add_plays(foreign, -1, 20)
        self.add_plays(foreign, 2, 10, user=self.bob)

        self.assertEqual(build_avatar_listening_shift(self.alice, self.reference),
                         AvatarListeningShift(("longing",), ("river",), "Hanging Sun"))
        self.assertEqual(build_avatar_listening_shift(self.bob, self.reference),
                         AvatarListeningShift(("joy",), ("mountains",), "Another account"))

    def test_uses_previous_day_if_latest_window_is_empty(self):
        song = self.add_track("Evening", "Calm", "Library")
        self.add_plays(song, 30, 3)
        self.assertEqual(build_avatar_listening_shift(self.alice, self.reference),
                         AvatarListeningShift(("calm",), ("library",)))
        self.assertEqual(build_avatar_listening_shift(self.bob, self.reference), AvatarListeningShift())

    def test_ignores_an_unchanged_mix_and_equally_frequent_track(self):
        song = self.add_track("Evening", "Calm", "Library")
        self.add_plays(song, 25, 3)
        self.add_plays(song, 5, 3)
        self.assertEqual(build_avatar_listening_shift(self.alice, self.reference), AvatarListeningShift())
