import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from supysonic import db
from supysonic.album_discovery_credits import propose_names
from supysonic.metadata_pricing import MODEL, PROFILE_MODEL
from supysonic.openai_recommendations import OpenAIRecommendationError
from supysonic.scanner_func.scanner_persist import match_nfo_track, resolveTrackArtists
from supysonic.scanner_func.scanner_relations import _album_for_file


class CreditSafetyTest(unittest.TestCase):
    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_luna_then_only_ambiguous_keys_on_sol(self, request):
        config = {"discovery_model": PROFILE_MODEL, "daily_model": PROFILE_MODEL}
        request.side_effect = [
            {"aliases": [{"id": "1", "name": "田馥甄"}], "review": ["2", "bad"]},
            {"aliases": [{"id": "2", "name": "容祖儿"}], "review": []},
        ]
        self.assertEqual(propose_names(config, {"1": "Hebe Tien", "2": "Joey Yung", "3": "AC/DC"}),
                         {"1": "田馥甄", "2": "容祖儿"})
        first, second = request.call_args_list
        self.assertEqual(first.args[0]["discovery_model"], MODEL)
        self.assertEqual(first.kwargs["reasoning_effort"], "low")
        self.assertEqual(second.args[0]["discovery_model"], PROFILE_MODEL)
        self.assertNotIn("Hebe", str(second.args[1]))
        self.assertNotIn("AC/DC", str(second.args[1]))
        self.assertEqual(config["discovery_model"], PROFILE_MODEL)

    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_no_paid_retry_on_provider_error(self, request):
        request.side_effect = OpenAIRecommendationError("paused")
        with self.assertRaises(OpenAIRecommendationError):
            propose_names({}, {"1": "A"})
        self.assertEqual(request.call_count, 1)

    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_review_failure_keeps_unambiguous_names(self, request):
        request.side_effect = [
            {"aliases": [{"id": "1", "name": "田馥甄"}], "review": ["2"]},
            OpenAIRecommendationError("paused"),
        ]
        self.assertEqual(propose_names({}, {"1": "Hebe", "2": "X"}), {"1": "田馥甄"})

    @patch("supysonic.scanner_func.scanner_persist.findArtist", side_effect=lambda _, n: n)
    def test_ambiguous_or_incomplete_nfo_uses_file_credit(self, _):
        rows = [{"title": "Alpha", "artist": ["A"]}, {"title": "Beta", "artist": ["B"]}]
        self.assertEqual(match_nfo_track(rows, 1, 1, "Beta")["artist"], ["B"])
        self.assertIsNone(match_nfo_track(rows, 1, 1, "Other"))
        rows.append({"title": "Beta", "artist": ["C"]})
        self.assertIsNone(match_nfo_track(rows, 1, 1, "Beta"))
        for tag, expected in [("K/DA", ["K/DA"]), ("AC/DC", ["AC/DC"]),
                              ("薛之谦/韩红", ["薛之谦", "韩红"]), ("V;Jin", ["V", "Jin"])]:
            result, _ = resolveTrackArtists(None, {"album": {"track": rows}},
                                            {"disc": 1, "number": 1, "title": "Beta",
                                             "_tag_artists": [tag]}, ["Compilation"])
            self.assertEqual(result, expected)

    def test_two_editions_distinct_even_after_database_rebuild(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db.init_database("sqlite:///" + (root / "test.db").as_posix())
        self.addCleanup(db.release_database)
        artist = db.Artist.create(name="田馥甄")
        folder = db.Folder.create(root=True, name="music", path=str(root))
        found = []
        for directory in ("Edition A/CD1", "Edition B", "Edition A/CD2"):
            path = str(root / directory / "01.flac")
            album, _ = _album_for_file("无人知晓", artist, path)
            db.Track.create(album=album, artist=artist, title="Song", disc=1, number=1,
                            path=path, root_folder=folder, folder=folder, duration=123,
                            last_modification=0, bitrate=320)
            found.append(album.id)
            self.assertEqual(_album_for_file("无人知晓", artist, path)[0].id, album.id)
        self.assertEqual(found[0], found[2])
        self.assertNotEqual(found[0], found[1])

    def test_prune_keeps_guest_credited_only_on_track(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db.init_database("sqlite:///" + (root / "test.db").as_posix())
        self.addCleanup(db.release_database)
        lead = db.Artist.create(name="Lead")
        guest = db.Artist.create(name="Guest")
        orphan = db.Artist.create(name="Unused")
        folder = db.Folder.create(root=True, name="music", path=str(root))
        album = db.Album.create(name="Album", artist=lead)
        track = db.Track.create(
            album=album, artist=lead, title="Duet", disc=1, number=1,
            path=str(root / "01.flac"), root_folder=folder, folder=folder,
            duration=123, last_modification=0, bitrate=320,
        )
        db.TrackArtist.create(track_id=track, artist_id=guest, position=1)

        db.Artist.prune()

        self.assertIsNone(db.Artist.get_or_none(db.Artist.id == orphan.id))
        self.assertEqual(db.Artist.get_by_id(guest.id).name, "Guest")
        self.assertEqual(db.TrackArtist.get(db.TrackArtist.track_id == track).artist_id, guest)
