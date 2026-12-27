import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from PIL import Image

from supysonic.album_discovery_catalog import CatalogAlbum, CatalogError, CatalogTrack
from supysonic.album_discovery_public_catalog import _parse_page
from supysonic.apple_metadata import download_artwork, match_album, match_artist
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
