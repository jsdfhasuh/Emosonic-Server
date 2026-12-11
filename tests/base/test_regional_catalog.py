"""Offline tests for Turkish storefront metadata and optional artist aliases."""
import json
import unittest
from unittest.mock import MagicMock, patch

from supysonic.regional_catalog import _song, collect_catalog, verify_releases


def track(**overrides):
    return {
        "country": "TUR", "kind": "song", "collectionId": 33001, "trackId": 77001,
        "collectionViewUrl": "https://music.apple.com/tr/album/test/33001?i=77001",
        "artistId": 44001, "trackName": "First", "artistName": "Artist",
        "collectionName": "Album", "trackTimeMillis": 183000, "trackCount": 7,
        "releaseDate": "2025-02-01", "previewUrl": "not retained", **overrides,
    }


def response(rows=None, *, code=200, content=b""):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = code
    result.content = content
    result.json.return_value = {"results": rows or []}
    return result


class RegionalCatalogTest(unittest.TestCase):
    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_release_verification_uses_ids_across_localized_titles(self, get, unused_sleep):
        first = _song(track(trackCount=2))
        second = _song(track(trackCount=2, trackId=77002))
        get.return_value = response([track(collectionName="翻译", trackId=77002),
                                     track(country="CHN", trackId=77003)])
        verify_releases([first], [first])
        self.assertEqual(first["status"], "complete")
        get.return_value = response([track(kind="music-video", trackId=77003)])
        verify_releases([first], [first])
        self.assertEqual((first["track_count"], first["video_count"]), (1, 1))
        get.return_value = response(code=429)
        verify_releases([second], [second])
        self.assertEqual(second["status"], "partial")

    def test_territory_identity_and_metadata_only(self):
        self.assertIsNone(_song(track(country="CHN")))
        self.assertIsNone(_song(track(collectionViewUrl="https://music.apple.com/cn/album/a/33001")))
        self.assertIsNone(_song(track(collectionId=33002)))
        self.assertIsNone(_song(track(kind="music-video")))
        self.assertIsNone(_song(track(trackTimeMillis=None)))
        row = _song(track())
        self.assertEqual(row["duration"], 183)
        self.assertNotIn("Url", str(row))

    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_artist_credit_and_query_deduplication(self, get, unused_sleep):
        item = {"title": "歌手", "contentDescriptor": {"kind": "artist",
                "identifiers": {"storeAdamID": "44001"}, "url": "https://music.apple.com/cn/artist/a/44001"}}
        page = {"data": [{"data": {"canonicalURL": "https://music.apple.com/cn/search?term=Artist",
                "sections": [{"id": "bubble-section - artist", "items": [item]}]}}]}
        html = '<script id="serialized-server-data" type="application/json">' + json.dumps(page) + '</script>'
        get.side_effect = [response([track(), track()]), response(content=html.encode())]
        result = collect_catalog({"seeds": [{"artist": "Artist"}]}, {
            "songs": [{"artist": "ARTIST", "title": "First"}], "artists": [],
        })
        self.assertEqual(get.call_count, 2)
        self.assertFalse(get.call_args_list[0].kwargs["allow_redirects"])
        self.assertEqual(get.call_args_list[0].kwargs["params"]["country"], "tr")
        self.assertEqual(len(result["tr"]), 1)
        self.assertEqual({r["artist"] for r in result["artist_names"]}, {"歌手", "Artist"})

    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_territory_redirect_and_partial_results(self, get, unused_sleep):
        get.side_effect = [response([track()]), response(code=302),
                           response([track(trackName="Second", trackId=77002)])]
        result = collect_catalog({"seeds": []}, {"songs": [{"artist": "Artist", "title": "Second"}],
                                                 "artists": []})
        self.assertEqual([row["title"] for row in result["tr"]], ["First", "Second"])
        self.assertEqual(result["stats"]["cn_errors"], 1)

    @patch("supysonic.regional_catalog.requests.get")
    def test_rate_limit_blocks_further_calls(self, get):
        get.return_value = response(code=429)
        result = collect_catalog({"seeds": [{"artist": "A"}, {"artist": "B"}]}, {"songs": [], "artists": []})
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result["stats"]["tr_skipped"], 1)
        self.assertFalse(result["tr"])
