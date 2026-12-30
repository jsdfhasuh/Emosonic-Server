import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from PIL import Image

from supysonic.album_discovery_catalog import CatalogAlbum, CatalogError, CatalogTrack
from supysonic.album_discovery_public_catalog import PublicAppleMusicCatalog, _parse_page
from supysonic.apple_metadata import (
    _metadata_release, download_artwork, match_album, match_artist, match_artist_again,
    representative_tracks,
)
from supysonic.db import Album, Artist, Track


ART = "https://is1-ssl.mzstatic.com/image/thumb/Features/v4/a/b.jpg/{w}x{h}{c}.{f}"
ALBUM = "https://music.apple.com/cn/album/test/123"
ARTIST = "https://music.apple.com/cn/artist/test/456"


def descriptor(kind: str, identifier: str, url: str) -> dict:
    return {"kind": kind, "identifiers": {"storeAdamID": identifier}, "url": url}


def page(kind: str, identifier: str, url: str, section: str, rows: list):
    content = {"canonicalURL": url, "sections": [{"id": section, "items": rows}]}
    document = json.dumps({"data": [{"data": content}]})
    html = f'<script id="serialized-server-data" type="application/json">{document}</script>'
    return _parse_page(html, kind, identifier)


class CatalogMatchTest(TestCase):
    def setUp(self) -> None:
        self.artist = Artist(id=uuid4(), name="Singer")
        self.album = Album(id=uuid4(), artist=self.artist, name="Collection")
        self.tracks = [
            Track(title=title, album=self.album, artist=self.artist, path="",
                  duration=180 + i, disc=1, number=i)
            for i, title in enumerate(("First", "Second"), start=1)
        ]
        self.catalog = Mock()
        self.catalog._song_detail.return_value = (None, {})
        self.release = CatalogAlbum("123", "Collection", "Singer", ALBUM, (
            CatalogTrack("1001", "First", "Singer", 1, 1, 181200),
            CatalogTrack("1002", "Second", "Singer", 1, 2, 182000),
        ), release_date="2020-05-04")
        self.catalog.get_release.return_value = self.release
        self.header = {"title": "Singer", "artwork": {"dictionary": {"url": ART}},
                       "contentDescriptor": descriptor("artist", "456", ARTIST)}
        self.credit = {"title": "Singer", "segue": {"destination": self.header}}
        self.song = {"title": "First", "subtitleLinks": [self.credit],
                     "contentDescriptor": descriptor("song", "1001", ALBUM + "?i=1001")}
        self.row = {"artwork": self.header["artwork"], "subtitleLinks": [self.credit],
                    "contentDescriptor": descriptor("album", "123", ALBUM)}

        def lookup(kind: str, identifier: str):
            if kind == "artist":
                return page(kind, identifier, ARTIST, "artists_456_default.marker.ArtistDetailHeader-x",
                            [self.header])
            if identifier.startswith("Singer "):
                return page(kind, identifier, "https://music.apple.com/cn/search?term=" + identifier,
                            "square-section - album", [self.row])
            return page(kind, identifier, "https://music.apple.com/cn/search?term=" + identifier,
                        "track-section - song", [self.song])
        self.catalog._page.side_effect = lookup

    def test_exact_album_and_artist_use_distinct_catalog_entities(self) -> None:
        check = Mock()
        result = match_album(self.catalog, self.album, self.tracks, check)
        self.assertEqual((result.url, result.artwork, result.released), (ALBUM, ART, "2020-05-04"))
        portrait = match_artist(self.catalog, self.artist, self.tracks, check)
        self.assertEqual((portrait.url, portrait.artwork), (ARTIST, ART))
        check.assert_not_called()

    def test_apple_artist_fallback_is_never_a_portrait(self) -> None:
        self.header["fallbackArtwork"] = self.header.pop("artwork")
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks))
        self.header["circleArtwork"] = self.header["fallbackArtwork"]
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks))

    def test_name_alone_cannot_identify_artist(self) -> None:
        self.tracks[0].duration = 194
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks))
        self.tracks[0].duration = 181
        self.album.name = "Another album"
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks))

    def test_representative_recordings_prefer_originals(self) -> None:
        self.tracks[0].title = "First (DJ版)"
        self.assertEqual(representative_tracks(self.artist, self.tracks)[0].title, "Second")

    def test_alias_requires_an_actual_recording_and_positive_recheck(self) -> None:
        self.artist.name = "歌手"
        hints = {"aliases": ["Singer"], "works": [[0, ""]]}
        def run(check):
            return match_artist_again(self.catalog, self.artist, self.tracks, hints, check)
        self.assertIsNone(run(lambda _: False))
        self.assertEqual(run(lambda _: True).url, ARTIST)
        self.tracks[0].duration += 4
        self.assertIsNone(run(lambda _: True))
        self.tracks[0].duration -= 4
        self.album.name = "Unrelated"
        self.assertIsNone(run(lambda _: True))
        self.album.name = "Collection"
        with patch("supysonic.apple_metadata._song_id", return_value="9999"):
            self.assertIsNone(run(lambda _: True))
        hints["works"] = [[99, "First"]]
        self.assertIsNone(run(lambda _: True))

    def test_alias_cannot_select_a_duet_partner_or_namesake(self) -> None:
        self.artist.name = "Guest"
        hints = {"aliases": ["Singer"], "works": [[0, ""]]}
        self.tracks[0].artist = Artist(id=uuid4(), name="Singer")
        def run():
            return match_artist_again(self.catalog, self.artist, self.tracks, hints, lambda _: True)
        self.assertIsNone(run())
        second = {"contentDescriptor": descriptor("artist", "789", ARTIST.replace("456", "789"))}
        self.song["subtitleLinks"].append({"title": "Singer", "segue": {"destination": second}})
        self.assertIsNone(run())

    def test_multi_disc_reuses_validation_and_preserves_order_catalog(self) -> None:
        p = page("album", "123", ALBUM, "track-list-section - 123", [{"description": "2 首歌曲"}])
        p.schema = {"@type": "MusicAlbum", "url": ALBUM, "name": "Collection",
                    "byArtist": [{"name": "Singer", "url": ARTIST}]}
        for i in (1, 2):
            song = {"contentDescriptor": descriptor("song", str(1000+i), ALBUM + "?i=" + str(1000+i))}
            row = {**song, "title": "Title", "artistName": "Singer", "duration": 180000,
                   "discNumber": i, "trackNumber": 1, "playAction": {"$kind": "playAction", "items": [song]}}
            p.sections[f"track-list - 123 - {i}"] = {"items": [row]}
        catalog = PublicAppleMusicCatalog()
        catalog._pages[("album", "123")] = p
        self.assertIsNone(catalog.get_release("123"))
        self.assertEqual([t.disc_number for t in _metadata_release(catalog, "123").tracks], [1, 2])
        self.assertNotIn("track-list - 123", p.sections)
        row["discNumber"] = 1
        self.assertIsNone(_metadata_release(catalog, "123"))

    def test_missing_song_search_can_use_guest_credit_on_verified_host_album(self) -> None:
        guest = Artist(id=uuid4(), name="Guest")
        self.song["subtitleLinks"] = [self.credit]
        guest_link = {"title": "Guest", "segue": {"destination": {
            "contentDescriptor": descriptor("artist", "456", ARTIST)}}}
        host_link = {"title": "Singer", "segue": {"destination": {
            "contentDescriptor": descriptor("artist", "987", ARTIST.replace("456", "987"))}}}
        self.header["title"] = "Guest"
        self.row["subtitleLinks"] = [host_link]
        audio = {"url": "https://music.apple.com/cn/song/1001", "inAlbum": {"url": ALBUM}}
        self.catalog._song_detail.return_value = (
            Mock(schema={"audio": audio}), {"artistLinks": [host_link, guest_link]},
        )
        hints = {"aliases": [], "works": [[0, ""]]}
        self.assertEqual(match_artist_again(self.catalog, guest, self.tracks, hints, Mock()).url, ARTIST)
        audio["inAlbum"] = {"url": ALBUM.replace("123", "999")}
        self.assertIsNone(match_artist_again(self.catalog, guest, self.tracks, hints, Mock()))

    def test_multiple_same_name_credits_block_lookup(self) -> None:
        second = {"contentDescriptor": descriptor("artist", "789", ARTIST.replace("456", "789"))}
        self.song["subtitleLinks"].append({"title": "Singer", "segue": {"destination": second}})
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks))

    def test_credited_transliteration_needs_a_positive_decision(self) -> None:
        self.artist.name = "歌手"
        deny = Mock(return_value=False)
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks, deny))
        self.assertEqual(deny.call_args.args[0]["names"], ["歌手", "Singer"])
        self.assertTrue(match_artist(self.catalog, self.artist, self.tracks, lambda _: True).assisted)

    def test_different_release_name_requires_confirmed_matching_tracks(self) -> None:
        self.album.name = "合集"
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks))
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks, lambda _: False))
        check = Mock(return_value=True)
        self.assertTrue(match_album(self.catalog, self.album, self.tracks, check).assisted)
        self.assertNotIn("path", str(check.call_args))
        check.reset_mock()
        self.tracks[0].number = 2
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks, check))
        check.assert_not_called()

    def test_conflicting_id_duration_year_or_version_cannot_be_overridden(self) -> None:
        check = Mock(return_value=True)
        with patch("supysonic.apple_metadata._song_id", return_value="9000"):
            self.assertIsNone(match_album(self.catalog, self.album, self.tracks, check))
        self.tracks[0].duration += 6
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks, check))
        self.tracks[0].duration -= 6
        self.album.year = "2018"
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks, check))
        self.album.year = ""
        self.album.name += " (Live)"
        self.assertIsNone(match_album(self.catalog, self.album, self.tracks, check))
        check.assert_not_called()

    def test_tagged_artist_uses_song_credits_without_search(self) -> None:
        detail = Mock(schema={"audio": {"url": "https://music.apple.com/cn/song/1001",
                                        "inAlbum": {"url": ALBUM}}})
        self.catalog._song_detail.return_value = (detail, {"artistLinks": [self.credit]})
        with patch("supysonic.apple_metadata._song_id", return_value="1001"):
            self.assertEqual(match_artist(self.catalog, self.artist, self.tracks).url, ARTIST)
        self.catalog._page.assert_called_once_with("artist", "456")


class DownloadTest(TestCase):
    @patch("supysonic.apple_metadata.requests.get")
    def test_only_apple_square_images_and_no_redirects(self, get: Mock) -> None:
        for link in ("http://is1-ssl.mzstatic.com/image/thumb/a", "https://localhost/a",
                     ART.replace("mzstatic.com", "mzstatic.com.other.test")):
            with self.assertRaises(CatalogError):
                download_artwork(link)
        get.assert_not_called()
        response = MagicMock(status_code=200, headers={"Content-Type": "image/png"})
        get.return_value.__enter__.return_value = response
        data = BytesIO()
        Image.new("RGB", (600, 600)).save(data, format="PNG")
        response.iter_content.return_value = [data.getvalue()]
        self.assertEqual(download_artwork(ART).size, (600, 600))
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertTrue(get.call_args.args[0].endswith("1200x1200bb.jpg"))
        response.status_code = 302
        with self.assertRaises(CatalogError):
            download_artwork(ART)
        response.status_code = 200
        response.iter_content.return_value = [b"x" * (8 * 1024 * 1024 + 1)]
        with self.assertRaises(CatalogError):
            download_artwork(ART)
        data = BytesIO()
        Image.new("RGB", (600, 320)).save(data, format="PNG")
        response.iter_content.return_value = [data.getvalue()]
        with self.assertRaises(CatalogError):
            download_artwork(ART)
