from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch

from supysonic.acoustic_neighbors import neighbors_for
from supysonic.db import Album, Artist, Folder, Track, User
from supysonic.home_smart_cards import _recent_similar_items
from supysonic.similar_tracks import get_similar_tracks

from ..api.apitestbase import ApiTestBase


class AcousticTest(ApiTestBase):
    def setUp(self):
        super().setUp()
        self.user = User.get(User.name == "alice")
        folder = Folder.create(root=True, name="music", path="/music")

        def make(title, number, genre):
            artist = Artist.create(name=title)
            album = Album.create(name=title, artist=artist)
            return Track.create(
                title=title, disc=1, number=number, genre=genre, duration=180,
                has_art=False, album=album, artist=artist, bitrate=320,
                path=f"/music/{number}.flac", last_modification=1,
                root_folder=folder, folder=folder,
            )

        self.seed = make("Seed", 1, "jazz")
        self.other = make("Alpha", 2, "rock")
        self.close = make("Near", 3, "pop")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sound index.sqlite3"
        env = patch.dict(os.environ, EMOSONIC_ACOUSTIC_INDEX=str(self.path))
        env.start()
        self.addCleanup(env.stop)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript("""
                PRAGMA user_version=1;
                CREATE TABLE recording(i PRIMARY KEY,track UNIQUE,modified,seconds,path_hash);
                CREATE TABLE neighbor(seed,target,strength);
                INSERT INTO neighbor VALUES (0,1,890),(0,0,1000),(0,2,1001);
            """)
            for i, t in enumerate((self.seed, self.close, self.other)):
                db.execute("INSERT INTO recording VALUES(?,?,?,?,?)",
                           (i, t.id.hex, t.last_modification, t.duration, t._path_hash))

    def test_similarity_expands_only_the_home_shortlist_and_keeps_exclusions(self):
        self.assertEqual(list(neighbors_for(self.seed)), [self.close.id])
        args = dict(candidates=[self.other], metadata_by_track_id={})
        self.assertFalse(get_similar_tracks(self.seed.id, **args))
        match, = get_similar_tracks(self.seed.id, expand_neighbors=True, **args)
        self.assertEqual(match["track"].id, self.close.id)
        self.assertIn("听感相近", match["reasons"])
        hidden = {"hidden_artist_ids": {str(self.close.artist_id)}}
        self.assertFalse(get_similar_tracks(self.seed.id, expand_neighbors=True,
                                            preferences=hidden, **args))

    def test_legacy_similar_api_finds_a_track_outside_seed_genre(self):
        _, songs = self._make_request("getSimilarSongs", {"id": str(self.seed.id)}, "similarSongs")
        self.assertEqual([item.get("id") for item in songs], [str(self.close.id)])

    def test_recording_change_at_either_end_disables_match(self):
        Track.update(duration=183).where(Track.id == self.close.id).execute()
        self.assertFalse(get_similar_tracks(self.seed.id))
        self.seed.last_modification += 1
        self.assertFalse(neighbors_for(self.seed))

    def test_missing_damaged_and_unknown_formats_fall_back(self):
        self.other.genre = "jazz"
        self.other.save()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=2")
        self.assertFalse(neighbors_for(self.seed))
        self.path.write_bytes(b"not sqlite")
        with self.assertLogs("supysonic.acoustic_neighbors", level="WARNING"):
            self.assertEqual(get_similar_tracks(self.seed.id)[0]["track"], self.other)
        self.path.unlink()
        self.assertEqual(get_similar_tracks(self.seed.id)[0]["track"], self.other)
        self.assertFalse(self.path.exists())

    def test_recent_card_respects_dislikes_on_both_ends(self):
        context = {"eligible_tracks": [self.other], "metadata_by_track_id": {}, "preferences": {}}
        with patch("supysonic.home_smart_cards._recent_seed_tracks", return_value=[self.seed]):
            items = _recent_similar_items(self.user, 2, context)
            self.assertEqual([item["track"] for item in items], [self.close])
            for hidden in [self.seed, self.close]:
                context["preferences"] = {"disliked_song_ids": {str(hidden.id)}}
                self.assertFalse(_recent_similar_items(self.user, 2, context))
