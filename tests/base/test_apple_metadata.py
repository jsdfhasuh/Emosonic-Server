import json
from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

from PIL import Image

from supysonic.album_discovery_catalog import CatalogAlbum, CatalogArtist, CatalogError, CatalogTrack
from supysonic.album_discovery_public_catalog import PublicAppleMusicCatalog, _parse_page
from supysonic.apple_metadata import (
    _metadata_release, download_artwork, match_album, match_artist, match_artist_again,
    representative_tracks,
)
from supysonic.artist_recordings import (
    _host_names, _indexed_credit, _itunes_credit, _itunes_release, _on_profile, _regional_feature,
    _release_credit, _release_ids, _same_title,
    _vocal_credit, match_artist_recordings,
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
        verified = match_artist(self.catalog, self.artist, self.tracks, allow_unpictured=True)
        self.assertEqual((verified.url, verified.artwork), (ARTIST, ""))
        self.header["title"] = "Different artist"
        self.assertIsNone(match_artist(self.catalog, self.artist, self.tracks, allow_unpictured=True))

    @patch("supysonic.artist_recordings._LOOKUP")
    def test_extended_artist_list_verifies_host_slot_and_edition(self, lookup):
        guest = Artist(id=uuid4(), name="Guest")
        label = CatalogArtist("456", "Guest")
        lookup.storefront = "us"
        header = {"wrapperType": "artist", "artistName": "Guest", "artistId": 456}
        song = {"wrapperType": "track", "kind": "song", "artistName": "Singer & Guest",
                "artistId": 999, "trackName": "First", "trackId": 1001, "trackTimeMillis": 181400,
                "trackNumber": 1, "discNumber": 1, "trackCount": 2, "collectionName": "Collection",
                "collectionId": 123, "collectionViewUrl": ALBUM.replace("/cn/", "/us/") + "?i=1001"}
        def match(**extra):
            lookup._results.return_value = [header, dict(song, **extra)]
            return _indexed_credit(guest, self.tracks, label, lambda _: False)
        self.assertEqual(match(), self.tracks[0])
        self.assertEqual(match(artistName="Singer", trackName="First (with Guest)"), self.tracks[0])
        for change in (dict(artistName="Singer"), dict(artistName="Other & Guest"),
                       dict(artistName="Singer & Guest Two"), dict(trackNumber=2),
                       dict(trackName="First (Live)"), dict(trackTimeMillis=190000),
                       dict(collectionName="Unrelated"), dict(trackId=222)):
            self.assertIsNone(match(**change))
        with patch("supysonic.artist_recordings._song_id", return_value="222"):
            self.assertIsNone(match())
        header["artistId"] = 777
        self.assertIsNone(match())

    @patch("supysonic.artist_recordings._candidates")
    def test_ensemble_vocalist_requires_same_dedicated_art_and_song(self, candidates):
        candidates.return_value = {"456": CatalogArtist("456", "Singer")}
        data = {"url": "https://music.apple.com/cn/song/1001", "inAlbum": {"url": ALBUM}}
        credit = {"name": "Singer", "roleNames": ["声乐"], "artwork": self.header["artwork"]}
        detail = Mock(schema={"audio": data})
        detail.rows.return_value = [credit]
        self.catalog._song_detail.return_value = detail, {"title": "First"}
        def match():
            return _vocal_credit(self.catalog, self.artist, "1001", "123", "First", [])
        self.assertEqual(match().artist_id, "456")
        credit["roleNames"] = ["吉他"]
        self.assertIsNone(match())
        credit["roleNames"] = ["声乐"]
        credit["artwork"] = {"dictionary": {"url": ART.replace("b.jpg", "different.jpg")}}
        self.assertIsNone(match())
        credit["artwork"] = self.header["artwork"]
        data["inAlbum"]["url"] = ALBUM.replace("123", "222")
        self.assertIsNone(match())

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

    @patch("supysonic.artist_recordings._host_names", return_value=frozenset())
    def test_verified_feature_on_guest_profile_without_an_apple_guest_link(self, known_names) -> None:
        guest = Artist(id=uuid4(), name="Guest")
        self.header["title"] = "Guest"
        title = "First (feat. Guest)"
        item = {**self.song, "title": title, "duration": 181450,
                "playAction": {"$kind": "playAction", "items": [self.song]}}
        search = page("search", "Guest", "https://music.apple.com/cn/search?term=Guest",
                      "bubble-section - artist", [self.header])
        profile = page("artist", "456", ARTIST, "a.ArtistDetailHeader-x", [self.header])
        key = "a.TopSongs-TrackLockupSection"
        profile.sections[key] = {"items": [item]}
        self.catalog._page.side_effect = lambda kind, _: search if kind == "search" else profile
        host = {"title": "Singer", "segue": {"destination": {
            "contentDescriptor": descriptor("artist", "789", ARTIST.replace("456", "789"))}}}
        audio = {"url": "https://music.apple.com/cn/song/1001", "inAlbum": {"url": ALBUM}}
        detail = {"title": title, "artistLinks": [host]}
        self.catalog._song_detail.return_value = Mock(schema={"audio": audio}), detail

        def match():
            return match_artist_recordings(self.catalog, guest, self.tracks, {}, Mock())

        self.assertEqual(match().url, ARTIST)
        profile.sections[key] = {"items": [{"tracks": [item]}]}
        self.assertEqual(match().url, ARTIST)
        with patch("supysonic.artist_recordings._release_ids", return_value=()), \
                patch.object(Album, "tracks", MagicMock()):
            host["title"] = "Unrelated"
            self.assertIsNone(match())
            decide = Mock(return_value=False)
            candidate = CatalogArtist("456", "Guest")
            self.assertIsNone(_on_profile(self.catalog, guest, candidate, self.tracks, decide))
            self.assertEqual(decide.call_args.args[0]["names"], ["Singer", "Unrelated"])
            host["title"] = "歌手"
            known_names.return_value = frozenset({"singer"})
            self.assertEqual(_on_profile(self.catalog, guest, candidate, self.tracks, decide), self.tracks[0])
            decide.assert_called_once()
            known_names.return_value = frozenset()
            decide.return_value = True
            self.assertEqual(_on_profile(self.catalog, guest, candidate, self.tracks, decide), self.tracks[0])
            detail["artistLinks"] = [host, host]
            self.assertIsNone(_on_profile(self.catalog, guest, candidate, self.tracks, decide))
            detail["artistLinks"] = [host]
            host["title"] = "Singer"
            item["title"] = detail["title"] = "First (feat. Someone Else)"
            self.assertIsNone(match())
            item["title"] = detail["title"] = title
            item["duration"] = 190000
            self.assertIsNone(match())
            item["duration"] = 181450
            with patch("supysonic.artist_recordings._song_id", return_value="9999"):
                self.assertIsNone(match())
            audio["inAlbum"]["url"] = ALBUM.replace("123", "999")
            self.assertIsNone(match())

    def test_compilation_without_album_artist_requires_individual_track_evidence(self) -> None:
        self.song.update(title="First", artistName="Singer", discNumber=1, trackNumber=1,
                         duration=181450, playAction={"$kind": "playAction", "items": [
                             {"contentDescriptor": self.song["contentDescriptor"]}]})
        album = page("album", "123", ALBUM, "track-list - 123", [self.song])
        album.schema = {"@type": "MusicAlbum", "url": ALBUM, "name": "Collection"}
        self.catalog._page.side_effect = None
        self.catalog._page.return_value = album

        def match():
            return _release_credit(self.catalog, "123", self.artist, self.tracks[0], self.tracks, [])

        self.assertEqual(match().artist_id, "456")
        row = album.rows("track-list - 123")[0]
        row["isDisabled"] = True
        self.assertIsNone(match())
        row["isDisabled"] = False
        row["trackNumber"] = 2
        self.assertIsNone(match())
        row["trackNumber"] = 1
        row["title"] = "First (Remix)"
        self.assertIsNone(match())
        row["title"] = "First"
        album.schema["name"] = "Translation"
        self.assertIsNone(match())
        self.tracks.append(Track(title="Third", disc=1, number=3, duration=183))
        album.rows("track-list - 123").extend([
            {"discNumber": 1, "trackNumber": n, "duration": (180 + n) * 1000}
            for n in (2, 3)])
        self.assertEqual(match().artist_id, "456")
        row["playAction"]["items"] = []
        self.assertIsNone(match())

    def test_feature_and_soundtrack_suffixes_do_not_collapse_editions(self) -> None:
        self.assertTrue(_same_title("It's You", "It′s You"))
        self.assertTrue(_same_title("Song", "Song (feat. Singer)"))
        self.assertTrue(_same_title("Song [feat. Guest]", "Song"))
        self.assertTrue(_same_title("Song", "Song (from the series Example)"))
        for other in ("Song (feat. Guest) [Live]", "Song (Acoustic Version)", "Song (Remix)"):
            self.assertFalse(_same_title("Song", other))
        self.assertFalse(_same_title("Song (feat. Guest)", "Song (feat. Other)"))

    def test_translated_soundtrack_needs_full_sequence_sufficient_titles_and_unique_host(self) -> None:
        self.album.name = "Story: The Beginning"
        guest = Artist(id=uuid4(), name="Guest")
        header = {"contentDescriptor": descriptor("artist", "789", ARTIST.replace("456", "789"))}
        guest_link = {"title": guest.name, "segue": {"destination": header}}
        tracks = [Track(title=f"Song {n}", disc=1, number=n, duration=180+n, path="",
                        album=self.album, artist=self.artist) for n in range(1, 9)]
        rows = [{"discNumber": 1, "trackNumber": n, "duration": (180+n) * 1000, "title": f"Song {n}"}
                for n in range(1, 9)]
        rows[0].update(self.song, title="Translated", subtitleLinks=[self.credit, guest_link],
                       playAction={"$kind": "playAction", "items": [
                           {"contentDescriptor": self.song["contentDescriptor"]}]})
        album = page("album", "123", ALBUM, "track-list - 123", rows)
        album.schema = {"@type": "MusicAlbum", "url": ALBUM, "name": "Story (Original Soundtrack)"}
        search = page("search", "Story", "https://music.apple.com/cn/search?term=Story",
                      "square-section - album", [{**self.row, "title": album.schema["name"], "trackCount": 8}])
        self.catalog._page.side_effect = lambda k, i: album if k == "album" else search if i == "Story" else None
        self.assertEqual(list(_release_ids(self.catalog, tracks[0], 8)), ["123"])

        def match():
            return _release_credit(self.catalog, "123", guest, tracks[0], tracks, [])

        self.assertEqual(match().artist_id, "789")
        rows = album.rows("track-list - 123")
        rows[7]["duration"] += 3000
        self.assertIsNone(match())
        rows[7]["duration"] -= 3000
        rows[0]["title"] = "Translated (Live)"
        self.assertIsNone(match())
        rows[0]["title"] = "Translated"
        rows[1]["title"] = rows[2]["title"] = "Unrelated"
        self.assertIsNone(match())
        rows[1]["title"] = "Song 2"
        with patch("supysonic.artist_recordings._host_names", return_value={"singer"}):
            rows[0]["subtitleLinks"][0]["title"] = "译名"
            self.assertIsNone(match())
        with patch("supysonic.artist_recordings._host_names", side_effect=[{"singer"}, set()]):
            self.assertEqual(match().artist_id, "789")
        rows[0]["subtitleLinks"][0]["title"] = "Singer"
        rows[0]["subtitleLinks"][1]["title"] = "嘉宾"
        with patch("supysonic.artist_recordings._host_names", return_value={"guest"}):
            self.assertEqual(match().artist_id, "789")
        with patch("supysonic.artist_recordings._host_names", return_value={"other"}):
            self.assertIsNone(match())
        rows[0]["subtitleLinks"][1]["title"] = "Guest"
        rows.pop()
        self.assertIsNone(match())

    def test_album_search_uses_title_links_and_limits_translated_candidates(self) -> None:
        direct = {**self.row, "titleLinks": [{"title": "Collection"}]}
        localized = {"contentDescriptor": descriptor("album", "999", ALBUM.replace("123", "999")),
                     "titleLinks": [{"title": "Translated title"}], "trackCount": 10}
        search = page("search", "Collection", "https://music.apple.com/cn/search?term=Collection",
                      "square-section - album", [localized, direct])
        self.catalog._page.side_effect = None
        self.catalog._page.return_value = search
        self.assertEqual(list(_release_ids(self.catalog, self.tracks[0], 10)), ["123", "999"])
        self.assertEqual(list(_release_ids(self.catalog, self.tracks[0], 2)), ["123"])

    @patch("supysonic.artist_recordings._profiles")
    def test_conflicting_artist_ids_or_negative_name_check_block_portrait(self, profiles):
        profiles.return_value = {"456": (Mock(), self.tracks[0]), "789": (Mock(), self.tracks[1])}
        check = Mock(return_value=False)
        self.assertIsNone(match_artist_recordings(self.catalog, self.artist, self.tracks, {}, check))
        check.assert_not_called()
        self.artist.name = "歌手"
        credit = Mock(artist_id="456")
        credit.name = "Singer"
        profiles.return_value = {"456": (credit, self.tracks[0])}
        self.assertIsNone(match_artist_recordings(self.catalog, self.artist, self.tracks, {}, check))
        check.assert_called_once()
        self.assertEqual(check.call_args.args[0]["names"], ["歌手", "Singer"])

    @patch("supysonic.artist_recordings._LOOKUP")
    def test_regional_credits_require_the_whole_release_and_matching_artist(self, lookup):
        self.addCleanup(_itunes_release.cache_clear)
        _itunes_release.cache_clear()
        self.tracks.append(Track(title="Third", artist=self.artist, album=self.album,
                                 disc=2, number=1, duration=183, path=""))
        url = ALBUM.replace("/cn/", "/us/")
        header = {"wrapperType": "collection", "collectionId": 123, "collectionName": "Collection",
                  "trackCount": 3, "artistName": "Various Artists", "collectionViewUrl": url}
        songs = [dict(wrapperType="track", kind="song", trackId=1000+i, artistName="Singer",
                      artistId=456, trackName=t.title, trackTimeMillis=t.duration*1000,
                      collectionId=123, collectionViewUrl=url, discNumber=t.disc, trackNumber=t.number)
                 for i, t in enumerate(self.tracks, 1)]
        lookup.storefront = "us"
        lookup.search_albums.return_value = [header]
        lookup.request.return_value = {"123": [header, *songs]}

        def match():
            return _itunes_credit(self.catalog, self.artist, self.tracks[0], self.tracks, [])

        self.assertEqual(match().artist_id, "456")
        self.tracks[2].duration += 5
        self.assertIsNone(match())
        self.tracks[2].duration -= 5
        with patch("supysonic.artist_recordings._song_id", return_value="9999"):
            self.assertIsNone(match())
        self.tracks[0].artist = Artist(id=uuid4(), name="Host")
        self.assertIsNone(match())
        lookup.search_albums.assert_called_once()
        lookup.request.assert_called_once()
        _itunes_release.cache_clear()
        lookup.search_albums.return_value = [header, {**header, "collectionId": 777}]
        self.assertIsNone(_itunes_release("Collection", 3, 1))
        lookup.request.assert_called_once()

    @patch.object(Album, "tracks", MagicMock())
    @patch("supysonic.artist_recordings._release_ids", return_value=["123", "124"])
    @patch("supysonic.artist_recordings._release_credit")
    @patch("supysonic.artist_recordings._profiles")
    def test_same_chart_recording_requires_one_release_credit(self, profiles, credit, releases):
        first, second = CatalogArtist("456", "Singer"), CatalogArtist("789", "Singer")
        profiles.return_value = {c.artist_id: (c, self.tracks[0]) for c in (first, second)}
        def match():
            return match_artist_recordings(self.catalog, self.artist, self.tracks, {}, Mock(), extended=True)
        credit.side_effect = [first, first]
        self.assertEqual(match().url, ARTIST)
        credit.side_effect = [first, second]
        self.assertIsNone(match())
        credit.side_effect = [CatalogArtist("999", "Singer"), None]
        self.assertIsNone(match())

    @patch.object(Album, "tracks", MagicMock())
    @patch("supysonic.artist_recordings._release_ids", return_value=[])
    @patch("supysonic.artist_recordings._itunes_credit", return_value=None)
    @patch("supysonic.artist_recordings._indexed_credit")
    @patch("supysonic.artist_recordings._candidates")
    def test_common_name_requires_focused_result_and_recording(self, candidates, indexed, *_):
        candidates.return_value = {str(i): CatalogArtist(str(i), "Singer") for i in range(456, 462)}
        focused = page("search", "Singer first", "https://music.apple.com/cn/search?term=Singer+first",
                       "bubble-section - artist", [self.header])
        original = self.catalog._page.side_effect
        self.catalog._page.side_effect = lambda k, i: focused if k == "search" else original(k, i)
        def match():
            return match_artist_recordings(self.catalog, self.artist, self.tracks, {}, Mock(), extended=True)
        indexed.return_value = None
        self.assertIsNone(match())
        self.assertEqual(indexed.call_args.args[2].artist_id, "456")
        indexed.return_value = self.tracks[0]
        self.assertEqual(match().url, ARTIST)

    @patch("supysonic.artist_recordings._indexed_recordings")
    def test_host_alias_needs_distinct_songs_and_releases_on_the_same_id(self, lookup):
        _host_names.cache_clear()
        self.addCleanup(_host_names.cache_clear)
        rows = [dict(artist_id="123", artist="Kelly Chen", track_id=str(i), album_id="10") for i in range(3)]
        lookup.return_value = "陳慧琳", rows
        self.assertFalse(_host_names("123", 1))
        rows[2].update(album_id="20", artist_id="999")
        self.assertFalse(_host_names("123", 2))
        rows[2].update(artist_id="123", artist="Kelly Chen & Guest")
        self.assertFalse(_host_names("123", 3))
        rows[2]["artist"] = "Kelly Chen"
        self.assertEqual(_host_names("123", 4), {"kelly chen"})

    @patch("supysonic.artist_recordings._LOOKUP")
    def test_missing_feature_page_needs_same_ids_duration_title_and_host(self, lookup):
        lookup.storefront = "us"
        title = "First (feat. Guest)"
        row = dict(kind="song", artistId=789, artistName="Singer", trackId=1001, trackName=title,
                   collectionId=123, collectionName="Collection", trackTimeMillis=181800, trackCount=2,
                   collectionViewUrl=ALBUM.replace("/cn/", "/us/") + "?i=1001")
        def match(**changes):
            lookup._results.return_value = [dict(row, **changes)]
            return _regional_feature(self.tracks[0], CatalogArtist("456", "Guest"), ("1001", "123"), title)
        self.assertTrue(match())
        for changes in (dict(artistId=456), dict(artistName="Other"), dict(trackId=999),
                        dict(collectionId=777), dict(trackName="First"), dict(trackTimeMillis=190000)):
            self.assertFalse(match(**changes))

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
