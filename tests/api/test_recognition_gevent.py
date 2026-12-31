"""Exercise the production patched gevent and request connection lifecycle."""
import unittest


class RecognitionGeventTest(unittest.TestCase):
    def test_slow_recognition_leaves_browse_and_stream_available(self):
        from ..base.test_gevent_runtime import GeventRuntimeTestCase

        output = GeventRuntimeTestCase().run_isolated("""
            import os, sys
            if sys.platform == "win32":
                # Match Linux's libev backend. Windows libuv 26.5.0 fails
                # while closing a socket in this isolated environment.
                os.environ["GEVENT_LOOP"] = "libev-cext"
            from supysonic.server.gevent import GeventServer
            GeventServer.prepare_runtime()
            from tests.api.test_recognition_gevent import exercise
            exercise()
        """)
        self.assertIn("connections=0,0,0", output)


def exercise():
    from io import StringIO
    from pathlib import Path
    from threading import get_native_id
    from time import perf_counter
    from unittest.mock import patch

    import gevent
    from gevent import monkey
    from gevent.event import Event
    from gevent.pywsgi import WSGIServer
    from playhouse.pool import PooledSqliteDatabase
    import requests

    from supysonic import recognition_library as library
    from supysonic.api import recognition
    from supysonic.db import close_connection, db, open_connection
    from supysonic.server._gevent_handler import EmosonicWebSocketHandler
    from .test_recognition import AUTH, HIT, PATH, RecognitionTest
    from .recognition_vectors import wav

    case = RecognitionTest()
    # The fixture's normal requests mock would hide real loopback POSTs.
    case.mock = lambda *args, **kw: None
    case.setUp()
    track = case.track()
    app = case.app
    app.testing = False
    case.cfg.update(timeout_seconds=2, max_concurrent=2)
    database_file = db.database
    db.close()
    pool = PooledSqliteDatabase(database_file, max_connections=12, timeout=4)
    db.initialize(pool)

    @app.before_request
    def open_request():
        open_connection()

    app.teardown_request(lambda exc: close_connection())
    output = StringIO()
    server = WSGIServer(("127.0.0.1", 0), app, handler_class=EmosonicWebSocketHandler,
                        log=output, error_log=output)
    server.start()
    url = "http://127.0.0.1:" + str(server.server_port)
    entered, release = Event(), Event()
    calls = []

    def slow_upstream(*args):
        calls.append(1)
        if len(calls) == 2:
            entered.set()
        assert release.wait(timeout=5)
        return {"status": "matched", "provider": "shazam", "recognized": HIT}

    def recognize():
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(url + PATH, params=dict(AUTH, c="PRIVATE-MARKER"),
                                   data=wav(), headers={"Content-Type": "audio/wav"}, timeout=6)
            return response.json()["subsonic-response"]["songRecognition"]

    def browse():
        with requests.Session() as client:
            client.trust_env = False
            folders = client.get(url + "/rest/getMusicFolders.view", params=AUTH, timeout=1)
            assert folders.json()["subsonic-response"]["musicFolders"]["musicFolder"]
            streamed = client.get(url + "/rest/stream.view", params=dict(AUTH, id=str(track.id)),
                                  headers={"Range": "bytes=0-1"}, timeout=1)
            assert streamed.status_code == 206 and streamed.content == b"fi"

    hub_thread = get_native_id()
    hub_loop = gevent.get_hub().loop
    opened = Event()
    file_guard = monkey.get_original("_thread", "allocate_lock")()
    file_guard.acquire()

    def slow_file(path, tags):
        assert get_native_id() != hub_thread
        hub_loop.run_callback_threadsafe(opened.set)
        assert file_guard.acquire(timeout=4)
        return Path(path).stat().st_size, None, None

    try:
        with patch.object(recognition, "_forward", slow_upstream), \
                patch.object(recognition, "load_oracle_access_token", return_value="test-only"), \
                patch.object(library, "_recording_ids", side_effect=case.ids.get):
            counts = [len(pool._in_use)]
            first = gevent.spawn(recognize)
            second = gevent.spawn(recognize)
            assert entered.wait(timeout=4), output.getvalue()
            counts.append(len(pool._in_use))
            assert recognize()["code"] == "proxy_busy"
            start = perf_counter()
            browse()
            browse_time = perf_counter() - start
            assert not first.ready() and not second.ready()
            release.set()
            for job in (first, second):
                result = job.get(timeout=5)
                assert result["exactMatches"][0]["id"] == str(track.id), result
            counts.append(len(pool._in_use))
            assert counts == [0, 0, 0], counts
            print("connections=" + ",".join(map(str, counts)), "browse_stream_ms=", round(browse_time * 1000))

            case.cfg["timeout_seconds"] = 0.4
            with patch.object(library, "_file", slow_file):
                slow = gevent.spawn(recognize)
                assert opened.wait(timeout=2), output.getvalue()
                browse()
                result = slow.get(timeout=1)
                assert result["libraryStatus"] == "unavailable"
                assert len(pool._in_use) == 1
                file_guard.release()
                with gevent.Timeout(2):
                    while pool._in_use:
                        gevent.sleep(0.01)
            assert recognize()["libraryStatus"] == "ok"
            assert "PRIVATE-MARKER" not in output.getvalue()
            assert len(pool._in_use) == 0
            assert len(calls) == 4
    finally:
        release.set()
        if file_guard.locked():
            file_guard.release()
        server.stop()
        pool.close_all()
        case.tearDown()
