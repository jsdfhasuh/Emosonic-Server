import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET

from supysonic import db
from supysonic.album_discovery_credits import _apply, apple_confirms, propose_names
from supysonic.nfo.artist_credits import artist_aliases, plan_folder, verified_aliases
from supysonic.nfo.artist_jobs import process_pending, queue_album


class VerifiedArtistTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.path = root / "Release" / "album.nfo"
        self.path.parent.mkdir()
        db.init_database("sqlite:///" + (root / "test.db").as_posix())
        self.addCleanup(db.release_database)
        library = db.Folder.create(root=True, path=str(root), name="root")
        self.folder = db.Folder.create(root=False, path=str(self.path.parent),
                                       parent=library, name="Release")
        self.artist = db.Artist.create(name="Vincy Chan")
        self.album = db.Album.create(name="Release", artist=self.artist)
        self.track = db.Track.create(
            album=self.album, artist=self.artist, disc=1, number=1, duration=210,
            title="Song", path=str(self.path.with_name("01.flac")), bitrate=256,
            folder=self.folder, root_folder=library, last_modification=0,
        )

    @patch("supysonic.nfo.artist_jobs._SETTLE_SECONDS", 0)
    @patch("supysonic.nfo.artist_jobs.validate_recommendation_settings")
    @patch("supysonic.nfo.artist_jobs.load_album_discovery_settings",
           return_value=SimpleNamespace(storefront="tr"))
    @patch("supysonic.nfo.artist_jobs.propose_names", return_value={"1": "泳儿"})
    @patch("supysonic.nfo.artist_jobs.requests.get")
    def test_dual_catalog_new_name_retains_original_id_and_provenance(self, get, propose, *_):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.json.side_effect = [
            {"results": [{"trackName": "Song", "trackTimeMillis": 210012,
                          "artistName": "Vincy Chan", "artistId": 42}]},
            {"results": [{"artistName": "泳儿", "artistId": 42}]},
        ]
        queue_album(self.album.id, discover=True)
        self.assertEqual(process_pending(None), {"localized": 1, "written": 1, "failed": 0})
        self.assertEqual([x.kwargs["params"]["country"] for x in get.call_args_list], ["tr", "cn"])
        self.assertEqual(db.Artist.get_by_id(self.artist.id).name, "泳儿")
        self.assertEqual(db.Artist.get(name="Vincy Chan").real_artist_id, self.artist.id)
        self.assertEqual(db.Track.get_by_id(self.track.id).artist_id, self.artist.id)
        xml = ET.parse(self.path)
        self.assertEqual(xml.findtext("track/artist"), "泳儿")
        self.assertEqual(xml.find("emosonicArtistAlias").attrib, {
            "original": "Vincy Chan", "canonical": "泳儿", "appleArtistId": "42",
            "verifiedBy": "apple-music", "storefront": "tr", "localizedStorefront": "cn",
        })
        self.assertIsNone(plan_folder(self.folder, artist_aliases(), verified_aliases()))
        queue_album(self.album.id, discover=True)
        self.assertEqual(process_pending(None)["written"], 0)
        self.assertEqual(propose.call_count, 1)
        db.Artist.update(real_artist=None).where(db.Artist.name == "Vincy Chan").execute()
        self.assertFalse(verified_aliases())

    @patch("supysonic.album_discovery_credits.requests.get")
    def test_source_only_cn_search_does_not_confirm_a_proposed_name(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.json.return_value = {"results": [{"artistName": "Vincy Chan", "artistId": 42}]}
        self.assertFalse(apple_confirms("42", "Vincy Chan", "虚构艺名"))

    def test_missing_target_requires_foreign_catalog_and_unique_identity(self):
        ids = {self.album.id}
        self.assertFalse(_apply("Vincy Chan", "泳儿", ids))
        self.assertFalse(_apply("Vincy Chan", "泳儿", ids, identifier="42", storefront="cn"))
        db.Meta.create(key="apple-id:42", value="already assigned")
        with self.assertLogs("supysonic.album_discovery_credits", level="INFO") as logged:
            self.assertFalse(_apply("Vincy Chan", "泳儿", ids, identifier="42", storefront="tr"))
        self.assertIn("apple_identity_conflict", str(logged.output))
        self.assertIsNone(db.Artist.get_or_none(db.Artist.name == "泳儿"))

    def test_ambiguous_or_out_of_scope_artist_is_not_renamed(self):
        db.Album.create(name="Other", artist=self.artist)
        self.assertFalse(_apply("Vincy Chan", "泳儿", {self.album.id},
                                identifier="42", storefront="tr"))
        self.assertEqual(db.Artist.get_by_id(self.artist.id).name, "Vincy Chan")
        self.assertFalse(verified_aliases())
        self.assertIsNone(db.Meta.get_or_none(db.Meta.key == "apple-id:42"))

    @patch("supysonic.nfo.artist_jobs._SETTLE_SECONDS", 0)
    @patch("supysonic.nfo.artist_jobs.validate_recommendation_settings")
    @patch("supysonic.nfo.artist_jobs.load_album_discovery_settings",
           return_value=SimpleNamespace(storefront="tr"))
    @patch("supysonic.nfo.artist_jobs.propose_names", return_value={"1": "泳儿"})
    @patch("supysonic.nfo.artist_jobs._recording_artist", side_effect=["42", "43"])
    @patch("supysonic.nfo.artist_jobs.apple_confirms")
    def test_two_releases_with_conflicting_artist_ids_are_not_combined(self, confirm, *_):
        other = db.Album.create(name="Other", artist=self.artist)
        db.Track.create(
            album=other, artist=self.artist, disc=1, number=1, duration=207,
            title="Another", path=str(self.path.with_name("02.flac")), bitrate=256,
            folder=self.folder, root_folder=self.folder.parent, last_modification=0,
        )
        for album in (self.album, other):
            queue_album(album.id, discover=True)
        self.assertEqual(process_pending(None)["localized"], 0)
        confirm.assert_not_called()
        self.assertEqual(db.Artist.get_by_id(self.artist.id).name, "Vincy Chan")

    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_sol_receives_only_the_ambiguous_recording(self, request):
        request.side_effect = [
            {"aliases": [], "review": ["1"]},
            {"aliases": [{"id": "1", "name": "泳儿"}], "review": []},
        ]
        self.assertEqual(propose_names(None, {"1": "Vincy Chan", "2": "AC/DC"}, {
            "1": {"album": "Release", "track": "Song"},
            "2": {"album": "Other", "track": "Highway"},
        }), {"1": "泳儿"})
        review = request.call_args_list[-1].args[1][-1]["content"]
        self.assertIn("Release", review)
        self.assertNotIn("Highway", review)
