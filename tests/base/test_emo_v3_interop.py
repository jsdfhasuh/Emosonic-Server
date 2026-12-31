"""R6.1 integration across the real /emo handlers, browser wire, speaker and HA.

Runs without media, external accounts, a browser or remote services. When the
client repository is not alongside this checkout, EMOSONIC_HA_COMPONENT can name
the path to its custom_components/emosonic_remote directory.
"""

import asyncio
import importlib.util
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from supysonic.emo.ws import socketio
from tests.base.test_emo_v3 import SocketFixture

ROOT = Path(__file__).resolve().parents[2]
HA = Path(os.environ.get("EMOSONIC_HA_COMPONENT", ROOT.parent / "music_app" / "emosonic" /
                         "integration" / "home_assistant" / "custom_components" / "emosonic_remote"))


def load_ha(name):
    spec = importlib.util.spec_from_file_location(name, HA / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def received(client):
    for event in client.get_received("/emo"):
        if event["name"] == "message":
            args = event["args"]
            yield args[0] if isinstance(args, list) else args


class Bridge:
    """Replace async network I/O only. The production protocol clients emit every frame."""

    def __init__(self, app):
        self.app = app
        self.connected = False
        self.handlers = {}
        self.inbound = []
        self.up = []

    def on(self, name, handler, namespace):
        self.handlers[name] = handler

    async def connect(self, url, **kwargs):
        self.client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.app.test_client())
        self.connected = True

    async def emit(self, event, data, namespace):
        self.up.append(data["action"])
        self.client.emit(event, data, namespace=namespace)
        await self.pump()

    async def pump(self):
        for packet in received(self.client):
            self.inbound.append(packet)
            result = self.handlers["message"](packet)
            if inspect.isawaitable(result):
                await result

    async def disconnect(self):
        if self.connected:
            self.connected = False
            if self.client.is_connected("/emo"):
                self.client.disconnect(namespace="/emo")
            result = self.handlers["disconnect"]()
            if inspect.isawaitable(result):
                await result


class Audio:
    """A local mpv stand-in tracking actual load, start and current-source calls."""

    def __init__(self):
        self.run = None
        self.started = 0
        self.loads = []
        self.position = 0
        self.paused = True

    async def load(self, url, run, pos):
        self.run, self.position, self.paused = run, pos, True
        self.loads.append(url)

    async def seek(self, pos):
        self.position = pos

    async def stop(self):
        self.run, self.paused = None, True

    async def play(self):
        self.paused = False
        self.started += 1

    async def pause(self):
        self.paused = True

    async def set_speed(self, rate):
        self.rate = rate

    async def snapshot(self):
        return dict(run_id=self.run, paused=self.paused, position_ms=self.position,
                    volume=40, duration_ms=180000)

    async def close(self):
        await self.stop()

    @staticmethod
    def stream_url(song):
        return "fixture:" + song


@unittest.skipUnless(sys.version_info >= (3, 11), "Speaker and HA use asyncio.timeout")
class TestInterop(SocketFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from player.src.emosonic_player.protocol import ProtocolClient
        from player.src.emosonic_player.playback import Player

        self.audio = Audio()
        self.bridge = Bridge(self.app)
        self.wire = ProtocolClient("http://localhost", "alice", "test-secret",
                                   "speaker", "session-speaker", "Speaker",
                                   socket_factory=lambda: self.bridge)
        self.player = Player(self.wire, self.audio, self.audio, state_dir=self.scratch)
        self.wire.on_event = self.player.on_event
        await self.wire.connect()
        self.addAsyncCleanup(self.wire.close)
        self.addAsyncCleanup(self.player.close)
        await self.player.reconcile()
        await self.flush()

    async def flush(self):
        for _ in range(60):
            await self.bridge.pump()
            await asyncio.sleep(0)
            if not self.player.tasks:
                return
        self.fail("Speaker feedback did not settle")

    @staticmethod
    def web(**data):
        result = subprocess.run(["node", str(Path(__file__).with_name("v3_web_packets.js"))],
                                input=json.dumps(data), text=True, capture_output=True, timeout=10, check=True)
        return json.loads(result.stdout)

    @unittest.skipUnless(shutil.which("node"), "Node needed for actual JavaScript packets")
    async def test_web_speaker_handoff_and_sync(self):
        web = self.connect()
        transcript = []

        def deliver(packets):
            for packet in packets:
                web.emit("message", packet, namespace="/emo")
                transcript.extend(received(web))
            self.assertFalse([m["payload"] for m in transcript if m["action"] == "system.error"])

        start = self.web()
        deliver(start["sent"])
        ack = next(m for m in transcript if m["payload"].get("action") == "device.register")
        listing = next(m["payload"] for m in transcript if m["payload"].get("action") == "device.list")
        speaker = next(d for d in listing["devices"] if d["clientId"] == "speaker")
        self.assertEqual(speaker["state"]["playbackStatus"], "idle")
        local = dict(seq=start["seq"], state=start["state"], registered=ack)
        deliver(self.web(speaker=speaker, **local)["sent"])
        await self.flush()
        transcript.extend(received(web))
        release, = [m for m in transcript if m["action"] == "handoff.release"]
        cleared = self.web(command=release, **local)
        deliver(cleared["sent"])
        self.assertEqual(cleared["state"]["queue"], [])
        self.assertEqual(self.audio.started, 1)
        self.assertEqual(self.audio.loads, ["fixture:A"])
        self.assertEqual(self.player.state["currentItemId"], start["state"]["queue"][2]["itemId"])
        self.assertEqual(self.player.storage.read()["saved"]["originalItemIds"], start["state"]["originalItemIds"])
        self.assertEqual(self.bridge.up.count("handoff.complete"), 1)
        self.assertFalse(any(m["action"] == "system.error" for m in self.bridge.inbound))
        await self.wire.request("sync.start", {
            "commandId": "listen", "leader": self.wire.identity,
            "members": [{"clientId": "web", "deviceSessionId": "w1"}],
        })
        transcript.extend(received(web))
        prepare, = [m for m in transcript if m["action"] == "sync.prepare"]
        ready = self.web(registered=ack, state=cleared["state"], seq=cleared["seq"], command=prepare)
        deliver(ready["sent"])
        await self.flush()
        push = next(m for m in transcript if m["action"] == "sync.state.push")
        self.assertEqual(push["payload"]["membershipId"], prepare["payload"]["membershipId"])
        self.assertEqual(push["payload"]["snapshot"]["queue"][2]["songId"], "A")
        self.assertTrue(self.player.group)
        self.assertEqual(self.audio.started, 1)
        self.assertEqual(self.bridge.up.count("sync.start"), 1)
        self.assertTrue(any(m["action"] == "command.result" and m["payload"]["success"]
                            for m in self.bridge.inbound))
        self.scenario = [dict(m, connectionNonce="fixture-speaker")
                         for m in self.bridge.inbound if m["action"] in (
                             "system.ack", "handoff.play", "device.list.changed",
                             "device.state.changed", "command.result",
                         )]

    @unittest.skipUnless((HA / "wire.py").is_file(), "HA component in sibling client checkout")
    async def test_ha_controller_drives_speaker(self):
        # No HTTP calls or Home Assistant installation are needed by the transport bridge.
        with mock.patch.dict(sys.modules, {"aiohttp": mock.Mock()}):
            module = load_ha("wire")
        controller = load_ha("controller")
        bridge = Bridge(self.app)
        wire = module.Wire("http://localhost", "alice", "test-secret", "ha", "s-ha",
                           lambda action, payload: controls.on_message(action, payload))
        controls = controller.RemoteController(wire, feedback_timeout=2)
        with mock.patch.object(module.socketio, "AsyncClient", return_value=bridge):
            task = asyncio.create_task(wire._session(None))
            try:
                for _ in range(20):
                    await asyncio.sleep(0)
                    if wire.ready or task.done():
                        break
                if task.done():
                    await task
                self.assertTrue(wire.ready)
                self.assertTrue(all(not value for value in wire.capabilities.values()))
                operation = asyncio.create_task(controls.command(
                    "queue.playNow", "speaker", "session-speaker", song_ids=["A", "B", "A"], start_index=2
                ))
                for _ in range(30):
                    await asyncio.sleep(0)
                    await self.flush()
                    await bridge.pump()
                    if operation.done():
                        break
                result = await operation
                self.assertTrue(result["success"])
                status = await controls.status("speaker")
                self.assertEqual(status["state"]["currentIndex"], 2)
                self.assertEqual(self.audio.loads, ["fixture:A"])
                self.assertEqual(bridge.up.count("queue.playNow"), 1)
                self.assertEqual(self.bridge.up.count("command.result"), 1)
                # A HA notification's pause action must cancel the outstanding
                # offer and refer to the very same occurrence at the speaker.
                state = status["state"]
                binding = {k: state[k] for k in ("queueRev", "intentRev", "currentItemId")}
                created = await wire.request("handoff.offer.create", dict(
                    binding, eventId="offline-interop", sourceClientId="speaker",
                    sourceDeviceSessionId="session-speaker", targetClientId="phone",
                    confirmedAtMs=self.app.extensions["emo_v3"].accounts["alice"].now(),
                ))
                offer = created["offer"]
                cancelled = await wire.request("handoff.offer.cancel", dict(
                    offerId=offer["offerId"], offerVersion=offer["offerVersion"],
                ))
                self.assertEqual(cancelled["offer"]["status"], "cancelled")
                paused = asyncio.create_task(controls.command(
                    "playback.pause", "speaker", "session-speaker",
                    departure_guard=lambda s: all(s.get(k) == v for k, v in binding.items()),
                    offer_id=offer["offerId"], offer_version=cancelled["offer"]["offerVersion"],
                ))
                for _ in range(30):
                    await asyncio.sleep(0)
                    await self.flush()
                    await bridge.pump()
                    if paused.done():
                        break
                self.assertTrue((await paused)["success"])
                self.assertTrue(self.audio.paused)
                self.assertEqual(self.audio.started, 1)
                def occurrences(snapshot):
                    return [(i["itemId"], i["songId"]) for i in snapshot["queue"]]

                self.assertEqual(occurrences(self.player.state), occurrences(state))
                self.assertEqual(self.player.state["originalItemIds"], state["originalItemIds"])
                self.assertEqual(bridge.up.count("playback.pause"), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
