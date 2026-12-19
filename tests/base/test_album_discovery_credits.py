import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from supysonic import db
from supysonic.album_discovery_credits import (
    _apply, apple_confirms, credits, matches_index, normalize_ready_artists, propose_names,
)


class ArtistCreditsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db.init_database("sqlite:///" + str(Path(directory.name) / "credits.db"))
        self.addCleanup(db.release_database)
        self.source = db.Artist.create(name="Tuo Jinglin")
        self.target = db.Artist.create(name="脱景麟")
        self.album = db.Album.create(name="Damn Love", artist=self.source)
        db.AlbumArtist.create(album_id=self.album, artist_id=self.source)
        folder = db.Folder.create(root=True, path=directory.name, name="library")
        self.track = db.Track.create(
            path="song.flac", disc=1, number=1, title="Song", duration=10, bitrate=32,
            last_modification=0, artist=self.source, album=self.album,
            root_folder=folder, folder=folder,
        )
        db.TrackArtist.create(track_id=self.track, artist_id=self.source)

    def test_all_collaborators_and_alias_required(self):
        label = "Tuo Jinglin & 于果"
        self.assertFalse(matches_index(self.album, label))
        partner = db.Artist.create(name="于果")
        db.AlbumArtist.create(album_id=self.album, artist_id=partner)
        self.assertTrue(matches_index(self.album, label))
        self.assertTrue(_apply("Tuo Jinglin", "脱景麟", {str(self.album.id)}))
        album = db.Album.get_by_id(self.album.id)
        self.assertEqual(album.artist_id, self.target.id)
        self.assertEqual(db.Track.get_by_id(self.track.id).artist_id, self.target.id)
        self.assertTrue(matches_index(album, label))
        self.assertFalse(matches_index(album, "Tuo Jinglin & 其他"))
        self.assertFalse(matches_index(album, "Tuo Jinglin & 于果 & 其他"))
        self.assertFalse(_apply("Tuo Jinglin", "脱景麟", {str(self.album.id)}))

    def test_single_alias_and_no_global_merge_of_other_releases(self):
        db.Album.create(name="Other", artist=self.source)
        self.assertFalse(_apply(self.source.name, self.target.name, {str(self.album.id)}))
        db.Artist.create(name="Alias", real_artist=self.source)
        self.assertTrue(matches_index(self.album, "Alias"))
        guest = db.Artist.create(name="Guest")
        db.AlbumArtist.create(album_id=self.album, artist_id=guest)
        self.assertTrue(matches_index(self.album, "Alias"))
        self.assertFalse(matches_index(self.album, "Guest"))
        self.assertFalse(matches_index(self.album, "Alias & Missing"))
        self.assertFalse(matches_index(self.album, "Unrelated"))

    def test_literal_comma_kept_with_guest_and_nfo_alias(self):
        from supysonic.scanner_func.scanner_nfo import _splitArtists
        from supysonic.nfo.artist_credits import update_xml

        expected = ["Tyler, The Creator", "Pharrell Williams"]
        self.assertEqual(credits("Tyler, The Creator & Pharrell Williams"), expected)
        self.assertEqual(_splitArtists("Tyler,The Creator,Pharrell Williams"), expected)
        self.assertEqual(_splitArtists("Tyler,Guest"), ["Tyler", "Guest"])
        raw = b"<album><artist>Tyler,The Creator,Guest</artist></album>"
        self.assertIn(b"Tyler, The Creator, Pharrell Williams",
                      update_xml(raw, {"Guest": "Pharrell Williams", "Tyler": "Other"}))

    def test_slash_is_not_a_separator(self):
        self.assertEqual(credits("K/DA, Madison Beer & i-dle"), ["K/DA", "Madison Beer", "i-dle"])

    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_untrusted_duplicates_and_unknown_ids(self, request):
        request.return_value = {"aliases": [
            {"id": "1", "name": "甲"}, {"id": "1", "name": "乙"},
            {"id": "2", "name": "丙"}, {"id": "3", "name": "A"},
            {"id": "4", "name": "脱景麟"},
        ]}
        self.assertEqual(propose_names(None, {"1": "A", "3": "B", "4": "Tuo Jinglin"}),
                         {"4": "脱景麟"})

    @patch("supysonic.album_discovery_credits.requests.get")
    def test_wrong_apple_artist_and_ambiguous_homonym_rejected(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        row = {"artistName": "脱景麟", "artistId": 42}
        response.json.return_value = {"results": [row]}
        self.assertFalse(apple_confirms("43", "Tuo Jinglin", "脱景麟"))
        self.assertTrue(apple_confirms("42", "Tuo Jinglin", "脱景麟"))
        response.json.return_value["results"].append(dict(row, artistId=43))
        self.assertFalse(apple_confirms("42", "Tuo Jinglin", "脱景麟"))

    @unittest.skipUnless(hasattr(db.AlbumDiscoveryRelease, "storefront"), "regional schema")
    @patch("supysonic.album_discovery_credits.apple_confirms")
    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_only_verified_ready_non_cn_album_is_localized(self, request, confirm):
        user = db.User.create(name="listener", password="password", salt="salt")
        release = db.AlbumDiscoveryRelease.create(
            artist="Tuo Jinglin & 于果", album_id="12", title="Damn Love", storefront="tr",
            album_url="https://music.apple.com/tr/album/damn-love/12", library_key="main",
            expected_tracks="{}", reconciliation=json.dumps({
                "ready": True, "local_album_id": str(self.album.id),
            }),
        )
        db.AlbumDiscoverySelection.create(
            user=user, release=release, priority=1, representative_song_id="34",
            representative_track=self.track, evidence=json.dumps([{
                "selected": True, "song_id": "34", "related_artist_id": "42",
                "related_artist": "Tuo Jinglin & 于果",
            }]),
        )
        request.return_value = {"aliases": [{"id": "42", "name": "脱景麟"}]}
        self.assertEqual(normalize_ready_artists(None, [release.id]), 0)
        request.assert_not_called()
        release.ready_at = datetime.now()
        release.save()
        confirm.return_value = False
        self.assertEqual(normalize_ready_artists(None, [release.id]), 0)
        self.assertIsNone(db.Artist.get_by_id(self.source.id).real_artist_id)
        confirm.return_value = True
        self.assertEqual(normalize_ready_artists(None, [release.id]), 1)
        self.assertEqual(db.Artist.get_by_id(self.source.id).real_artist_id, self.target.id)
        self.assertEqual(normalize_ready_artists(None, [release.id]), 0)
        self.assertEqual(request.call_count, 2)
