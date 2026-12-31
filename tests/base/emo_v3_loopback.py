"""Manual local-only V3 test server for the Flutter Socket.IO integration test.

Run python -B -m tests.base.emo_v3_loopback --directory <new-private-directory>.
The process prints the path to endpoint.json after an actual local speaker and
controller have registered. Create an empty STOP file in that directory to
finish. The process never reads a user's server config or fetches audio.
Use --legacy to exercise the archived r22 registration refusal in isolation.
"""

import argparse
import asyncio
from collections import Counter, deque
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from unittest.mock import patch

os.environ["EMO_SOCKETIO_ASYNC_MODE"] = "threading"

import requests
import socketio
from flask import request
from werkzeug.serving import WSGIRequestHandler, make_server

from player.src.emosonic_player.playback import Player
from player.src.emosonic_player.protocol import ProtocolClient
from supysonic.db import release_database
from supysonic.emo import ws
from supysonic.emo.ws import begin_shutdown
from supysonic.managers.user import UserManager
from supysonic.web import create_application
from tests.base.test_emo_v3 import VECTORS, msg
from tests.base.test_emo_v3_interop import Audio
from tests.testbase import TestConfig


def trace_requests():
    """Log only actions, revisions and error codes, never packet bodies or account IDs."""
    original = ws.EmoNamespace.on_message
    reply = ws._send

    def incoming(namespace, packet):
        if isinstance(packet, dict) and packet.get("action") in ("device.state.report", "sync.start"):
            p = packet.get("payload") or {}
            session = ws.state.get_session(request.sid) or {}
            peer = "speaker" if session.get("clientId") == "speaker" else "client"
            print(time.strftime("%H:%M:%S"), peer, packet["action"],
                  "full", "queue" in p, "seq", p.get("stateSeq"),
                  "playId", bool(p.get("playCommandId")), "commandId", bool(p.get("commandId")),
                  "queueRev", p.get("queueRev"), "intentRev", p.get("intentRev"),
                  "state", p.get("playbackStatus"), flush=True)
        return original(namespace, packet)

    def outgoing(sid, kind, action, p, *args):
        if p.get("planId"):
            print(time.strftime("%H:%M:%S"), "plan", ws._trace_id(p["planId"]), action,
                  "effectiveAtServerMs", p.get("effectiveAtServerMs"), flush=True)
        if action == "system.error" or (action == "system.ack" and p.get("action") == "sync.start"):
            session = ws.state.get_session(sid) or {}
            peer = "speaker" if session.get("clientId") == "speaker" else "client"
            print(time.strftime("%H:%M:%S"), peer, action, p.get("action"), p.get("code"),
                  p.get("status"), "retryMs", p.get("retryAfterMs"), flush=True)
        return reply(sid, kind, action, p, *args)

    return patch.object(ws.EmoNamespace, "on_message", incoming), patch.object(ws, "_send", outgoing)


class LoopbackHandler(WSGIRequestHandler):
    def run_wsgi(self):
        if not (self.path.startswith("/emo/ws") and
                self.headers.get("Upgrade", "").lower() == "websocket"):
            return super().run_wsgi()
        # simple-websocket owns the upgraded connection through close. Werkzeug
        # would otherwise try to send a second HTTP response after that close.
        self.close_connection = True
        self.environ = self.make_environ()

        def start_response(status, headers, exc_info=None):
            self.send_response(int(status.split()[0]))
            for key, value in headers:
                self.send_header(key, value)
            self.end_headers()
            return self.wfile.write

        response = self.server.app(self.environ, start_response)
        try:
            for row in response:
                self.wfile.write(row)
        finally:
            if hasattr(response, "close"):
                response.close()


class LocalSocket:
    """Threaded Socket.IO client adapter for environments without aiohttp."""

    def __init__(self):
        self.http = requests.Session()
        self.http.trust_env = False
        self.socket = socketio.Client(http_session=self.http, reconnection=False)
        self.loop = asyncio.get_running_loop()
        self.sent = deque()

    @property
    def connected(self):
        return self.socket.connected

    def on(self, name, handler, namespace):
        async def deliver(*args):
            if name == "message" and args:
                packet = args[0]
                action = packet["action"]
                if action == "queue.append":
                    counts = Counter(a for t, a in self.sent if time.monotonic() - t < 60)
                    print(time.strftime("%H:%M:%S"), "Before append, last 60s",
                          sum(counts.values()), dict(counts), flush=True)
            await handler(*args)

        def dispatch(*args):
            asyncio.run_coroutine_threadsafe(deliver(*args), self.loop)
        self.socket.on(name, handler=dispatch, namespace=namespace)

    async def connect(self, url, **kwargs):
        await asyncio.to_thread(self.socket.connect, url, transports=["polling"], **kwargs)

    async def emit(self, event, data, namespace):
        now = time.monotonic()
        while self.sent and self.sent[0][0] <= now - 60:
            self.sent.popleft()
        self.sent.append((now, data["action"]))
        await asyncio.to_thread(self.socket.emit, event, data, namespace=namespace)

    async def disconnect(self):
        try:
            await asyncio.to_thread(self.socket.disconnect)
        finally:
            self.http.close()


class LocalAudio(Audio):
    def __init__(self):
        super().__init__()
        self.events = asyncio.Queue()
        self.volume, self.muted = 40, False

    async def set_volume(self, volume):
        self.volume = volume

    async def set_mute(self, muted):
        self.muted = muted

    async def snapshot(self):
        return dict(await super().snapshot(), volume=self.volume, muted=self.muted)


def ready(folder, url, username, password, *, legacy=False):
    tmp = folder / "pending.json"
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(dict(url=url, username=username, password=password, legacy=legacy), f)
    tmp.chmod(0o600)
    tmp.replace(folder / "endpoint.json")
    print("Ready", folder / "endpoint.json", flush=True)


def run_legacy(app, folder, username, password, seconds):
    # Keep the old endpoint out of the new runtime. Count only registration
    # versions, without logging account details or incoming message bodies.
    from supysonic.emo import legacy_ws
    http = make_server("127.0.0.1", 0, app, threaded=True, request_handler=LoopbackHandler)
    http.timeout = 0.25
    original = legacy_ws.EmoNamespace.on_message

    def count(namespace, packet):
        if isinstance(packet, dict) and packet.get("action") == "device.register":
            v3 = (packet.get("payload") or {}).get("protocolVersion") == "3.0.0"
            print("legacy registration v3=", v3, flush=True)
        return original(namespace, packet)

    with patch.object(legacy_ws.EmoNamespace, "on_message", count), http:
        ready(folder, f"http://127.0.0.1:{http.server_port}", username, password, legacy=True)
        end = time.monotonic() + seconds
        while time.monotonic() < end and not (folder / "STOP").exists():
            http.handle_request()


async def run(app, folder, data_dir, username, password, seconds):
    http = make_server("127.0.0.1", 0, app, threaded=True, request_handler=LoopbackHandler)
    url = f"http://127.0.0.1:{http.server_port}"
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    wire = ProtocolClient(url, username, password, "speaker", "session-speaker",
                          "Speaker", socket_factory=LocalSocket)
    audio = LocalAudio()
    player = Player(wire, audio, audio, state_dir=str(data_dir))
    wire.on_event = player.on_event
    controller = LocalSocket()
    messages = asyncio.Queue()
    controller.on("message", messages.put, "/emo")

    async def request(action, payload):
        packet = msg(action, payload, rid=secrets.token_hex(8))
        await controller.emit("message", packet, "/emo")
        async with asyncio.timeout(10):
            while True:
                response = await messages.get()
                if response.get("requestId") == packet["requestId"]:
                    if response["action"] != "system.ack":
                        raise RuntimeError(f"Loopback {action} failed")
                    return response["payload"]

    try:
        await wire.connect()
        await player.reconcile()
        await player.start()
        await controller.connect(url, namespaces=["/emo"], socketio_path="emo/ws", wait_timeout=10)
        await request("auth.login", dict(u=username, p=password))
        await request("device.register", VECTORS["controllerRegister"])
        listing = await request("device.list", {})
        if not any(d["clientId"] == "speaker" and d["state"].get("playbackStatus") == "idle"
                   for d in listing["devices"]):
            raise RuntimeError("Speaker baseline missing")
        ready(folder, url, username, password)
        end = time.monotonic() + seconds
        runtime = app.extensions["emo_v3"]
        while time.monotonic() < end and not (folder / "STOP").exists():
            await asyncio.sleep(0.4)
            with runtime.lock:
                for account in runtime.accounts.values():
                    account.tick()
            while not messages.empty():
                messages.get_nowait()
            if not (wire.ready and controller.connected):
                raise RuntimeError("Loopback connection closed")
    finally:
        with app.app_context():
            begin_shutdown()
        await player.close()
        await wire.close()
        await controller.disconnect()
        http.shutdown()
        http.server_close()
        thread.join(timeout=3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=1800)
    parser.add_argument("--legacy", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.INFO)
    folder = args.directory.resolve()
    folder.mkdir(mode=0o700, exist_ok=False)
    try:
        with tempfile.TemporaryDirectory(dir=folder, prefix="store-") as temp:
            config = TestConfig(False, False)
            config.BASE["database_uri"] = "sqlite:///" + str(Path(temp) / "isolated.sqlite")
            config.WEBAPP.update(cache_dir=temp, mount_emosonic=True, emo_strict_v2_core_enabled=True,
                                 emo_strict_v2_handoff_enabled=True, emo_strict_v2_broadcast_enabled=True)
            try:
                if args.legacy:
                    from tests.base.legacy_emo import create_application as make_app
                else:
                    make_app = create_application
                app = make_app(config)
                username = "loopback-" + secrets.token_hex(6)
                password = secrets.token_urlsafe(32)
                UserManager.add(username, password)
                if args.legacy:
                    run_legacy(app, folder, username, password, args.seconds)
                    return
                incoming, outgoing = trace_requests()
                with incoming, outgoing:
                    asyncio.run(run(app, folder, Path(temp), username, password, args.seconds))
            finally:
                release_database()
    finally:
        for name in ("pending.json", "endpoint.json", "STOP"):
            (folder / name).unlink(missing_ok=True)
        folder.rmdir()


if __name__ == "__main__":
    main()
