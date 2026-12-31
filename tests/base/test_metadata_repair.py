import json
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier, get_ident
from unittest.mock import Mock, patch

from PIL import Image as Picture

from supysonic import metadata_repair as repair
from supysonic.album_discovery_catalog import CatalogError
from supysonic.apple_metadata import Match
from supysonic.db import Album, Artist, Folder, Image, ReviewTask, Track, db
from supysonic.openai_recommendations import OpenAIRecommendationError, recommendation_lease
from supysonic.scanner_func.scanner_cover import _syncAlbumCoverImage
from supysonic.scanner_func.scanner_review_tasks import createArtistReviewTasks

from ..testbase import TestBase


class RepairTest(TestBase):
    def setUp(self) -> None:
        super().setUp()
        self.config.DAEMON["apple_metadata_repair"] = True
        self.root = Path(self.config.WEBAPP["cache_dir"])
        self.config.BASE["tempdatafolder"] = str(self.root)
        self.artist = Artist.create(name="Singer")
        self.album = Album.create(name="Album", artist=self.artist)
        folder = Folder.create(root=True, name="root", path=str(self.root))
        self.track = Track.create(
            title="Song", disc=1, number=1, duration=150, album=self.album, artist=self.artist,
            path=str(self.root / "song.flac"), root_folder=folder, folder=folder,
            last_modification=1, bitrate=256,
        )
        self.album_task = ReviewTask.create(
            album=self.album, task_type="metadata_review", status="pending",
            reason="missing_year", snapshot_json='{"issues":["missing_year"]}',
        )
        self.artist_task = ReviewTask.create(
            artist=self.artist, task_type="metadata_review", status="pending",
            reason="missing_image", snapshot_json='{"issues":["missing_image"]}',
        )
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.album_match = stack.enter_context(patch.object(
            repair, "match_album", return_value=Match("https://music.apple.com/cn/album/123",
                                                     "album-art", "2021-10-03"),
        ))
        self.artist_match = stack.enter_context(patch.object(
            repair, "match_artist", return_value=Match("https://music.apple.com/cn/artist/456", "photo"),
        ))
        self.recordings = stack.enter_context(patch.object(repair, "match_artist_recordings", return_value=None))
        self.download = stack.enter_context(patch.object(repair, "download_artwork"))
        self.download.side_effect = self._image

    def _image(self, _: str) -> Picture.Image:
        self.assertFalse(db.in_transaction())
        return Picture.new("RGB", (640, 640), "green")

    def run_job(self) -> dict:
        return repair.repair_apple_metadata(self.config)

    def test_writes_real_files_and_closes_only_resolved_tasks(self) -> None:
        info = self.root / "original.json"
        info.write_text('{"biography":"Manual","musicBrainzId":"abc"}', encoding="utf-8")
        Artist.update(artist_info_json=str(info)).execute()
        self.assertEqual(self.run_job(), {"album": "repaired", "portrait": "repaired"})
        artist = Artist.get_by_id(self.artist.id)
        profile = artist.get_info()
        self.assertEqual(profile["biography"], "Manual")
        self.assertEqual(profile["musicBrainzId"], "abc")
        self.assertNotIn("image", json.loads(info.read_text()))
        for size, expected in (("small", 240), ("medium", 600), ("large", 640)):
            with Picture.open(profile[size + "ImageUrl"]) as im:
                self.assertEqual(im.size, (expected, expected))
        album = Album.get_by_id(self.album.id)
        self.assertEqual((album.year, album.release_date), ("2021", "2021-10-03"))
        self.assertIn("apple_music", json.loads(album.album_info_json)["providers_used"])
        self.assertEqual(Track.get_by_id(self.track.id).year, 2021)
        self.assertEqual(ReviewTask.select().where(ReviewTask.status == "confirmed",
                                                  ReviewTask.pending_key.is_null()).count(), 2)
        cover = Image.get()
        self.assertTrue(Path(cover.path).is_file())
        _syncAlbumCoverImage(album, None)
        self.assertEqual(Image.get().path, cover.path)
        self.assertEqual(self.run_job(), {"status": "idle"})
        self.assertEqual(self.run_job(), {"status": "idle"})
        self.assertEqual(self.download.call_count, 2)
        self.assertIsNone(self.album_match.call_args.args[-1])
        self.assertIsNone(self.artist_match.call_args.args[-1])

    def test_alias_uses_primary_portrait_without_duplicating_biography(self) -> None:
        alias = Artist.create(name="Alias", real_artist=self.artist)
        task = ReviewTask.create(artist=alias, task_type="metadata_review",
                                 reason="missing_image", status="pending")
        self.run_job()
        self.run_job()
        self.assertEqual(Artist.get_by_id(alias.id).get_info()["largeImageUrl"],
                         Artist.get_by_id(self.artist.id).get_info()["largeImageUrl"])
        self.assertEqual(ReviewTask.get_by_id(task.id).status, "confirmed")
        self.assertEqual(self.artist_match.call_count, 1)

    def test_pending_mapping_survives_year_repair_and_cover_is_preserved(self) -> None:
        guest = Artist.create(name="Guest")
        Track.update(artist=guest, year=2003).execute()
        path = self.root / "original.jpg"
        Picture.new("RGB", (400, 400), "blue").save(path)
        original = path.read_bytes()
        Image.create(image_type="album", related_id=str(self.album.id), path=str(path))
        self.run_job()
        self.assertEqual(Track.get().year, 2003)
        task = ReviewTask.get_by_id(self.album_task.id)
        self.assertEqual(task.status, "pending")
        self.assertEqual(json.loads(task.snapshot_json)["issues"], ["track_artist_mapping_needs_review"])
        self.download.assert_called_once_with("photo")
        self.assertEqual(Image.get().path, str(path))
        self.assertEqual(path.read_bytes(), original)

    def test_catalog_failure_is_bounded_and_other_work_progresses(self) -> None:
        self.album_match.side_effect = CatalogError("temporary")
        self.artist_match.return_value = None
        self.assertEqual(self.run_job(), {"album": "failed", "portrait": "review"})
        self.run_job()
        self.run_job()
        self.album_match.assert_called_once()
        self.artist_match.assert_called_once()
        self.download.assert_not_called()
        self.assertEqual(ReviewTask.select().where(ReviewTask.status == "pending").count(), 2)
        fresh = Artist.create(name="New")
        createArtistReviewTasks(Mock(review_task_artist_ids={fresh.id}))
        self.run_job()
        self.assertEqual(self.artist_match.call_args.args[1].id, fresh.id)

    @patch("supysonic.metadata_repair.commons_portrait")
    def test_commons_requires_opt_in_and_saves_lineage(self, commons):
        url = "https://music.apple.com/cn/artist/456"
        self.artist_match.return_value = Match(url, "")
        credit = {"provider": "Wikimedia Commons", "author": "Photographer", "license": "CC BY 4.0"}
        commons.return_value = self._image(""), credit
        self.assertEqual(repair._artist(self.config, self.artist_task, self.root), "review")
        commons.assert_not_called()
        self.config.DAEMON["apple_metadata_commons"] = True
        self.assertEqual(repair._artist(self.config, self.artist_task, self.root), "repaired")
        commons.assert_called_once_with(url)
        self.download.assert_not_called()
        data = repair._profile(Artist.get_by_id(self.artist.id))
        self.assertEqual(data["apple_music_url"], url)
        self.assertEqual(data["portrait_source"], credit)
        self.assertEqual(ReviewTask.get_by_id(self.artist_task.id).status, "confirmed")

    def test_manual_change_and_dismissal_during_request_win(self) -> None:
        def during_download(kind: str) -> Picture.Image:
            if kind == "photo":
                ReviewTask.update(status="dismissed", pending_key=None).where(
                    ReviewTask.id == self.artist_task.id).execute()
            else:
                Album.update(year="1986").execute()
            return self._image(kind)
        self.download.side_effect = during_download
        self.assertEqual(self.run_job(), {"album": "changed", "portrait": "changed"})
        self.assertEqual(Album.get().year, "1986")
        self.assertIsNone(Artist.get().artist_info_json)
        self.assertEqual(Image.select().count(), 0)

    def test_existing_portrait_is_not_downloaded_again(self) -> None:
        path = self.root / "manual.png"
        Picture.new("RGB", (400, 400)).save(path)
        info = self.root / "info.json"
        info.write_text(json.dumps({"image": {"large": str(path)}}))
        Artist.update(artist_info_json=str(info)).execute()
        self.assertEqual(self.run_job()["portrait"], "already_present")
        self.artist_match.assert_not_called()
        self.assertEqual(Artist.get().artist_info_json, str(info))

    def test_missing_album_image_without_inbox_task_is_still_handled(self) -> None:
        self.album_task.delete_instance()
        Album.update(year="2021").execute()
        self.assertEqual(self.run_job()["album"], "repaired")
        self.assertEqual(Album.get().year, "2021")
        self.assertEqual(Image.select().count(), 1)

    def test_truncated_cover_is_repaired_without_modifying_the_sidecar(self) -> None:
        path = self.root / "cover.jpg"
        Picture.new("RGB", (600, 600)).save(path)
        truncated = path.read_bytes()[:-120]
        path.write_bytes(truncated)
        Image.create(image_type="album", related_id=str(self.album.id), path=str(path))
        Album.update(year="2020").execute()
        self.assertEqual(self.run_job()["album"], "repaired")
        self.assertNotEqual(Image.get().path, str(path))
        self.assertEqual(path.read_bytes(), truncated)
        with Picture.open(Image.get().path) as picture:
            picture.load()

    @patch.object(repair, "request_recommendation_json")
    @patch.object(repair, "match_artist_again")
    def test_second_pass_prioritizes_unsolved_artists_and_caches_hints(self, again, request):
        self.config.DAEMON["apple_metadata_llm"] = True
        repair._delay(repair._key("p", str(self.artist.id)), 7 * 86400)
        request.return_value = {"aliases": ["歌手", "https://invalid.test", "歌手"],
                                "works": [{"index": 0, "title": ""}, {"index": 6, "title": "Guess"}]}
        again.return_value = None
        self.assertEqual(self.run_job()["portrait"], "review")
        self.artist_match.assert_not_called()
        self.assertEqual(again.call_args.args[3], {"aliases": ["歌手"], "works": [(0, "")]})
        self.assertNotIn("song.flac", str(request.call_args))
        self.assertEqual(request.call_args.kwargs["workload"], "metadata_match")
        self.run_job()
        again.assert_called_once()
        repair._delay(repair._key("t", str(self.artist.id)), -1)
        again.return_value = Match("https://music.apple.com/cn/artist/456", "portrait", assisted=True)
        self.assertEqual(self.run_job()["portrait"], "repaired_llm")
        self.assertEqual(ReviewTask.get_by_id(self.artist_task.id).status, "confirmed")
        request.assert_called_once()

    @patch.object(repair, "request_recommendation_json")
    @patch.object(repair, "match_artist_again")
    def test_recording_recheck_runs_once_after_real_miss_but_not_during_backoff(self, again, request):
        self.config.DAEMON["apple_metadata_llm"] = True
        request.return_value = {"aliases": [], "works": []}
        old = repair._key("s", str(self.artist.id))
        repair._delay(old, 3600)
        self.assertNotIn("portrait", self.run_job())
        self.recordings.assert_not_called()
        repair._delay(old, 7 * 86400)
        self.assertEqual(self.run_job(), {"portrait": "review"})
        self.recordings.assert_called_once()
        self.assertEqual(self.recordings.call_args.args[3], {"aliases": [], "works": []})
        self.assertEqual(self.run_job(), {"status": "idle"})
        self.artist_match.assert_not_called()
        again.assert_not_called()
        request.assert_called_once()

    @patch.object(repair, "request_recommendation_json")
    def test_verified_profile_installs_portrait_with_empty_model_works(self, request):
        self.config.DAEMON["apple_metadata_llm"] = True
        self.artist_match.return_value = None
        request.return_value = {"aliases": [], "works": []}
        self.recordings.return_value = Match("https://music.apple.com/cn/artist/456", "portrait", assisted=True)
        self.assertEqual(self.run_job()["portrait"], "repaired_llm")
        self.assertEqual(ReviewTask.get_by_id(self.artist_task.id).status, "confirmed")
        self.assertTrue(Path(Artist.get_by_id(self.artist.id).get_info()["largeImageUrl"]).is_file())

    @patch.object(repair, "request_recommendation_json")
    def test_hints_budget_and_indeterminate_requests(self, request):
        request.side_effect = [OpenAIRecommendationError("full", reason="budget"),
                               OpenAIRecommendationError("interrupted", reason="network")]
        for _ in range(2):
            with self.assertRaises(OpenAIRecommendationError):
                repair._search_hints(self.config, self.artist, [self.track])
        self.assertEqual(repair._search_hints(self.config, self.artist, [self.track]), {})
        self.assertEqual(request.call_count, 2)

    def test_disabled_and_concurrent_jobs_do_not_query_apple(self) -> None:
        self.config.DAEMON["apple_metadata_repair"] = False
        self.assertEqual(self.run_job(), {"status": "disabled"})
        self.config.DAEMON["apple_metadata_repair"] = True
        with recommendation_lease("apple-metadata-repair"):
            self.assertEqual(self.run_job(), {"status": "busy"})
        self.album_match.assert_not_called()
        self.artist_match.assert_not_called()

    def test_backlog_is_bounded_and_only_empty_album_slice_is_scanned_once(self) -> None:
        self.config.DAEMON["apple_metadata_batch_size"] = 3
        self.artist_match.return_value = None
        for i in range(4):
            ReviewTask.create(artist=Artist.create(name=f"Singer {i}"), task_type="metadata_review",
                              reason="missing_image", status="pending")
        with patch.object(repair, "_choose_album", return_value=None) as choose:
            self.assertEqual(self.run_job(), {"portrait": {"review": 3}})
            choose.assert_called_once()
            self.assertEqual(self.run_job(), {"portrait": {"review": 2}})
            self.assertEqual(self.run_job(), {"status": "idle"})
        self.assertEqual(len({c.args[1].id for c in self.artist_match.call_args_list}), 5)

    def test_album_batch_advances_without_repeating_unmatched_releases(self) -> None:
        self.config.DAEMON["apple_metadata_batch_size"] = 2
        self.album_match.return_value = None
        for i in range(2):
            Album.create(name=f"Album {i}", artist=self.artist)
        self.assertEqual(self.run_job()["album"], {"review": 2})
        self.assertEqual(self.run_job(), {"album": "review"})
        self.assertEqual(self.run_job(), {"status": "idle"})
        self.assertEqual(len({c.args[1].id for c in self.album_match.call_args_list}), 3)

    def test_batch_stops_after_provider_rejection(self) -> None:
        self.artist_match.side_effect = OpenAIRecommendationError("full", reason="budget")
        for i in range(3):
            ReviewTask.create(artist=Artist.create(name=f"Singer {i}"), task_type="metadata_review",
                              reason="missing_image", status="pending")
        self.assertEqual(self.run_job(), {"album": "repaired", "portrait": "llm_budget"})
        self.artist_match.assert_called_once()

    def test_parallel_pair_runs_distinct_jobs_under_one_lease(self) -> None:
        rendezvous = Barrier(2, timeout=5)
        threads = set()

        def process(config, root, candidate, kind, cooling):
            threads.add(get_ident())
            rendezvous.wait()
            return ("album" if isinstance(candidate, Album) else "portrait", "review")

        with patch.object(repair, "SqliteDatabase", type(None)), \
                patch.object(repair, "_repair_one", side_effect=process):
            self.assertEqual(self.run_job(), {"album": "review", "portrait": "review"})
        self.assertEqual(len(threads), 2)

    @patch.object(repair, "request_recommendation_json")
    def test_llm_uncertain_or_interrupted_never_repeats_a_paid_attempt(self, request: Mock) -> None:
        data = {"kind": "artist", "names": ["a", "b"]}
        request.return_value = {"decision": "unsure"}
        self.assertFalse(repair._check_names(self.config, data))
        self.assertFalse(repair._check_names(self.config, data))
        request.assert_called_once()
        self.assertEqual(request.call_args.kwargs["workload"], "metadata_match")
        data["names"] = ["c", "d"]
        request.side_effect = OpenAIRecommendationError("unknown", reason="network")
        with self.assertRaises(OpenAIRecommendationError):
            repair._check_names(self.config, data)
        self.assertFalse(repair._check_names(self.config, data))
        self.assertEqual(request.call_count, 2)

    @patch.object(repair, "request_recommendation_json")
    def test_budget_pause_allows_retry_after_reset(self, request: Mock) -> None:
        data = {"kind": "artist", "names": ["甲", "A"]}
        request.side_effect = [OpenAIRecommendationError("paused", reason="budget"),
                               {"decision": "same"}]
        with self.assertRaises(OpenAIRecommendationError):
            repair._check_names(self.config, data)
        self.assertTrue(repair._check_names(self.config, data))
        self.assertTrue(repair._check_names(self.config, data))
        self.assertEqual(request.call_count, 2)
