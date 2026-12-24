import json
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from supysonic import artist_charts as charts
from supysonic.album_discovery_catalog import AppleMusicCatalog, CatalogError
from supysonic.album_discovery_public_catalog import PublicAppleMusicCatalog, _parse_page
from supysonic.db import Album, Artist, ArtistChart, Folder, Track, TrackArtist, User, User_Play_Activity, now
from supysonic.db import execute_sql_resource_script
from supysonic.recommendation_feedback import set_recommendation_feedback
from ..testbase import TestBase


class ArtistRecommendationTest(TestBase):
    __with_api__ = True

    def setUp(self):
        super().setUp()
        self.alice = User.get(User.name == "alice")
        self.root = Folder.create(root=True, name="Root", path="/music")
        self.artist = Artist.create(name="甲")
        self.album = Album.create(name="First", artist=self.artist)
        self.other = Artist.create(name="乙")
        self.number = 0
        self.charts = Mock(return_value=({}, False))
        mock = patch("supysonic.api.browse.artist_charts", self.charts)
        mock.start()
        self.addCleanup(mock.stop)

    def track(self, title, artist=None):
        self.number += 1
        return Track.create(title=title, disc=1, number=self.number, album=self.album,
                            duration=180, bitrate=320, genre="rock", artist=artist or self.artist,
                            path=f"/music/{self.number}.flac", last_modification=1,
                            root_folder=self.root, folder=self.root)

    def request(self, user="alice", **params):
        response = self.client.get("/rest/getArtistRecommendations.view", query_string={
            "u": user, "p": "Alic3" if user == "alice" else "B0b", "c": "tests",
            "f": "json", "id": str(self.artist.id), **params,
        })
        return response.get_json()["subsonic-response"]

    def songs(self, **params):
        result = self.request(**params)["artistRecommendations"]
        songs = result.get("song", [])
        self.assertEqual(result["songCount"], len(songs))
        return songs

    def test_only_credited_tracks_and_canonical_aliases_not_the_whole_album(self):
        alias = Artist.create(name="A", real_artist=self.artist)
        original = self.track("我的歌", alias)
        self.track("我的歌 (Live)")
        self.track("我的歌 (2024 Remastered)")
        self.track("别人的歌", self.other)
        duet = self.track("合唱", self.other)
        TrackArtist.create(track_id=duet, artist_id=self.artist, position=2)
        self.charts.return_value = ({"essentials": {str(original.id): 1}}, True)
        result = self.request(id=str(alias.id))["artistRecommendations"]
        self.assertTrue(result["refreshing"])
        self.assertEqual([r["id"] for r in result["song"]], [str(original.id), str(duet.id)])
        self.assertEqual(result["song"][0]["recommendReason"], "经典代表作")

    def test_negative_feedback_and_history_are_per_user(self):
        hidden = self.track("不要")
        self.track("不要 (现场版)")
        self.track("新歌")
        old = self.track("旧歌")
        set_recommendation_feedback(self.alice, str(hidden.id), "dislike")
        User_Play_Activity.create(user=self.alice, track=old, time=now() - timedelta(days=75))
        alice = self.songs()
        self.assertEqual({song["title"] for song in alice}, {"新歌", "旧歌"})
        self.assertFalse(any(song["title"] == "旧歌" and song["recommendReason"] == "尚未听过"
                             for song in alice))
        self.assertEqual(len(self.songs(user="bob")), 3)

    def test_daily_stability_batch_rotation_and_count(self):
        for index in range(40):
            self.track("Song " + str(index))
        first = self.songs(count=12)
        self.assertEqual(len(first), 12)
        self.assertEqual(first, self.songs(count=12))
        second = self.songs(count=12, batch=1)
        self.assertTrue({s["id"] for s in first}.isdisjoint(s["id"] for s in second))
        self.assertEqual(len({s["id"] for s in self.songs(count=12, batch=3)}), 12)
        self.assertEqual(len({s["id"] for s in self.songs(count=30) + self.songs(count=30, batch=1)}), 40)
        self.assertEqual(len(self.songs()), 30)

    def test_empty_and_invalid_requests_do_not_refresh_charts(self):
        self.assertEqual(self.songs(), [])
        for params in ({"batch": -1}, {"count": "bad"}, {"count": 101}):
            self.assertEqual(self.request(**params)["status"], "failed")
        self.charts.assert_not_called()

    def test_cold_endpoint_serves_local_then_blends_cached_sources_without_account_leakage(self):
        first = self.track("Cold")
        other = self.track("Hot")
        self.track("Both")
        self.charts.side_effect = charts.artist_charts
        self.client.application.config["LASTFM"] = {"api_key": "test", "secret": "test"}
        task = Mock()
        task.get_task_result.return_value = None
        def public_hits(catalog, identifier, name, source):
            return ([charts.Hit("Cold"), charts.Hit("Both")] if source == "essentials"
                    else [charts.Hit("Hot"), charts.Hit("Both")])
        with patch.object(charts, "get_task_manager", return_value=task), \
                patch.object(charts, "_resolve_artist", return_value="123"), \
                patch.object(charts, "load_album_discovery_apple_token", return_value=None), \
                patch.object(charts, "_public_hits", side_effect=public_hits), \
                patch.object(charts.LastFm, "get_top_tracks", return_value={
                    "toptracks": {"track": [{"name": "Hot"}, {"name": "Both"}]}
                }):
            cold = self.request()["artistRecommendations"]
            self.assertEqual(cold["songCount"], 3)
            self.assertTrue(cold["refreshing"])
            _, func, *args = task.submit_task.call_args.args
            func(*args)
            self.assertEqual(self.songs(count=1)[0]["title"], "Both")
            set_recommendation_feedback(self.alice, str(first.id), "dislike")
            set_recommendation_feedback(self.alice, str(other.id), "dislike")
            self.assertEqual(len(self.songs()), 1)
            self.assertEqual(len(self.songs(user="bob")), 3)
            task.submit_task.assert_called_once()

    def test_charts_come_first_without_recent_play_penalty_or_live_flooding(self):
        classics, popular = {}, {}
        albums = [Album.create(name=f"Record {i}", artist=self.artist) for i in range(14)]
        for i in range(48):
            song = self.track(f"Track {i}")
            song.album = albums[i % len(albums)]
            song.save()
            if i < 12:
                classics[str(song.id)] = 1 / (i + 1)
            elif i < 20:
                popular[str(song.id)] = 1 / (i - 11)
            if i == 12:
                for _ in range(2):
                    User_Play_Activity.create(user=self.alice, track=song, time=now())
            if 20 <= i < 30:
                User_Play_Activity.create(user=self.alice, track=song, time=now() - timedelta(days=60))
        for i in range(18):
            self.track(f"Other {i} (Live)")
        self.track("Unity (Interlude)")
        self.charts.return_value = ({"essentials": classics, "apple": popular}, False)
        songs = self.songs()
        self.assertEqual(len(songs), 30)
        self.assertEqual([s["recommendReason"] for s in songs[:20]],
                         ["热门歌曲"] * 8 + ["经典代表作"] * 12)
        self.assertEqual(songs[0]["title"], "Track 12")
        self.assertNotIn("符合你的口味", [s["recommendReason"] for s in songs])
        self.assertFalse(any("Interlude" in s["title"] for s in songs))
        self.assertLessEqual(sum("(Live)" in s["title"] for s in songs), 2)
        self.assertEqual(self.songs(user="bob")[0]["title"], "Track 12")

    def test_overlapping_charts_reserve_top_songs_and_keep_the_same_artist_in_both_sections(self):
        songs = []
        for i in range(30):
            song = self.track(f"Song {i}")
            song.album = Album.create(name=f"Album {i}", artist=self.artist)
            song.save()
            songs.append(song)
        self.charts.return_value = ({
            "essentials": {str(t.id): 1 / (1 + i) for i, t in enumerate(songs[:20])},
            "apple": {str(t.id): 1 / (1 + i) for i, t in enumerate(songs[:12])},
        }, False)
        User_Play_Activity.create(user=self.alice, track=songs[0], time=now())
        result = self.songs()
        self.assertEqual([s["title"] for s in result[:8]], [s.title for s in songs[:8]])
        self.assertEqual([s["recommendReason"] for s in result[:20]],
                         ["热门歌曲"] * 8 + ["经典代表作"] * 12)
        self.assertEqual(len({s["id"] for s in result}), 30)

    def test_chart_migration_preserves_artist_and_previous_refresh(self):
        ArtistChart.drop_table()
        migration = "schema/migration/sqlite/20261225.sql"
        execute_sql_resource_script(migration)
        ArtistChart.create(artist=self.artist, artist_name=self.artist.name, next_refresh=12345)
        execute_sql_resource_script(migration)
        self.assertEqual(ArtistChart.get_by_id(self.artist.id).next_refresh, 12345)
        self.assertEqual(Artist.get_by_id(self.artist.id).name, "甲")

    def test_live_only_albums_respect_limit_on_every_batch(self):
        concert = Album.create(name="2010 Duo演唱會", artist=self.artist)
        for i in range(9):
            track = self.track(f"演出 {i}")
            track.album = concert
            track.save()
        for title in ("甲曲 (Live)", "乙曲（現場版）", "丙曲 (Live at Wembley)"):
            self.track(title)
        self.assertFalse(charts.is_live_recording("song", "live for today"))
        self.assertTrue(charts.is_live_recording("song", "fear and dreams (live)"))
        self.assertEqual(len(self.songs()), 2)
        self.assertEqual(len(self.songs(batch=1)), 2)
        self.assertTrue({s["id"] for s in self.songs()}.isdisjoint(
            {s["id"] for s in self.songs(batch=1)}))
        self.assertLessEqual(len(self.songs(batch=2147483647)), 2)

    def test_prewarm_prioritizes_credited_artists_and_rematches_new_tracks_without_fetch(self):
        alias = Artist.create(name="A", real_artist=self.artist)
        first = self.track("First", alias)
        first.play_count = 55
        first.save()
        collaborator = Artist.create(name="丙")
        TrackArtist.create(track_id=first, artist_id=collaborator, position=2)
        self.track("Another", self.other)
        app = self.client.application
        with patch.object(charts, "_resolve_artist", return_value="123") as resolve, \
                patch.object(charts, "load_album_discovery_apple_token", return_value=None), \
                patch.object(charts, "_public_hits",
                             return_value=[charts.Hit("First"), charts.Hit("Added")]) as read:
            self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "updated")
            # Only the alias and its collaborator have play history.
            self.assertIn(resolve.call_args.args[1], {"甲", "丙"})
            for _ in range(2):
                self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "updated")
            self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "idle")
            self.assertCountEqual([c.args[1] for c in resolve.call_args_list], ["甲", "乙", "丙"])
            self.assertEqual(read.call_count, 6)
            added = self.track("Added")
            self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "updated")
            self.assertEqual(read.call_count, 6)
            self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "idle")
            with patch.object(charts, "get_task_manager") as tasks:
                scores, pending = charts.artist_charts(Mock(), app.config, self.artist,
                                                        sorted([first, added], key=lambda t: t.id))
                self.assertFalse(pending)
                self.assertIn(str(added.id), scores["apple"])
                tasks.assert_not_called()
            self.assertEqual(ArtistChart.select().count(), 3)
            self.assertEqual(ArtistChart.get_by_id(self.artist.id).track_count, 2)

    def test_daemon_and_web_share_claim_and_pro_denial_cooldown(self):
        self.track("A")
        self.track("B", self.other)
        app = self.client.application
        app.config["LASTFM"] = {"api_key": "test", "secret": "test"}
        def fetch(catalog, identifier, name, source):
            artist = Artist.get(Artist.name == name)
            self.assertEqual(charts._refresh(artist, [], app.config, {}), "busy")
            return [charts.Hit("A")]

        with patch.object(charts, "_resolve_artist", return_value="123"), \
                patch.object(charts, "load_album_discovery_apple_token", return_value=None), \
                patch.object(charts, "_public_hits", side_effect=fetch), \
                patch.object(charts.LastFm, "get_top_tracks", return_value={"error": 33}) as lastfm:
            for _ in range(2):
                self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "updated")
            self.assertEqual(lastfm.call_count, 1)
            self.assertEqual(charts.prewarm_artist_chart(app.config)["status"], "idle")
            self.assertTrue(all(row.lease_until == 0 for row in ArtistChart.select()))

    def test_daemon_expiry_retries_preserve_previous_chart_and_recover_abandoned_claim(self):
        track = self.track("A")
        config = SimpleNamespace(ALBUM_DISCOVERY={}, LASTFM={})
        with patch.object(charts, "_resolve_artist", return_value="123"), \
                patch.object(charts, "_public_hits", return_value=[charts.Hit("A")]) as read, \
                patch.object(charts, "time") as clock:
            clock.time.return_value = 10000000
            ArtistChart.create(artist=self.artist, lease_until=10000001)
            self.assertEqual(charts.prewarm_artist_chart(config)["status"], "idle")
            clock.time.return_value += 5
            self.assertEqual(charts.prewarm_artist_chart(config)["status"], "updated")
            self.assertEqual(read.call_count, 2)
            clock.time.return_value += 7 * 86400
            read.side_effect = CatalogError("unavailable")
            charts.prewarm_artist_chart(config)
            self.assertEqual(read.call_count, 3)
            self.assertEqual(read.call_args.args[-1], "apple")
            self.assertEqual(charts.prewarm_artist_chart(config)["status"], "idle")
            row = ArtistChart.get_by_id(self.artist.id)
            self.assertEqual(json.loads(row.payload)["apple"]["scores"], {str(track.id): 1})
            self.assertEqual(row.next_refresh, clock.time.return_value + 3600)

    def test_upgrade_rechecks_fresh_legacy_scores_and_keeps_them_if_offline(self):
        track = self.track("浮誇")
        track.album.name = "U87"
        app = self.client.application
        key = "artist-charts-cn-" + self.artist.id.hex
        previous = {"apple": {"old": 0.5}}
        task = Mock()
        task.get_task_result.return_value = None
        with patch.object(charts, "get_task_manager", return_value=task), \
                patch.object(charts, "_resolve_artist", return_value="123"), \
                patch.object(charts, "load_album_discovery_apple_token", return_value=None), \
                patch.object(charts, "_public_hits", side_effect=CatalogError("offline")) as read, \
                patch.object(charts, "time") as clock:
            clock.time.return_value = 10000000
            app.cache.set(key, json.dumps({"apple": {
                "scores": previous["apple"], "saved": 9999999, "attempt": 9999999,
            }}).encode())

            def fetch():
                return charts.artist_charts(app.cache, app.config, self.artist, [track])

            def finish():
                _, func, *args = task.submit_task.call_args.args
                func(*args)

            self.assertEqual(fetch(), (previous, True))
            finish()
            scores, pending = fetch()
            self.assertFalse(pending)
            self.assertEqual(scores["apple"], previous["apple"])
            self.assertEqual(read.call_count, 2)
            clock.time.return_value += 3601
            read.side_effect = None
            read.return_value = [charts.Hit("浮夸", 177520, "U 87")]
            self.assertTrue(fetch()[1])
            finish()
            scores, pending = fetch()
            self.assertFalse(pending)
            self.assertEqual(scores["apple"], {str(track.id): 1})
            self.assertEqual(scores["essentials"], scores["apple"])
            self.assertEqual(task.submit_task.call_count, 2)

    def test_shared_cache_expiry_retry_and_stale_fallback(self):
        track = self.track("曲目")
        app = self.client.application
        task = Mock()
        task.get_task_result.return_value = None
        with patch.object(charts, "get_task_manager", return_value=task), \
                patch.object(charts, "_resolve_artist", return_value="123"), \
                patch.object(charts, "load_album_discovery_apple_token", return_value=None), \
                patch.object(charts, "_public_hits", return_value=[charts.Hit(track.title)]) as read, \
                patch.object(charts, "time") as clock:
            clock.time.return_value = 10000000
            def fetch():
                return charts.artist_charts(app.cache, app.config, self.artist, [track])

            def finish():
                _, func, *args = task.submit_task.call_args.args
                func(*args)

            self.assertEqual(fetch(), ({}, True))
            task.get_task_result.return_value = {"status": "pending"}
            self.assertTrue(fetch()[1])
            task.submit_task.assert_called_once()
            finish()
            task.get_task_result.return_value = None
            previous, pending = fetch()
            self.assertFalse(pending)
            self.assertEqual(previous["apple"][str(track.id)], 1)
            clock.time.return_value += 8 * 86400
            read.side_effect = CatalogError("offline")
            self.assertEqual(fetch(), (previous, True))
            finish()
            self.assertEqual(fetch(), (previous, False))
            self.assertEqual(read.call_count, 3)
            clock.time.return_value += 23 * 86400
            self.assertTrue(fetch()[1])
            finish()
            self.assertEqual(read.call_count, 5)


class ChartMetadataTest(unittest.TestCase):
    def test_album_formatting_within_three_seconds_recovers_studio_recordings(self):
        for title, seconds, name, millis in (
            ("葡萄成熟時", 280, "葡萄成熟时", 277040),
            ("浮誇", 286, "浮夸", 283520),
            ("夕陽無限好", 246, "夕阳无限好", 244250),
        ):
            with self.subTest(title=title):
                track = SimpleNamespace(id=1, title=title, duration=seconds,
                                        album=SimpleNamespace(name="U87"))
                hit = charts.Hit(name, millis, "Ｕ　87")
                self.assertEqual(charts._match([hit], [track], {}), {"1": 1.0})

    def test_text_match_keeps_version_and_duration_boundaries(self):
        def match(title, album, millis, chart_album="U 87"):
            track = SimpleNamespace(id=1, title=title, duration=280,
                                    album=SimpleNamespace(name=album))
            return charts._match([charts.Hit("葡萄成熟时", millis, chart_album)], [track], {})

        self.assertTrue(match("葡萄成熟時", "U87", 277000))
        self.assertFalse(match("葡萄成熟時", "U87", 276999))
        self.assertFalse(match("葡萄成熟時", "U87", 0))
        self.assertFalse(match("葡萄成熟時", "其他专辑", 277040))
        self.assertTrue(match("葡萄成熟時", "精选", 279000))
        self.assertTrue(match("葡萄成熟時", "What's Going On...?", 277040, "What’s Going On...?"))
        self.assertFalse(match("葡萄成熟時", "!", 277040, "?"))
        self.assertFalse(match("葡 萄成熟時", "U87", 280000))
        for suffix in (" (Live)", " (現場)", " (翻唱版)", " (Remix)", " (伴奏)", " (Remastered 2019)"):
            with self.subTest(suffix=suffix):
                self.assertFalse(match("葡萄成熟時" + suffix, "U87", 280000))
                self.assertFalse(match("葡萄成熟時", "U87" + suffix, 280000))
        self.assertFalse(match("葡萄成熟時", "2010 Duo演唱會", 280000))
        self.assertFalse(match("葡萄成熟時", "U87", 280000, "U 87 (Live)"))
        self.assertTrue(match("葡萄成熟時", "Live for Today", 280000, "精选"))

    def test_conflicting_isrc_cannot_fall_back_to_song_id_or_text(self):
        track = SimpleNamespace(id=1, title="歌", duration=180, album=SimpleNamespace(name="U87"))
        hit = charts.Hit("歌", 180000, "U 87", "42", "USABC2600001")
        self.assertFalse(charts._match([hit], [track], {1: ("42", "USABC2600002")}))

    def test_recording_identity_over_title_and_chinese_variants(self):
        tracks = [SimpleNamespace(id=i, title="听见", duration=180, path=str(i),
                                  album=SimpleNamespace(name="First")) for i in range(4)]
        tracks[3].duration = 200
        hits = [charts.Hit("Different", isrc="USABC2600001"),
                charts.Hit("聽見", 180000, "First", "20", "USABC2600002")]
        result = charts._match(hits, tracks, {
            0: (None, "USABC2600001"), 1: (None, None),
            2: (None, "USABC2600003"), 3: (None, None),
        })
        self.assertEqual(set(result), {"0", "1"})
        self.assertGreater(result["0"], result["1"])

    def test_apple_api_only_accepts_artist_editorial_playlist_and_song_resources(self):
        catalog = AppleMusicCatalog("test")
        def playlist(identifier, kind, name):
            return {"id": identifier, "attributes": {"playlistType": kind, "name": name}}
        songs = {"data": [
            {"id": "123", "type": "songs", "attributes": {"name": "Song", "isrc": "USABC2600001"}},
            {"id": "456", "type": "music-videos", "attributes": {"name": "Video"}},
        ]}
        catalog._get = Mock(side_effect=[{"data": [
            playlist("pl.user", "user-shared", "Artist Essentials"),
            playlist("pl.other", "editorial", "Other Essentials"),
            playlist("pl.right", "editorial", "Artist Essentials"),
        ]}, songs, songs])
        hits = charts._api_hits(catalog, "10", "Artist", "essentials")
        self.assertEqual(hits, [charts.Hit("Song", song_id="123", isrc="USABC2600001")])
        self.assertEqual(catalog._get.call_args.args[0], "/v1/catalog/cn/playlists/pl.right/tracks")
        self.assertEqual(charts._api_hits(catalog, "10", "Artist", "apple"), hits)

    def test_public_artist_and_verified_playlist_without_developer_token(self):
        url = "https://music.apple.com/cn/playlist/artist/pl.test"
        song = {"contentDescriptor": {"kind": "song", "identifiers": {"storeAdamID": "111"},
                "url": "https://music.apple.com/cn/album/test/22?i=111"},
                "title": "Song", "duration": 180000}
        def page(kind, identifier, canonical, sections):
            content = {"canonicalURL": canonical, "sections": sections}
            payload = json.dumps({"data": [{"data": content}]})
            return _parse_page('<script type="application/json" id="serialized-server-data">'
                               + payload + '</script>', kind, identifier)
        artist = page("artist", "10", "https://music.apple.com/cn/artist/10", [
            {"id": "a.TopSongs-ArtistFeaturedContentAndTracks", "items": [{"tracks": [song]}]},
            {"id": "a.ArtistPlaylists-Square", "items": [
                {"titleLinks": [{"title": "甲代表作"}], "contentDescriptor": {"url": url}}]},
        ])
        playlist = page("playlist", "pl.test", url, [
            {"id": "playlist-detail-header-section - pl.test", "items": [
                {"title": "甲代表作", "subtitleLinks": [{"title": "Apple Music 国语流行"}]}]},
            {"id": "track-list - pl.test", "items": [song, {**song, "isDisabled": True}]},
        ])
        catalog = PublicAppleMusicCatalog()
        catalog._pages.update({("artist", "10"): artist, ("playlist", "pl.test"): playlist})
        for source in ("apple", "essentials"):
            hits = charts._public_hits(catalog, "10", "甲", source)
            self.assertEqual(hits, [charts.Hit("Song", 180000, song_id="111")])

    def test_namesakes_need_unique_credits_and_two_verified_recordings(self):
        def resource(kind, identifier):
            return {"contentDescriptor": {"kind": kind, "identifiers": {"storeAdamID": identifier},
                    "url": f"https://music.apple.com/cn/{kind}/{identifier}"}}

        def song(title, song_id, artist_id):
            link = {"title": "甲", "segue": {"destination": resource("artist", artist_id)}}
            return {**resource("song", song_id), "title": title, "subtitleLinks": [link]}

        catalog = PublicAppleMusicCatalog()
        page = Mock()
        catalog._page = Mock(return_value=page)
        rows = [song("一", "21", "2"), song("二", "22", "2")]
        page.rows.return_value = rows
        tracks = [SimpleNamespace(title=t, duration=180, album=SimpleNamespace(name="专辑"))
                  for t in ("一", "二")]
        hits = [charts.Hit(t.title, 181000, "專輯") for t in tracks]
        with patch.object(charts.requests, "get") as get, patch.object(charts, "_public_hits") as top:
            response = get.return_value.__enter__.return_value
            response.status_code = 200
            response.json.return_value = {"results": [
                {"artistId": i, "artistName": "甲"} for i in (1, 2)
            ]}
            top.return_value = hits
            self.assertEqual(charts._resolve_artist(catalog, "甲", tracks), "2")
            catalog._page.assert_called_once_with("search", "甲")
            top.assert_called_once_with(catalog, "2", "甲", "apple")
            for second in (hits[0], charts.Hit("二", 180000, "其他专辑"),
                           charts.Hit("二", 183001, "专辑"), charts.Hit("二", 0, "专辑")):
                top.return_value = [hits[0], second]
                with self.assertRaises(CatalogError):
                    charts._resolve_artist(catalog, "甲", tracks)
            top.return_value = hits
            for ambiguous in (rows + [song("一", "31", "1")], rows[:1] * 2,
                              [song("一", "21", "3"), song("二", "22", "3")]):
                page.rows.return_value = ambiguous
                with self.assertRaises(CatalogError):
                    charts._resolve_artist(catalog, "甲", tracks)

    def test_lastfm_order_and_ambiguous_apple_names(self):
        client = Mock()
        client.get_top_tracks.return_value = {"toptracks": {"track": [
            {"name": "一"}, {"name": "二", "artist": {"name": "乙"}}, {"name": "三"},
        ]}}
        self.assertEqual([hit.title for hit in charts._lastfm_hits(client, "甲")], ["一", "三"])
        client._get.return_value = {"results": {"artists": {"data": [
            {"id": identifier, "attributes": {"name": "甲"}} for identifier in ("1", "2")
        ]}}}
        with self.assertRaises(CatalogError):
            charts._resolve_artist(client, "甲")
