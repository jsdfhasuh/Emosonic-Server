"""Opt-in loopback integration with Oracle's real Flask route and a fake engine.

python -B -m tests.api.recognition_interop PATH_TO_APPLE_MUSIC_DOWNLOADER HTTP_JSON
"""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from threading import Thread
from unittest.mock import patch

from flask import Flask, request
import requests
from werkzeug.serving import WSGIRequestHandler, make_server

from supysonic.api import recognition
from supysonic.db import Album, Artist, Folder, Track, close_connection, open_connection
from ..testbase import TestBase
from .recognition_vectors import wav


class _Quiet(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


@contextmanager
def _serve(app):
    with make_server("127.0.0.1", 0, app, request_handler=_Quiet) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield "http://127.0.0.1:" + str(server.server_port)
        finally:
            server.shutdown()
            thread.join()


class _Engine:
    provider = "shazam"
    match = None
    calls = 0

    def fingerprint(self, audio):
        assert audio == wav()
        return "synthetic"

    async def lookup(self, signature):
        assert signature == "synthetic"
        self.calls += 1
        return self.match


def capture(oracle_root: Path) -> dict:
    sys.path.insert(0, str(oracle_root.resolve(strict=True)))
    from webapp.recognition import registerRecognition

    oracle = Flask("recognition-test")
    engine = _Engine()
    registerRecognition(oracle, "loopback-test", enabled=True, engine=engine)
    fixture = TestBase()
    fixture.__with_api__ = True
    fixture.setUp()
    proxy = fixture.client.application
    proxy.testing = False

    @proxy.before_request
    def connect():
        open_connection()

    proxy.teardown_request(lambda exc: close_connection())
    observed = {}

    @oracle.after_request
    def collect(response):
        assert request.query_string == b""
        assert request.headers["X-Recognition-Attempt"] == "1"
        assert request.headers["Authorization"] == "Bearer loopback-test"
        observed[request.headers["X-Request-ID"]] = response.get_json()
        return response

    cfg = proxy.config["AUDIO_RECOGNITION"]
    proxy.config["ALBUM_DISCOVERY"]["oracle_url"] = "https://test.invalid"
    cfg.update(enabled=True, oracle_recognize_url="https://test.invalid/api/recognize")
    output = {}
    track_ids = {}
    tags = ("321", "USABC1201234")
    try:
        with _serve(oracle) as oracle_url, _serve(proxy) as proxy_url, requests.Session() as client:
            client.trust_env = False
            send = recognition._forward

            def forward(url, *args):
                assert url == "https://test.invalid/api/recognize"
                return send(oracle_url + "/api/recognize", *args)

            def record(name, expected, *, data=None, method="POST", auth=True, old=False):
                response = client.request(
                    method, proxy_url + ("/rest/unregistered.view" if old else "/rest/recognizeSong.view"),
                    params={"u": "alice", "p": "Alic3" if auth else "bad", "f": "json",
                            "v": "1.12.0", "c": "tests"},
                    headers={"X-Recognition-Attempt": "1", "X-Request-ID": "ignored",
                             "Content-Type": "audio/wav"},
                    data=wav() if data is None else data, timeout=10,
                )
                assert response.status_code == expected, (name, response.status_code)
                headers = {k: response.headers[k] for k in ("Content-Type", "X-Request-ID")}
                assert (headers["X-Request-ID"] == "ignored") == old
                output[name] = {"status": expected, "headers": headers,
                                "body": response.content.decode("utf-8")}
                if headers["X-Request-ID"] in observed:
                    payload = observed[headers["X-Request-ID"]]
                    actual = response.json()["subsonic-response"]["songRecognition"]
                    assert payload["status"] == actual["status"]
                    assert payload["match"] == actual.get("recognized")
                    return actual

            with patch.object(recognition, "_forward", forward), \
                    patch.object(recognition, "load_oracle_access_token", return_value="loopback-test"), \
                    patch("supysonic.recognition_library._recording_ids",
                          side_effect=lambda path: track_ids.get(path, (None, None))):
                assert record("no_match", 200)["status"] == "no_match"
                engine.match = {"title": "测试曲目", "artist": "示例艺人", "album": "示例专辑",
                                "trackDurationMs": 180000, "isrc": tags[1], "appleMusicTrackId": tags[0]}
                empty = record("empty", 200)
                assert empty["libraryStatus"] == "ok" and empty["artistMatches"] is None
                root = Folder.create(root=True, name="Temp", path=fixture.config.WEBAPP["cache_dir"])
                artist = Artist.create(name="示例艺人")
                album = Album.create(name="示例专辑", artist=artist)
                path = Path(root.path, "example.flac")
                path.write_bytes(b"fixture placeholder")
                track = Track.create(title="测试曲目", disc=1, number=1, album=album, duration=180,
                                     bitrate=320, artist=artist, path=str(path), last_modification=1,
                                     root_folder=root, folder=root)
                track_ids[str(path)] = tags
                assert len(record("single", 200)["exactMatches"]) == 1
                track_ids[str(path)] = (tags[0], "USABC1201235")
                assert len(record("conflict", 200)["possibleMatches"]) == 1
                track.title = "测试曲目 (Live)"
                track.save()
                assert len(record("alternate", 200)["alternateMatches"]) == 1
                track.title = "另一首歌"
                track.save()
                assert len(record("artist", 200)["artistMatches"]["songs"]) == 1
                with patch.object(recognition, "match_library", side_effect=TimeoutError):
                    assert record("unavailable", 200)["libraryStatus"] == "unavailable"
                record("invalid_audio", 400, data=b"bad")
                record("payload_too_large", 413, data=b"0" * 524289)
                record("unauthorized", 200, auth=False)
                cfg["enabled"] = False
                record("disabled", 200)
                record("method_not_allowed", 405, method="GET", data=b"")
                record("unknown_method", 404, old=True)
                assert engine.calls == len(observed) == 7
                assert len({row["headers"]["X-Request-ID"] for row in output.values()}) == len(output)
    finally:
        oracle.extensions["audio_recognition"].pool.shutdown()
        limiter = proxy.extensions.get("recognition_limit")
        if limiter and limiter.executor:
            limiter.executor.shutdown()
        fixture.tearDown()
    return output


if __name__ == "__main__":
    samples = capture(Path(sys.argv[1]))
    dest = Path(sys.argv[2])
    dest.parent.mkdir(exist_ok=True, parents=True)
    dest.write_text(json.dumps(samples, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Local HTTP cases:", ", ".join(samples))
