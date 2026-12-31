"""Real Flask dispatch with a disposable database and synthetic protocol vectors."""
from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import requests

from supysonic import recognition_library as library
from supysonic.api import recognition
from supysonic.db import Album, Artist, Folder, RatingTrack, StarredTrack, Track, TrackArtist, User
from supysonic.server._gevent_handler import EmosonicWebSocketHandler
from ..testbase import TestBase
from .recognition_vectors import invalid_wavs, wav


PATH = "/rest/recognizeSong.view"
AUTH = {"u": "alice", "p": "Alic3", "c": "tests", "f": "json", "v": "1.12.0"}
HIT = {"title": "音乐", "artist": "测试", "album": "Original", "trackDurationMs": 180000,
       "isrc": "USABC1201234", "appleMusicTrackId": "321"}


def outcome(response):
    return response.get_json()["subsonic-response"]["songRecognition"]


def oracle(match=None):
    return {"ok": True, "status": "matched" if match is not None else "no_match",
            "provider": "shazam", "elapsedMs": 13, "match": match}


def fake_response(status=200, payload=None):
    response = requests.Response()
    response.status_code = status
    response._content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    response._content_consumed = True
    return response


class RecognitionTest(TestBase):
    __with_api__ = True

    def setUp(self):
        super().setUp()
        self.app = self.client.application
        self.app.config["ALBUM_DISCOVERY"]["oracle_url"] = "https://test.invalid"
        self.cfg = self.app.config["AUDIO_RECOGNITION"]
        self.assertIs(self.cfg["enabled"], False)
        self.cfg.update(enabled=True, oracle_recognize_url="https://test.invalid/api/recognize",
                        requests_per_minute=120)
        self.data = wav()
        self.secret = self.mock(recognition, "load_oracle_access_token", return_value="test-only")
        self.post = self.mock(requests.Session, "post", return_value=fake_response(200, oracle()))
        self.root = Folder.create(root=True, name="Temp", path=self.config.WEBAPP["cache_dir"])
        self.artist = Artist.create(name="测试")
        self.album = Album.create(name="Original", artist=self.artist)
        self.ids = {}
        self.number = 0

    def mock(self, obj, name, **kwargs):
        mock = patch.object(obj, name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def tearDown(self):
        limiter = self.app.extensions.get("recognition_limit")
        if limiter and limiter.executor:
            limiter.executor.shutdown()
        super().tearDown()

    def track(self, title="音乐", *, artist=None, album=None, bitrate=320, duration=180,
              isrc="USABC1201234", song_id="321", missing=False):
        self.number += 1
        path = Path(self.root.path, f"{self.number}.flac")
        if not missing:
            path.write_bytes(b"fixture")
        self.ids[str(path)] = (song_id, isrc)
        return Track.create(title=title, disc=1, number=self.number, album=album or self.album,
                            duration=duration, bitrate=bitrate, artist=artist or self.artist,
                            path=str(path), last_modification=1, root_folder=self.root, folder=self.root)

    def issue(self, data=None, auth=AUTH, content_type="audio/wav", **kwargs):
        return self.client.post(PATH, query_string=auth, data=self.data if data is None else data,
                                content_type=content_type, **kwargs)

    def hit(self, match=HIT, auth=AUTH):
        self.post.return_value = fake_response(200, oracle(match))
        with patch.object(library, "_recording_ids", side_effect=self.ids.get) as tags:
            result = outcome(self.issue(auth=auth))
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["recognized"], match)
        self.assertLessEqual(tags.call_count, library.MAX_TAG_READS)
        return result

    def test_authentication_method_and_multipart_never_parse_uploads(self):
        with patch("werkzeug.wrappers.Request._load_form_data", side_effect=AssertionError), \
                patch.object(recognition, "_audio", side_effect=AssertionError):
            for method in ("GET", "HEAD", "OPTIONS", "PATCH", "PUT", "DELETE", "TRACE"):
                response = self.client.open(PATH, method=method, data=b"unused")
                self.assertEqual(response.status_code, 405)
                if method == "HEAD":
                    self.assertEqual(response.data, b"")
            invalid = self.issue(auth=dict(AUTH, p="wrong"), content_type="multipart/form-data")
            self.assertEqual(invalid.json["subsonic-response"]["error"]["code"], 40)
            self.assertEqual(self.issue(auth={}).json["subsonic-response"]["error"]["code"], 10)
        with patch("werkzeug.wrappers.Request._load_form_data", side_effect=AssertionError):
            self.assertEqual(self.issue(content_type="multipart/form-data").status_code, 400)
        self.post.assert_not_called()
        old = self.client.post("/rest/unregistered.view", query_string=AUTH)
        self.assertEqual(old.status_code, 404)
        self.assertEqual(old.json["subsonic-response"]["error"]["message"], "Unknown method")

    def test_local_invalid_inputs_do_not_reach_oracle(self):
        invalid = {"status": "invalid_audio", "code": "invalid_audio"}
        with patch("tempfile.TemporaryFile", side_effect=AssertionError):
            for name, data in invalid_wavs():
                with self.subTest(name=name):
                    response = self.issue(data=data)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(outcome(response), invalid)
            for attempt in ("", "0", "-1", "01", " 4", "1, 2", "4"):
                response = self.issue(headers={"X-Recognition-Attempt": attempt})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(outcome(response), invalid)
            self.assertEqual(outcome(self.issue(headers={"Content-Encoding": "gzip"})), invalid)
            self.assertEqual(outcome(self.issue(content_type="application/json")), invalid)
        self.post.assert_not_called()

    def test_dedicated_worker_reuses_auth_and_rejects_other_routes_or_schema(self):
        from playhouse.pool import PooledSqliteDatabase

        from supysonic.config import IniConfig
        from supysonic.db import Meta, db
        from supysonic.server._recognition import create_application

        cfg = IniConfig([])
        cfg.BASE["database_uri"] = "mysql+pool://test.invalid/music"
        # The web factory may reuse a cookie key cached by a previous test.
        Meta.get_or_create(key="cookies_secret", defaults={"value": "dGVzdA=="})
        original = db.obj
        pool = PooledSqliteDatabase(original.database, max_connections=2)
        original.close()
        try:
            with patch("playhouse.db_url.connect", return_value=pool) as connect, \
                    patch("supysonic.db.init_database", side_effect=AssertionError), \
                    patch("supysonic.web.create_application", side_effect=AssertionError):
                app = create_application(cfg)
                self.assertEqual(connect.call_args.kwargs["max_connections"], 2)
                client = app.test_client()
                for path in ("/rest/ping.view", "/rest/stream.view", "/emo/ws/", "/"):
                    self.assertEqual(client.get(path, query_string=AUTH).status_code, 404)
                self.assertEqual(client.get(PATH).status_code, 405)
                response = client.post(PATH)
                self.assertEqual(response.json["subsonic-response"]["error"]["code"], 10)
                response = client.post(PATH, query_string=AUTH, data=self.data,
                                       content_type="audio/wav", headers={"X-Request-ID": "client"})
                self.assertEqual(outcome(response)["code"], "disabled")
                self.assertNotEqual(response.headers["X-Request-ID"], "client")
                self.assertFalse(pool._in_use)
                with pool.connection_context():
                    Meta.update(value="00000000").where(Meta.key == "schema_version").execute()
                with self.assertRaisesRegex(RuntimeError, "schema"):
                    create_application(cfg)
                self.assertFalse(pool._in_use)
                self.post.assert_not_called()
        finally:
            pool.close_all()
            db.initialize(original)
            db.connect()

    def test_stream_limit_declared_missing_or_understated(self):
        self.cfg["max_upload_bytes"] = 2**30
        for declared in ("600000", None, "10"):
            stream = BytesIO(b"x" * 700000)
            response = self.issue(environ_overrides={"wsgi.input": stream,
                                  "wsgi.input_terminated": True, "CONTENT_LENGTH": declared})
            self.assertEqual(response.status_code, 413)
            self.assertEqual(outcome(response), {"status": "invalid_audio", "code": "payload_too_large"})
            self.assertEqual(stream.tell(), 0 if declared == "600000" else 524289)
        self.cfg["max_upload_bytes"] = 1024
        self.assertEqual(self.issue().status_code, 413)
        self.post.assert_not_called()

    def test_disabled_missing_config_insecure_or_missing_access_key(self):
        self.cfg["enabled"] = False
        self.assertEqual(outcome(self.issue())["code"], "disabled")
        self.cfg["enabled"] = True
        for url in ("", "http://example.org/api/recognize", "https://example.org/api/recognize?q=test",
                    "https://example.org/other", "https://bad@example.org/api/recognize"):
            self.cfg["oracle_recognize_url"] = url
            self.assertEqual(outcome(self.issue())["code"], "not_configured")
        self.cfg["oracle_recognize_url"] = "https://example.org/api/recognize"
        self.assertEqual(outcome(self.issue())["code"], "not_configured")
        self.secret.assert_not_called()
        self.cfg["oracle_access_token_file"] = "/test/only"
        self.secret.return_value = None
        self.assertEqual(outcome(self.issue())["code"], "not_configured")
        self.post.assert_not_called()

    def test_forward_only_verified_bytes_and_fresh_ids_and_no_library_on_miss(self):
        ids = set()
        with patch.object(recognition, "match_library", side_effect=AssertionError) as lookup:
            for samples, attempt in ((32000, None), (64000, "1"), (128000, "2"),
                                     (192000, "3"), (240000, None)):
                headers = {"X-Request-ID": "discarded"}
                if attempt:
                    headers["X-Recognition-Attempt"] = attempt
                data = wav(samples)
                response = self.issue(data, headers=headers)
                self.assertEqual(outcome(response), {"status": "no_match", "provider": "shazam"})
                request_id = response.headers["X-Request-ID"]
                self.assertNotIn(request_id, ids | {"discarded"})
                ids.add(request_id)
                args, kwargs = self.post.call_args
                self.assertEqual(args, (self.cfg["oracle_recognize_url"],))
                self.assertFalse(kwargs["allow_redirects"])
                self.assertLess(kwargs["timeout"], 10)
                self.assertEqual(kwargs["data"], data)
                self.assertEqual(kwargs["headers"], {**headers, "X-Request-ID": request_id,
                                 "Content-Type": "audio/wav", "Authorization": "Bearer test-only",
                                 "Accept-Encoding": "identity"})
            self.assertEqual(self.post.call_count, len(ids))
            lookup.assert_not_called()

    def test_exact_error_mapping_including_bare_413_and_no_retries(self):
        cases = [
            (401, b"private", "unavailable", "oracle_unauthorized"),
            (403, {"code": "unauthorized"}, "unavailable", "oracle_unauthorized"),
            (503, {"code": "provider_disabled"}, "unavailable", "provider_disabled"),
            (503, {"code": "busy"}, "busy", "oracle_busy"),
            (429, {"code": "upstream_rate_limited"}, "rate_limited", "upstream_rate_limited"),
            (504, {"code": "upstream_timeout"}, "timeout", "upstream_timeout"),
            (502, {"code": "upstream_error"}, "upstream_error", "upstream_error"),
            (500, b"private", "upstream_error", "upstream_error"),
            (307, b"redirect", "upstream_error", "upstream_error"),
            (400, {"code": "invalid_audio"}, "invalid_audio", "invalid_audio"),
            (413, {"code": "payload_too_large"}, "invalid_audio", "payload_too_large"),
            (413, b"nginx", "invalid_audio", "payload_too_large"),
        ]
        for http, body, status, code in cases:
            with self.subTest(http=http, code=code):
                if isinstance(body, dict):
                    body["ok"] = False
                self.post.return_value = fake_response(http, body)
                response = self.issue()
                self.assertEqual(response.status_code, http if http in (400, 413) else 200)
                self.assertEqual(outcome(response), {"status": status, "code": code})
        self.post.side_effect = requests.Timeout()
        self.assertEqual(outcome(self.issue())["code"], "proxy_timeout")
        self.post.side_effect = requests.ConnectionError()
        self.assertEqual(outcome(self.issue())["code"], "oracle_unreachable")
        self.assertEqual(self.post.call_count, len(cases) + 2)

    def test_protocol_failures_never_become_negative_results(self):
        for payload in (b"<html>", b"x" * 65537, {}, [], dict(oracle(), ok=False),
                        dict(oracle(), elapsedMs=True), dict(oracle(), status="unexpected"),
                        dict(oracle(), match={}), dict(oracle(), provider=""), oracle({}),
                        oracle(dict(HIT, title=" ")), oracle(dict(HIT, isrc=123)),
                        oracle(dict(HIT, releaseYear=1.2)), oracle(dict(HIT, trackDurationMs=True)),
                        oracle(dict(HIT, matchOffsetSec=float("nan")))):
            self.post.return_value = fake_response(200, payload)
            self.assertEqual(outcome(self.issue())["code"], "invalid_response")
        minimal = {"title": "Not here", "artist": "Unknown"}
        self.assertEqual(self.hit(minimal), dict(library.empty_groups(), recognized=minimal,
                                                libraryStatus="ok", status="matched", provider="shazam"))

    def test_no_query_request_body_or_provider_errors_in_logs(self):
        marker = "SYNTHETIC_MARKER"
        headers = {"X-Request-ID": marker}
        auth = dict(AUTH, c=marker)
        with self.assertLogs("supysonic", "INFO") as logs:
            ok = self.issue(auth=auth, headers=headers)
            bad = self.issue(auth=dict(auth, u=marker, p=marker), headers=headers)
            large = self.issue(b"0" * 524289, auth=auth, headers=headers)
            self.post.side_effect = RuntimeError(marker)
            err = self.issue(auth=auth, headers=headers)
        self.assertEqual(outcome(err)["code"], "upstream_error")
        lines = "\n".join(logs.output)
        for response in (ok, bad, large, err):
            self.assertIn(response.headers["X-Request-ID"], lines)
        self.assertNotIn(marker, lines)
        self.assertNotIn("test-only", lines)
        handler = SimpleNamespace(path="/rest/%72ecognizeSong.view?c=" + marker, command="POST",
                                  _orig_status="200 OK", response_length=1,
                                  time_finish=0, client_address=("127.0.0.1", 1))
        self.assertNotIn(marker, EmosonicWebSocketHandler.format_request(handler))

    def test_one_slot_held_until_overdue_worker_finishes_and_rate_limit(self):
        self.cfg.update(max_concurrent=1, timeout_seconds=0.25, requests_per_minute=1)
        release = Event()
        self.post.side_effect = lambda *args, **kw: release.wait(5) and fake_response(200, oracle())
        start = perf_counter()
        try:
            self.assertEqual(outcome(self.issue())["code"], "proxy_timeout")
            self.assertLess(perf_counter() - start, 1)
            self.assertEqual(outcome(self.issue())["code"], "proxy_busy")
        finally:
            release.set()
        limit = self.app.extensions["recognition_limit"]
        self.assertTrue(limit.slots.acquire(timeout=2))
        limit.slots.release()
        self.assertEqual(outcome(self.issue())["code"], "proxy_rate_limited")
        self.post.assert_called_once()

    def test_grouping_version_conflict_apple_id_missing_tags_and_duration(self):
        original = self.track()
        apple_only = self.track(isrc=None, bitrate=256)
        selected = self.track(album=Album.create(artist=self.artist, name="精选集"), bitrate=900)
        conflict = self.track(isrc="USABC1201235")
        other_take = self.track(duration=230)
        missing = self.track(isrc=None, song_id=None)
        self.track(missing=True)
        for suffix in ("Live", "伴奏", "Acoustic", "Remix", "重录版"):
            self.track("音樂 (" + suffix + ")")
        result = self.hit()
        self.assertEqual(result["libraryStatus"], "ok")
        self.assertEqual([song["id"] for song in result["exactMatches"]],
                         [str(t.id) for t in (original, apple_only, selected)])
        self.assertCountEqual([song["id"] for song in result["possibleMatches"]],
                              [str(t.id) for t in (conflict, other_take, missing)])
        self.assertEqual(len(result["alternateMatches"]), 5)
        self.assertIsNone(result["artistMatches"])

    def test_artist_alias_joint_credits_case_width_and_target_live(self):
        alias = Artist.create(name="A-B", real_artist=self.artist)
        guest = Artist.create(name="Guest")
        proper = self.track("音樂 (Live)", artist=alias)
        TrackArtist.create(track_id=proper, artist_id=guest, position=2)
        self.track("音樂 (Live)", artist=alias)
        self.track("音乐", artist=guest)
        studio = self.track()
        TrackArtist.create(track_id=studio, artist_id=guest, position=2)
        result = self.hit(dict(HIT, artist="Ａ-ｂ & guest", album="巡迴演唱會"))
        self.assertEqual([r["id"] for r in result["exactMatches"]], [str(proper.id)])
        self.assertEqual([r["id"] for r in result["alternateMatches"]], [str(studio.id)])
        self.assertIsNone(result["artistMatches"])

    def test_translation_requires_strong_identity_and_compatible_version(self):
        single = Album.create(name="白色蜉蝣 - Single", artist=self.artist)
        proper = self.track("白色蜉蝣", album=single, duration=191, song_id=None)
        proper.year = 2023
        proper.save()
        self.track("不相关", album=single, duration=191, isrc="USABC1201235")
        self.track("另一首", album=single, duration=191, isrc=None, song_id=None)
        self.track("白色蜉蝣 (Live)", album=single, duration=191)
        self.track("白色蜉蝣", album=single, duration=195)
        match = dict(HIT, title="shiroiro kagerou", album="shiroiro kagerou - Single",
                     trackDurationMs=191000)
        for sample in (match, dict(match, trackDurationMs=None, releaseYear=2023)):
            result = self.hit(sample)
            self.assertEqual([s["id"] for s in result["exactMatches"]], [str(proper.id)])
            self.assertEqual(result["possibleMatches"], [])
            self.assertEqual(result["alternateMatches"], [])
            self.assertNotIn(str(proper.id), [s["id"] for s in result["artistMatches"]["songs"]])

    def test_translation_only_after_title_miss_and_with_a_narrowing_signal(self):
        target = self.track("本地名字", isrc=None)
        translated = dict(HIT, title="Other name", trackDurationMs=None)
        self.assertEqual(self.hit(translated)["exactMatches"][0]["id"], str(target.id))
        with patch.object(library, "_recording_ids", side_effect=AssertionError):
            for sample in (dict(translated, album="Different"),
                           dict(translated, isrc=None, appleMusicTrackId=None)):
                self.post.return_value = fake_response(200, oracle(sample))
                result = outcome(self.issue())
                self.assertEqual(result["libraryStatus"], "ok")
                self.assertEqual(result["exactMatches"], [])
                self.assertEqual(result["artistMatches"]["songs"][0]["id"], str(target.id))
        canonical = self.track("Other name", song_id=None, isrc=None)
        result = self.hit(translated)
        self.assertEqual(result["exactMatches"], [])
        self.assertEqual(result["possibleMatches"][0]["id"], str(canonical.id))

    def test_translation_respects_guest_credits_and_bounded_tag_reads(self):
        guest = Artist.create(name="Guest")
        proper = self.track("本地曲目", bitrate=1024)
        TrackArtist.create(track_id=proper, artist_id=guest, position=2)
        self.track("无合作署名", bitrate=1024)
        for i in range(35):
            t = self.track("其他" + str(i), isrc="USABC1201235")
            TrackArtist.create(track_id=t, artist_id=guest, position=2)
        with patch.object(library, "_file", wraps=library._file) as files:
            result = self.hit(dict(HIT, title="Translated", artist="测试 & Guest"))
        self.assertLessEqual(files.call_count, library.MAX_FILE_CHECKS)
        self.assertEqual([s["id"] for s in result["exactMatches"]], [str(proper.id)])
        self.assertEqual(result["possibleMatches"], [])

    def test_20_songs_shared_library_account_specific_star_rating_and_read_cap(self):
        top = self.track(bitrate=900)
        alice = User.get(User.name == "alice")
        StarredTrack.create(user=alice, starred=top)
        RatingTrack.create(user=alice, rated=top, rating=5)
        for i in range(5):
            self.track(bitrate=700)
            self.track(isrc=None, song_id=None, bitrate=600)
            self.track("音乐 (Live)", bitrate=500)
            self.track("其他" + str(i))
        for i in range(80):
            self.track(bitrate=100)
        with patch.object(library, "_file", wraps=library._file) as files:
            result = self.hit()
            self.assertLessEqual(files.call_count, library.MAX_FILE_CHECKS)
        first = result["exactMatches"][0]
        self.assertIn("starred", first)
        self.assertEqual(first["userRating"], 5)
        bob = self.hit(auth=dict(AUTH, u="bob", p="B0b"))["exactMatches"][0]
        self.assertEqual(first["id"], bob["id"])
        self.assertNotIn("starred", bob)
        self.assertNotIn("userRating", bob)
        groups = [result[key] for key in ("exactMatches", "possibleMatches", "alternateMatches")]
        groups.append(result["artistMatches"]["songs"])
        self.assertEqual([len(group) for group in groups], [5] * 4)
        self.assertEqual(len({song["id"] for group in groups for song in group}), 20)

    def test_slow_or_failed_matching_never_partially_exposes_a_group(self):
        self.track()
        self.cfg.update(max_concurrent=1, timeout_seconds=0.25)
        self.post.return_value = fake_response(200, oracle(HIT))
        self.issue()
        for name in ("_file", "_artist_groups", "serialize_track_child"):
            release = Event()
            entered = Event()

            def delay(*args, **kwargs):
                entered.set()
                release.wait(3)
                raise RuntimeError("unavailable")

            try:
                with patch.object(library, name, delay):
                    start = perf_counter()
                    result = outcome(self.issue())
                    self.assertTrue(entered.is_set())
                    self.assertLess(perf_counter() - start, 1)
                    self.assertEqual(result, dict(library.empty_groups(), recognized=HIT,
                                     libraryStatus="unavailable", status="matched", provider="shazam"))
            finally:
                release.set()
                limit = self.app.extensions["recognition_limit"]
                self.assertTrue(limit.slots.acquire(timeout=2))
                limit.slots.release()
