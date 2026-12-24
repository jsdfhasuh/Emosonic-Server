"""Offline tests for Turkish storefront metadata and optional artist aliases."""
import json
import unittest
from unittest.mock import MagicMock, patch

from supysonic.album_discovery_catalog import CatalogAlbum, CatalogError, normalize_storefront_album_url
from supysonic.regional_catalog import _song, collect_catalog, lookup_release, lookup_releases


def track(**overrides):
    return {
        "country": "TUR", "kind": "song", "collectionId": 33001, "trackId": 77001,
        "collectionViewUrl": "https://music.apple.com/tr/album/test/33001?i=77001",
        "artistId": 44001, "trackName": "First", "artistName": "Artist",
        "collectionName": "Album", "trackTimeMillis": 183000, "trackCount": 7,
        "releaseDate": "2025-02-01", "previewUrl": "not retained", "wrapperType": "track",
        "discNumber": 1, "trackNumber": 1, **overrides,
    }


def response(rows=None, *, code=200, content=b""):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = code
    result.content = content
    result.json.return_value = {"results": rows or []}
    return result


def collection(album_id=33001, *, storefront="tr", count=2):
    return {"wrapperType": "collection", "collectionType": "Album", "collectionId": album_id,
            "collectionViewUrl": f"https://music.apple.com/{storefront}/album/test/{album_id}",
            "collectionName": "Verified Album", "artistName": "Artist", "trackCount": count}


class RegionalCatalogTest(unittest.TestCase):
    @patch("supysonic.regional_catalog.requests.get")
    def test_complete_release_preserves_original_positions_and_payload(self, get):
        get.return_value = response([
            collection(count=3), track(trackCount=3, trackId=77003, trackNumber=3),
            track(trackCount=3, trackId=77002, trackNumber=2, kind="music-video"), track(trackCount=3),
        ])
        album = lookup_release("33001", "tr")
        self.assertEqual(album.title, "Verified Album")
        self.assertEqual(album.storefront, "tr")
        self.assertEqual([(row.song_id, row.track_number) for row in album.tracks], [("77001", 1), ("77003", 3)])
        self.assertEqual(CatalogAlbum.from_payload(album.to_payload()), album)
        self.assertNotIn("storefront", album.to_payload())
        self.assertEqual(get.call_args.args[0], "https://itunes.apple.com/lookup")
        self.assertEqual(get.call_args.kwargs["params"], {
            "id": "33001", "country": "tr", "entity": "song", "media": "music", "limit": 200,
        })

    @patch("supysonic.regional_catalog.requests.get")
    def test_complete_release_keeps_only_a_consistent_song_row_album_title(self, get):
        header = {**collection(), "collectionName": "七里香"}
        alternate = "Common Jasmine Orange"
        first = track(collectionName=alternate)
        second = track(collectionName=alternate, trackId=77002, trackNumber=2)
        get.return_value = response([header, first, second])

        album = lookup_release("33001", "tr")
        self.assertEqual(album.title, "七里香")
        self.assertEqual(album.track_album_title, alternate)
        payload = album.to_payload()
        self.assertEqual(CatalogAlbum.from_payload(payload), album)
        with self.assertRaisesRegex(ValueError, "Invalid catalog release"):
            CatalogAlbum.from_payload({**payload, "track_album_title": [alternate]})
        del payload["track_album_title"]
        self.assertEqual(CatalogAlbum.from_payload(payload).track_album_title, "")

        for name in ("", header["collectionName"], "Different Edition"):
            with self.subTest(name=name):
                get.return_value = response([header, first, {**second, "collectionName": name}])
                self.assertEqual(lookup_release("33001", "tr").track_album_title, "")

    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_partial_batch_falls_back_for_missing_release_in_third_storefront(self, get, unused_sleep):
        us = collection(storefront="us", album_id=33002, count=1)
        us_track = track(country="USA", collectionId=33002, trackCount=1,
                         collectionViewUrl=us["collectionViewUrl"])
        get.side_effect = [response([us]), response([us, us_track]), response()]
        albums = lookup_releases(["33002", "33003"], "us")
        self.assertEqual(tuple(albums), ("33002",))
        self.assertEqual(albums["33002"].storefront, "us")
        self.assertEqual([call.kwargs["params"]["id"] for call in get.call_args_list], ["33002,33003", "33002", "33003"])

    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_multidisc_release_uses_collection_total_not_song_counts(self, get, unused_sleep):
        header = collection(count=3)
        rows = [track(trackCount=2), track(trackId=77002, trackNumber=2, trackCount=2),
                track(trackId=77003, discNumber=2, trackCount=1)]
        get.return_value = response([header, *reversed(rows)])
        album = lookup_release("33001", "tr")
        self.assertEqual([(row.disc_number, row.track_number) for row in album.tracks], [(1, 1), (1, 2), (2, 1)])
        get.assert_called_once()
        get.side_effect = [response([header, *rows[:2]]), response([header, *rows[:2]])]
        self.assertIsNone(lookup_release("33001", "tr"))
        get.side_effect = [response([header, *rows, track(trackId=77004, discNumber=3, trackCount=1)])]
        self.assertIsNone(lookup_release("33001", "tr"))

    @patch("supysonic.regional_catalog.requests.get")
    def test_identified_nonstreamable_audio_counts_but_is_omitted(self, get):
        audio = track()
        unavailable = track(trackId=77002, trackNumber=2, isStreamable=False, trackTimeMillis=None)
        get.return_value = response([collection(), audio, unavailable])
        self.assertEqual([row.song_id for row in lookup_release("33001", "tr").tracks], ["77001"])
        for invalid in ({"trackId": "unknown"}, {"trackNumber": 1}, {"isStreamable": "false"}):
            with self.subTest(invalid=invalid):
                get.return_value = response([collection(), audio, {**unavailable, **invalid}])
                self.assertIsNone(lookup_release("33001", "tr"))
        get.return_value = response([collection(count=1), {**unavailable, "trackNumber": 1}])
        self.assertIsNone(lookup_release("33001", "tr"))

    @patch("supysonic.regional_catalog.time.sleep")
    @patch("supysonic.regional_catalog.requests.get")
    def test_video_fallback_and_fail_closed_on_mismatches(self, get, unused_sleep):
        header, audio = collection(), track(trackCount=1)
        video_url = "https://music.apple.com/tr/music-video/test/77002?uo=4"
        video = track(trackCount=2, kind="music-video", trackId=77002, trackNumber=2,
                      collectionViewUrl=video_url, trackTimeMillis=None)
        get.side_effect = [response([header, audio]), response([header, audio, video])]
        self.assertEqual(len(lookup_release("33001", "tr").tracks), 1)
        self.assertEqual(get.call_args.kwargs["params"]["entity"], "musicVideo")
        for invalid_rows in ([audio], [header, audio, {**video, "kind": "podcast"}],
                             [header, audio, {**video, "country": "CHN"}],
                             [header, audio, {**video, "trackNumber": 1}],
                             [header, audio, {**video, "collectionId": 33002}]):
            with self.subTest(rows=invalid_rows):
                get.side_effect = [response(invalid_rows)]
                self.assertIsNone(lookup_release("33001", "tr"))
        for changes in ({"country": "CHN"}, {"trackNumber": 1}, {"collectionId": 33002},
                        {"collectionViewUrl": video_url.replace("/tr/", "/us/")},
                        {"collectionViewUrl": video_url.replace("https://", "http://")},
                        {"collectionViewUrl": video_url.replace("music.apple.com", "music.apple.com.invalid")},
                        {"collectionViewUrl": video_url.replace("77002", "77099")},
                        {"collectionViewUrl": video_url.replace("/test/", "/%2f/")},
                        {"collectionViewUrl": video_url.replace("77002", "name"), "trackId": "name"}):
            with self.subTest(changes=changes):
                get.side_effect = [response([header, audio]), response([header, audio, {**video, **changes}])]
                self.assertIsNone(lookup_release("33001", "tr"))
        for rows in ([header, {**audio, "trackName": "Changed"}, video],
                     [header, {**audio, "isStreamable": False}, video],
                     [header, audio, audio, video], [header, audio, video, video],
                     [header, {**audio, "trackId": 77002, "trackNumber": 2}],
                     [{**header, "trackCount": 3}, audio, video], []):
            with self.subTest(rows=rows):
                get.side_effect = [response([header, audio]), response(rows)]
                self.assertIsNone(lookup_release("33001", "tr"))
        get.side_effect = [response(code=429)]
        with self.assertRaises(CatalogError):
            lookup_release("33001", "tr")

    def test_territory_identity_and_metadata_only(self):
        self.assertEqual(normalize_storefront_album_url("https://music.apple.com/us/album/1?i=2#ignored", "1", "us"),
                         "https://music.apple.com/us/album/1")
        with self.assertRaises(ValueError):
            normalize_storefront_album_url("https://music.apple.com/us/album/1", "1", "US")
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
        self.assertEqual(result["stats"]["cn_alias_errors"], 1)

    @patch("supysonic.regional_catalog.requests.get")
    def test_rate_limit_blocks_further_calls(self, get):
        get.return_value = response(code=429)
        result = collect_catalog({"seeds": [{"artist": "A"}, {"artist": "B"}]}, {"songs": [], "artists": []})
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result["stats"]["tr_skipped"], 1)
        self.assertFalse(result["tr"])
