import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from typing import List, Optional, Tuple
from unittest.mock import patch

from peewee import IntegrityError

from supysonic.album_discovery_catalog import CatalogAlbum, CatalogTrack
from supysonic.album_discovery_daily import album_discovery_metrics
from supysonic.album_discovery_oracle import DeliveryManifest
from supysonic.db import (
    Album,
    AlbumDiscoveryOrder,
    AlbumDiscoveryPlacement,
    AlbumDiscoveryRelease,
    AlbumDiscoverySelection,
    Artist,
    Folder,
    Playlist,
    StarredTrack,
    Track,
    User,
    User_Play_Activity,
    connection_scope,
)
from supysonic.recommend import (
    RECOMMENDED_PLAYLIST_COMMENT,
    _save_new_recommended_playlist,
    buildRecommendationReasonMap,
    create_recommend_playlist,
    getRecommendedPlaylistForDay,
    getRecommendPlaylistName,
)
from supysonic.recommendation_feedback import set_recommendation_feedback

from ..testbase import TestBase


class AlbumDiscoveryDailyTestCase(TestBase):
    __with_api__ = True
    LIBRARY = "main"
    FIRST_DAY = "2026-11-27"
    READY_AT = datetime(2026, 11, 26, 20)

    def setUp(self) -> None:
        super().setUp()
        self.user = User.get(User.name == "alice")
        self.other = User.get(User.name == "bob")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Folder.create(root=True, name="Root", path=str(Path(directory.name).resolve()))
        self.number = 0
        self.clock = patch(
            "supysonic.album_discovery_daily.database_now",
            return_value=self.READY_AT + timedelta(days=3),
        )
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def _album(self, artist_name: str, title: str) -> Album:
        return Album.create(name=title, artist=Artist.create(name=artist_name))

    def _track(
        self, title: str, album: Optional[Album] = None, number: int = 1,
        duration: int = 180, path: Optional[Path] = None,
    ) -> Track:
        self.number += 1
        album = album or self._album(f"Artist {self.number}", f"Album {self.number}")
        if path is None:
            path = Path(self.root.path) / album.artist.name / album.name / f"{self.number}.flac"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(title.encode("utf-8"))
        return Track.create(
            title=title,
            disc=1,
            number=number,
            duration=duration,
            artist=album.artist,
            album=album,
            path=str(path),
            bitrate=320,
            last_modification=1,
            root_folder=self.root,
            folder=self.root,
        )

    def _store_ready_selection(
        self,
        album_id: str,
        track: Track,
        *,
        priority: int = 0,
        album_tracks: Optional[List[Track]] = None,
        ready_at: Optional[datetime] = READY_AT,
        seed_titles: Tuple[str, ...] = (),
        storefront: str = "cn",
        library_key: str = LIBRARY,
    ) -> AlbumDiscoverySelection:
        song_id = album_id + "1"
        song_tracks = [
            (song_id if item.id == track.id else f"{album_id}{index + 100}", item)
            for index, item in enumerate(album_tracks or [track])
        ]
        release = AlbumDiscoveryRelease.create(
            library_key=library_key,
            storefront=storefront,
            album_id=album_id,
            album_url=f"https://music.apple.com/{storefront}/album/fixture/{album_id}",
            title=track.album.name,
            artist=track.artist.name,
            expected_tracks=json.dumps({"tracks": [
                {"song_id": catalog_id} for catalog_id, _ in song_tracks
            ]}),
            reconciliation=json.dumps({"tracks": [
                {
                    "song_id": catalog_id, "track_id": str(item.id), "status": "verified",
                    "path": Path(item.path).relative_to(self.root.path).as_posix(),
                    "size": Path(item.path).stat().st_size,
                    "sha256": sha256(Path(item.path).read_bytes()).hexdigest(),
                }
                for catalog_id, item in song_tracks
            ]}),
            ready_at=ready_at,
        )
        return AlbumDiscoverySelection.create(
            release=release,
            user=self.user,
            representative_song_id=song_id,
            representative_track=track,
            priority=priority,
            evidence=json.dumps([
                {"song_id": song_id, "seed_title": title, "selected": True}
                for title in seed_titles
            ]),
        )

    def _previous_playlist(self, day: str, tracks: List[Track]) -> Playlist:
        return Playlist.create(
            user=self.user,
            name=getRecommendPlaylistName(self.user, day),
            comment=RECOMMENDED_PLAYLIST_COMMENT,
            tracks=",".join(str(track.id) for track in tracks),
        )

    def _ordinary(self, count: int) -> List[Track]:
        return [self._track(f"Ordinary song {number}") for number in range(count)]

    def _create_daily(self, day: str, tracks: List[Track]) -> int:
        with patch("supysonic.recommend._buildRecommendedTracks", return_value=tracks):
            return create_recommend_playlist(
                num_songs=len(tracks), user=self.user, day=day, config=self.config
            )

    def test_shoebox_cn_uses_original_11_positions_and_recommends_only_track_11(self) -> None:
        from supysonic.album_discovery_delivery import reconcile_album

        fixture_path = (
            Path(__file__).resolve().parents[1] / "fixtures" / "album_discovery" / "shoebox_cn.json"
        )
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        catalog = CatalogAlbum(
            fixture["album_id"], fixture["title"], fixture["artist"], fixture["album_url"],
            tuple(CatalogTrack(**entry, artist=fixture["artist"]) for entry in fixture["tracks"]),
        )
        representative_song_id = fixture["representative_song_id"]
        album = self._album(fixture["artist"], fixture["title"])
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.root = Folder.create(root=True, name="SHOEBOX fixture", path=str(root))
        indexed_tracks = {}
        files = []
        media_tags = {}
        for item in catalog.tracks:
            relative_path = Path(catalog.artist) / catalog.title / f"{item.track_number:02d}.flac"
            target = root / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            content = f"Synthetic SHOEBOX track {item.track_number}".encode("utf-8")
            target.write_bytes(content)
            files.append({
                "id": len(files),
                "path": relative_path.as_posix(),
                "size": len(content),
                "sha256": sha256(content).hexdigest(),
            })
            media_tags[target.resolve()] = SimpleNamespace(
                album=catalog.title,
                albumartist=catalog.artist,
                artist=item.artist,
                title=item.title,
                disc=item.disc_number,
                track=item.track_number,
                length=item.duration_ms / 1000,
                isrc=None,
            )
            indexed_tracks[item.song_id] = self._track(
                item.title, album, item.track_number, item.duration_ms // 1000, path=target
            )
        batch_id = "52c74a4173694367a34c45c92d1007be"
        manifest_data = {"id": batch_id, "url": catalog.url, "files": files}
        canonical = json.dumps(manifest_data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        manifest = DeliveryManifest.from_payload(
            dict(manifest_data, state="acknowledged", manifestSha256=sha256(canonical.encode()).hexdigest()),
            batch_id,
            catalog.album_id,
        )
        with patch(
            "supysonic.album_discovery_delivery.MediaFile",
            side_effect=lambda path: media_tags[Path(path).resolve()],
        ):
            reconciled = reconcile_album(catalog, representative_song_id, root, (manifest,))
        self.assertTrue(reconciled.ready, reconciled.missing)
        self.assertEqual(str(reconciled.representative_track_id), str(indexed_tracks[representative_song_id].id))
        self.assertEqual(
            {str(track.id) for track in indexed_tracks.values()},
            {match["track_id"] for match in reconciled.to_payload()["tracks"]},
        )
        self.assertEqual(len({track.id for track in indexed_tracks.values()}), 11)
        self.assertEqual(
            [track.number for track in indexed_tracks.values()],
            [1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12],
        )
        representative = indexed_tracks[representative_song_id]
        self.assertEqual((representative.title, representative.number), ("EYES NOSE LIPS", 11))

        selection = self._store_ready_selection(
            fixture["album_id"], representative, album_tracks=list(indexed_tracks.values()),
            seed_titles=("Seed title A", "Seed title B"),
        )
        selection.release.expected_tracks = json.dumps({"tracks": catalog.to_payload()["tracks"]})
        selection.release.reconciliation = json.dumps(reconciled.to_payload())
        selection.release.album_url = fixture["album_url"]
        selection.release.save()
        selection.representative_song_id = representative_song_id
        evidence = json.loads(selection.evidence)
        for item in evidence:
            item["song_id"] = selection.representative_song_id
        selection.evidence = json.dumps(evidence)
        selection.save()

        User_Play_Activity.create(user=self.user, track=self._track("Played seed"))
        regular = self._ordinary(50)
        existing = self._previous_playlist(fixture["previous_day"], regular)
        self.assertEqual(self._create_daily(fixture["previous_day"], regular), 0)
        self.assertEqual(Playlist[existing.id].tracks, existing.tracks)
        self.assertFalse(AlbumDiscoveryPlacement.select().exists())

        # The ordinary daily rank already selected the representative at a lower slot.
        ordinary_rank = regular[:49]
        ordinary_rank.insert(41, representative)
        with patch("supysonic.album_discovery_delivery._stream_sha256", side_effect=AssertionError):
            self.assertEqual(self._create_daily(fixture["placement_day"], ordinary_rank), 1)
        actual = getRecommendedPlaylistForDay(self.user, fixture["placement_day"])
        actual_ids = [track.id for track in actual.get_tracks()]
        expected = regular[:3] + [representative] + regular[3:49]
        self.assertEqual(actual_ids, [track.id for track in expected])
        self.assertEqual(len(actual_ids), 50)
        self.assertEqual(actual_ids.count(representative.id), 1)
        saved = AlbumDiscoveryPlacement.get(AlbumDiscoveryPlacement.selection == selection)
        self.assertEqual(
            (saved.playlist_id, saved.track_id, saved.position), (actual.id, representative.id, 4)
        )
        self.assertEqual(saved.day, date(2026, 11, 27))
        with patch("supysonic.recommend.getRecommendationDay", return_value=fixture["placement_day"]):
            response = self.client.get(
                "/rest/getRecommendedPlaylists.view",
                query_string={"u": "alice", "p": "Alic3", "c": "tests", "f": "json", "count": 50},
            )
        entry = response.get_json()["subsonic-response"]["playlist"]["entry"][3]
        self.assertEqual(entry["id"], str(representative.id))
        self.assertIn("《Seed title A》和《Seed title B》", entry["recommendReason"])
        self.assertEqual(self._create_daily(fixture["placement_day"], regular), 0)
        self.assertEqual(Playlist[actual.id].tracks, actual.tracks)
        self.assertEqual(self._create_daily("2026-11-28", regular), 1)
        self.assertEqual(AlbumDiscoveryPlacement.select().count(), 1)
        self.assertFalse(AlbumDiscoveryOrder.select().exists())

        reasons = buildRecommendationReasonMap(self.user, [representative], playlist=actual)
        self.assertIn("《Seed title A》和《Seed title B》", reasons[str(representative.id)])
        non_owner = buildRecommendationReasonMap(self.other, [representative], playlist=actual)
        self.assertNotIn("Seed title", non_owner[str(representative.id)])
        unrelated = buildRecommendationReasonMap(self.user, [representative], playlist=existing)
        self.assertNotIn("Seed title", unrelated[str(representative.id)])

    def test_today_revisits_breadth_and_stars(self):
        from supysonic.album_discovery_context import _local_naive
        from supysonic.album_discovery_quota import SHANGHAI
        from supysonic.regional_listening import _listening_windows, _rank_seeds

        start = datetime(2026, 11, 26, tzinfo=SHANGHAI)
        album = self._album("少女时代", "Sample")
        songs = [self._track(f"Song {i}", album, i + 1) for i in range(9)]
        loop = self._track("Loop")
        hidden = self._track("Hidden", album, 10)
        set_recommendation_feedback(self.user, str(hidden.id), "dislike_song")
        for minute, track in enumerate([songs[0], songs[1], songs[0], *songs[1:], songs[0], hidden] + [loop]*30):
            User_Play_Activity.create(user=self.user, track=track, time=_local_naive(start + timedelta(minutes=minute)))
        for i in (0, 1):
            StarredTrack.create(user=self.user, starred=songs[i], date=_local_naive(start + timedelta(minutes=5)))
        before = _local_naive(start - timedelta(seconds=1))
        User_Play_Activity.create(user=self.user, track=loop, time=before)
        StarredTrack.create(user=self.user, starred=loop, date=before)
        User_Play_Activity.create(user=self.other, track=songs[0], time=_local_naive(start))
        rows, _ = _listening_windows(self.user, start + timedelta(hours=1))
        best, other = _rank_seeds(rows, [loop.id])
        self.assertEqual((best["title"], best["plays_today"], best["artist_tracks_today"]), ("Song 0", 3, 9))
        self.assertEqual((best["returns_today"], best["starred_today"]), (2, True))
        self.assertEqual((other["returns_today"], other["starred_today"], other["days7"]), (0, False, 2))
        self.assertEqual(other["interest"], 31)
        self.assertNotIn(hidden.id, rows)

    def test_yesterdays_interest_beats_priority_zero_backlog(self):
        ordinary = self._ordinary(5)
        settings = Path(self.root.path) / "settings.json"
        settings.write_text(json.dumps({"aiDiscovery": {"storefront": "tr"}}))
        self.config.ALBUM_DISCOVERY = {"settings_file": str(settings), "target_user": self.user.name,
                                       "library_key": self.LIBRARY}
        User_Play_Activity.create(user=self.user, track=self._track("Seed"))
        self._store_ready_selection("101", self._track("Backlog"), storefront="tr", priority=0)
        track = self._track("Fresh")
        fresh = self._store_ready_selection("102", track, storefront="tr", priority=5)
        fresh.evidence = json.dumps([dict(selected=True, song_id=fresh.representative_song_id,
            relation="listening", seed_title="Genie", seed_artist="少女时代",
            listening=dict(interest_day="2026-11-26", interest=51, plays_today=3, artist_tracks_today=9))])
        fresh.save()
        self.assertEqual(self._create_daily(self.FIRST_DAY, ordinary), 1)
        playlist = getRecommendedPlaylistForDay(self.user, self.FIRST_DAY)
        self.assertEqual(playlist.get_tracks()[3], track)
        reason = buildRecommendationReasonMap(self.user, [track], playlist=playlist)[str(track.id)]
        self.assertIn("昨天你听了少女时代的 9 首歌，其中《Genie》播放了 3 次", reason)

    def test_daily_style_explanation_uses_both_listened_songs(self) -> None:
        representative = self._track("New recording")
        selection = self._store_ready_selection("401", representative, seed_titles=("Song A",))
        evidence = json.loads(selection.evidence)
        evidence.append(dict(evidence[0], relation="style", style="K-Pop", supporting_seed_title="Song B"))
        selection.evidence = json.dumps(evidence)
        selection.save()
        playlist = self._previous_playlist(self.FIRST_DAY, [representative])
        AlbumDiscoveryPlacement.create(
            selection=selection, user=self.user, playlist_id=playlist.id,
            day=date.fromisoformat(self.FIRST_DAY), track_id=representative.id, position=1,
        )
        reasons = buildRecommendationReasonMap(self.user, [representative], playlist=playlist)
        self.assertIn("《Song A》和《Song B》", reasons[str(representative.id)])
        self.assertIn("K-Pop编辑精选", reasons[str(representative.id)])

    def test_daily_places_active_storefronts_same_id_release_in_target_library(self) -> None:
        ordinary = self._ordinary(5)
        settings_file = Path(self.root.path) / "settings.json"
        self.config.ALBUM_DISCOVERY = {
            "settings_file": str(settings_file), "target_user": self.user.name,
            "library_key": self.LIBRARY,
        }
        self._store_ready_selection("408", self._track("China release"), priority=0)
        User_Play_Activity.create(user=self.user, track=self._track("Played seed"))
        for storefront, day, relation in (
            ("tr", self.FIRST_DAY, "bilibili"), ("fr", "2026-11-28", "listening"),
        ):
            with self.subTest(storefront=storefront):
                settings_file.write_text(json.dumps({"aiDiscovery": {"storefront": storefront}}), encoding="utf-8")
                self._store_ready_selection(
                    "408", self._track("Wrong library"), storefront=storefront, library_key="other", priority=0,
                )
                representative = self._track(f"Playable {storefront} release")
                selection = self._store_ready_selection("408", representative, storefront=storefront, priority=1)
                selection.evidence = json.dumps([{
                    "song_id": selection.representative_song_id, "selected": True, "relation": relation,
                    "source_song_title": "Watched song", "seed_title": "Listened song",
                }])
                selection.save()
                self.assertEqual(self._create_daily(day, ordinary), 1)
                playlist = getRecommendedPlaylistForDay(self.user, day)
                self.assertEqual(playlist.get_tracks(), ordinary[:3] + [representative, ordinary[3]])
                placement = AlbumDiscoveryPlacement.get(AlbumDiscoveryPlacement.playlist_id == playlist.id)
                self.assertEqual((placement.position, placement.selection_id), (4, selection.id))
                reasons = buildRecommendationReasonMap(self.user, [representative], playlist=playlist)
                reason = reasons[str(representative.id)]
                self.assertIn(f"{storefront.upper()} 区", reason)
                self.assertIn("B 站看过《Watched song》" if relation == "bilibili" else "常听的《Listened song》", reason)
                self.assertNotIn("编辑精选", reason)
                AlbumDiscoveryOrder.create(
                    library_key=self.LIBRARY, album_id="408", storefront=storefront,
                    quota_date=self.READY_AT.date(), status="submitted",
                )
                metrics = album_discovery_metrics(
                    self.user, self.LIBRARY, storefront=storefront, now=self.READY_AT + timedelta(days=3),
                )
                self.assertEqual((metrics["readyAlbums"], metrics["submittedAlbums"]), (1, 1))

    def test_bad_storage_does_not_hide_a_verified_selection_or_bypass_account(self) -> None:
        settings_file = Path(self.root.path) / "settings.json"
        settings_file.write_text('{"aiDiscovery":{"storagePolicy":{"enabled":false,"maxAlbumSizeGB":0}}}')
        self.config.ALBUM_DISCOVERY = {
            "settings_file": str(settings_file), "target_user": self.other.name, "library_key": self.LIBRARY,
        }
        ordinary = self._ordinary(5)
        representative = self._track("Verified release")
        self._store_ready_selection("408", representative)
        User_Play_Activity.create(user=self.user, track=self._track("Played seed"))
        self.assertEqual(self._create_daily(self.FIRST_DAY, ordinary), 1)
        self.assertEqual(getRecommendedPlaylistForDay(self.user, self.FIRST_DAY).get_tracks(), ordinary)
        self.config.ALBUM_DISCOVERY["target_user"] = self.user.name
        self.assertEqual(self._create_daily("2026-11-28", ordinary), 1)
        self.assertEqual(getRecommendedPlaylistForDay(self.user, "2026-11-28").get_tracks()[3], representative)
        self.assertEqual(getRecommendedPlaylistForDay(self.user, self.FIRST_DAY).get_tracks(), ordinary)

    def test_unreadable_settings_skip_discovery_and_keep_ordinary_playlists(self) -> None:
        ordinary = self._ordinary(4)
        self._store_ready_selection("408", self._track("China release"))
        self.config.ALBUM_DISCOVERY = {"settings_file": str(Path(self.root.path) / "missing.json")}
        User_Play_Activity.create(user=self.user, track=self._track("Played seed"))
        self.assertEqual(self._create_daily(self.FIRST_DAY, ordinary), 1)
        self.assertEqual(getRecommendedPlaylistForDay(self.user, self.FIRST_DAY).get_tracks(), ordinary)
        self.assertFalse(AlbumDiscoveryPlacement.select().exists())

    def test_skips_played_disliked_recent_and_not_ready_representatives(self) -> None:
        ordinary = self._ordinary(3)
        unavailable, played, disliked, recent, allowed = [
            self._track(label) for label in ("Pending", "Played", "Disliked", "Recent", "Allowed")
        ]
        self._store_ready_selection("301", unavailable, ready_at=None, priority=0)
        self._store_ready_selection("302", played, priority=1)
        self._store_ready_selection("303", disliked, priority=2)
        self._store_ready_selection("304", recent, priority=3)
        eligible = self._store_ready_selection("305", allowed, priority=4)
        User_Play_Activity.create(user=self.user, track=played, time=datetime(2023, 1, 1))
        set_recommendation_feedback(self.user, str(disliked.album_id), "hide_album")
        self._previous_playlist("2026-11-25", [recent])

        playlist, created, tracks = _save_new_recommended_playlist(
            self.user, self.FIRST_DAY, ordinary, len(ordinary), 3
        )
        self.assertTrue(created)
        self.assertEqual(tracks, [ordinary[0], ordinary[1], allowed])
        placement = AlbumDiscoveryPlacement.get()
        self.assertEqual((placement.selection_id, placement.position), (eligible.id, 3))
        self.assertEqual(placement.playlist_id, playlist.id)

    def test_does_not_place_stale_ready_release_after_track_removal(self) -> None:
        ordinary = self._ordinary(4)
        representative = self._track("Representative")
        missing = self._track("No longer indexed", representative.album)
        self._store_ready_selection("306", representative, album_tracks=[representative, missing])
        missing.delete_instance()

        playlist, created, tracks = _save_new_recommended_playlist(
            self.user, self.FIRST_DAY, ordinary, len(ordinary), 3
        )
        self.assertTrue(created)
        self.assertEqual(tracks, ordinary)
        self.assertEqual(playlist.get_tracks(), ordinary)
        self.assertFalse(AlbumDiscoveryPlacement.select().exists())

    def test_missing_or_replaced_album_file_skips_placement_with_index_intact(self) -> None:
        ordinary = self._ordinary(4)
        representative = self._track("Representative")
        sibling = self._track("Other recording", representative.album, number=2)
        self._store_ready_selection("307", representative, album_tracks=[representative, sibling])
        path = Path(sibling.path)
        original = path.read_bytes()
        path.unlink()

        for day in ("2026-11-27", "2026-11-28"):
            _, created, tracks = _save_new_recommended_playlist(self.user, day, ordinary, 4, 3)
            self.assertTrue(created)
            self.assertEqual(tracks, ordinary)
            self.assertFalse(AlbumDiscoveryPlacement.select().exists())
            path.write_bytes(b"x" * len(original))

        # A legacy receipt (SHA-256 but no timestamps) can verify restored content.
        path.write_bytes(original)
        _, _, tracks = _save_new_recommended_playlist(self.user, "2026-11-29", ordinary, 4, 3)
        self.assertEqual(tracks[3], representative)

    def test_default_spreads_distinct_discoveries_and_reports_every_reason(self) -> None:
        ordinary = self._ordinary(30)
        first = self._track("Same artist", ordinary[0].album)
        # Already in the ordinary ranking, at both ends of the removal range.
        expected = [first, ordinary[-1], ordinary[2], *self._ordinary(3)]
        repeated_artist = self._track("Same artist twice", first.album)
        skipped = self._track("Skipped feedback")
        set_recommendation_feedback(self.user, str(skipped.album_id), "hide_album")
        offered = [first, repeated_artist, skipped, *expected[1:], self._track("Next day")]
        for i, track in enumerate(offered, 1):
            self._store_ready_selection(str(700 + i), track, priority=i, seed_titles=(f"Seed {i}",))
        playlist, created, tracks = _save_new_recommended_playlist(
            self.user, self.FIRST_DAY, ordinary, 30, 3,
        )
        self.assertTrue(created)
        self.assertEqual(len(tracks), 30)
        self.assertEqual(len({track.id for track in tracks}), 30)
        self.assertLessEqual(sum(t.artist_id == first.artist_id for t in tracks), 3)
        self.assertNotIn(skipped, tracks)
        self.assertNotIn(repeated_artist, tracks)
        positions = [4, 9, 14, 19, 24, 29]
        self.assertEqual([tracks[i - 1] for i in positions], expected)
        rows = list(AlbumDiscoveryPlacement.select().order_by(AlbumDiscoveryPlacement.position))
        self.assertEqual([row.position for row in rows], positions)
        self.assertEqual([row.track_id for row in rows], [track.id for track in expected])
        reasons = buildRecommendationReasonMap(self.user, tracks, playlist=playlist)
        for track in expected:
            self.assertIn("Seed", reasons[str(track.id)])
        again, was_created, _ = _save_new_recommended_playlist(
            self.user, self.FIRST_DAY, ordinary, 30, 3,
        )
        self.assertFalse(was_created)
        self.assertEqual(again.id, playlist.id)
        self.assertEqual(AlbumDiscoveryPlacement.select().count(), 6)
        metrics = album_discovery_metrics(self.user, self.LIBRARY, days=1, now=rows[0].created_at + timedelta(hours=1))
        self.assertEqual(len(metrics["placements"]), 6)

    def test_duplicate_recording_in_ordinary_playlist_keeps_ordinary_version(self) -> None:
        ordinary = self._ordinary(5)
        duplicate = self._track(ordinary[0].title, ordinary[0].album)
        for track in (ordinary[0], duplicate):
            Path(track.path).write_bytes(b"fLaC" + bytes([0, 0, 0, 34]) + b"x" * 34)
        self._store_ready_selection("791", duplicate, priority=0)
        fallback = self._track("Other recording")
        self._store_ready_selection("792", fallback, priority=1)
        _, _, tracks = _save_new_recommended_playlist(self.user, self.FIRST_DAY, ordinary, 5, 3)
        self.assertNotIn(duplicate, tracks)
        self.assertIn(ordinary[0], tracks)
        self.assertEqual(tracks[3], fallback)
        self.assertEqual(AlbumDiscoveryPlacement.get().track_id, fallback.id)

    def test_configurable_share_and_zero_disable_discovery_only(self) -> None:
        settings = Path(self.root.path) / "settings.json"
        self.config.ALBUM_DISCOVERY = {"settings_file": str(settings)}
        ordinary = self._ordinary(10)
        for i in range(7):
            self._store_ready_selection(str(801 + i), self._track(f"New {i}"), priority=i)
        for day, percent, limit, expected in (
            ("2026-11-27", 0, 6, 0), ("2026-11-28", 20, 0, 0),
            ("2026-11-29", 30, 5, 3), ("2026-11-30", 50, 2, 2),
        ):
            settings.write_text(json.dumps({"aiDiscovery": {
                "dailyDiscoveryPercent": percent, "dailyDiscoveryLimit": limit,
            }}), encoding="utf-8")
            playlist, _, tracks = _save_new_recommended_playlist(
                self.user, day, ordinary, 10, 3, config=self.config,
            )
            placements = AlbumDiscoveryPlacement.select().where(
                AlbumDiscoveryPlacement.playlist_id == playlist.id
            )
            self.assertEqual(placements.count(), expected)
            self.assertEqual(len(tracks), len(ordinary))
            if not expected:
                self.assertEqual(tracks, ordinary)

    def test_preserves_artist_cap_and_shifts_other_ready_albums_to_future_days(self) -> None:
        ordinary = self._ordinary(5)
        shared_artist = self._track("Same artist as a selected song", ordinary[1].album)
        scheduled_first = self._store_ready_selection("401", shared_artist, priority=1)
        remaining = self._track("Distinct discovery")
        scheduled_second = self._store_ready_selection("402", remaining, priority=2)

        _, _, day_one = _save_new_recommended_playlist(self.user, self.FIRST_DAY, ordinary, 5, 3)
        self.assertEqual(day_one[3], shared_artist)
        self.assertEqual([track for track in day_one if track != shared_artist], ordinary[:1] + ordinary[2:])
        self.assertEqual(sum(track.artist_id == shared_artist.artist_id for track in day_one), 1)
        _, _, day_two = _save_new_recommended_playlist(self.user, "2026-11-28", ordinary, 5, 3)
        self.assertEqual(day_two[3], remaining)
        self.assertEqual(
            [row.selection_id for row in AlbumDiscoveryPlacement.select().order_by(AlbumDiscoveryPlacement.day)],
            [scheduled_first.id, scheduled_second.id],
        )

    def test_first_save_and_placement_commit_together_under_concurrency(self) -> None:
        ordinary = self._ordinary(4)
        self._store_ready_selection("501", self._track("Representative"))
        with patch("supysonic.recommend.record_daily_discovery", side_effect=IntegrityError("forced")):
            with self.assertRaises(IntegrityError):
                _save_new_recommended_playlist(self.user, self.FIRST_DAY, ordinary, 4, 3)
        self.assertIsNone(getRecommendedPlaylistForDay(self.user, self.FIRST_DAY))
        self.assertFalse(AlbumDiscoveryPlacement.select().exists())

        barrier = Barrier(2, timeout=5)

        def generate() -> Tuple[Optional[Playlist], bool, List[Track]]:
            with connection_scope():
                barrier.wait()
                return _save_new_recommended_playlist(self.user, self.FIRST_DAY, ordinary, 4, 3)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(generate), pool.submit(generate)
            results = first.result(timeout=10), second.result(timeout=10)
        self.assertCountEqual([result[1] for result in results], [True, False])
        self.assertEqual(results[0][0].id, results[1][0].id)
        self.assertEqual(AlbumDiscoveryPlacement.select().count(), 1)

    def test_metrics_observe_only_this_users_listening_within_window_and_keep_history(self) -> None:
        ordinary = self._ordinary(4)
        representative = self._track("Representative")
        sibling = self._track("Same album", representative.album)
        late_sibling = self._track("Outside observation window", representative.album)
        selection = self._store_ready_selection(
            "601", representative, album_tracks=[representative, sibling, late_sibling]
        )
        AlbumDiscoveryOrder.create(
            library_key=self.LIBRARY,
            album_id=selection.release.album_id,
            storefront="cn",
            quota_date=self.READY_AT.date(),
            status="submitted",
            created_at=self.READY_AT - timedelta(hours=2),
        )
        playlist, _, _ = _save_new_recommended_playlist(self.user, self.FIRST_DAY, ordinary, 4, 3)
        placement = AlbumDiscoveryPlacement.get()
        placed = datetime(2026, 11, 27, 0, 5)
        placement.created_at = placed
        placement.save()
        first = placed + timedelta(days=1)
        plays = [
            (self.user, representative, placed - timedelta(seconds=1)),
            (self.other, representative, placed),
            (self.user, representative, first),
            (self.user, representative, first),
            (self.user, representative, first + timedelta(days=2)),
            (self.user, sibling, first + timedelta(days=6)),
            (self.user, late_sibling, first + timedelta(days=7, seconds=1)),
            (self.user, ordinary[0], first + timedelta(days=3)),
        ]
        for user, track, listened in plays:
            User_Play_Activity.create(user=user, track=track, time=listened)
        StarredTrack.create(user=self.user, starred=representative, date=first)
        playlist.delete_instance()

        metrics = album_discovery_metrics(self.user, self.LIBRARY, now=placed + timedelta(days=10))
        self.assertEqual((metrics["submittedAlbums"], metrics["readyAlbums"]), (1, 1))
        observed = metrics["placements"][0]
        self.assertEqual(observed["playlistId"], str(playlist.id))
        self.assertEqual(observed["firstObservedAt"], first.isoformat())
        self.assertTrue(observed["representativeReplayObserved"])
        self.assertEqual(observed["otherAlbumTracksObserved"], [str(sibling.id)])
        self.assertTrue(observed["retainedNewFavorite"])
        self.assertEqual(observed["source"], "unknown")
        self.assertEqual(album_discovery_metrics(self.other, self.LIBRARY, now=placed)["placements"], [])
