"""Optional isolated browser acceptance, with EMO_SOCKETIO_ASYNC_MODE=threading."""
import io
import os
import re
import sys
import threading
import traceback
import unittest
from unittest.mock import patch
import wave

from werkzeug.serving import make_server, WSGIRequestHandler

from supysonic.emo import ws
from supysonic.emo.ws import init_socketio, logger
from supysonic.db import close_connection

from . import test_player


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


FRAME_PROBE = """async () => {
    // The worklet emits only state changes and leaves its output buffers silent.
    const ctx = new AudioContext({sinkId:{type:'none'}});
    const source = ctx.createMediaElementSource(document.querySelector('audio'));
    window.mediaEdges = [];
    const body = new Blob([`
      class FrameProbe extends AudioWorkletProcessor {
        active = false;
        process(inputs) {
          const signal = inputs[0].some(channel => channel.some(sample => Math.abs(sample) > 1e-7));
          if (signal !== this.active) {
            this.active = signal;
            this.port.postMessage(signal);
          }
          return true;
        }
      }
      registerProcessor('probe', FrameProbe);
    `], {type:'text/javascript'});
    const url = URL.createObjectURL(body);
    try {await ctx.audioWorklet.addModule(url);} finally {URL.revokeObjectURL(url);}
    const probe = new AudioWorkletNode(ctx, 'probe');
    probe.port.onmessage = event => mediaEdges.push([event.data, Date.now()]);
    source.connect(probe).connect(ctx.destination);
    window.frameProbe = {source,ctx,probe};
    await ctx.resume();
  }"""


def pcm_audio(probe):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        # Optional one-bit PCM markers for a software-only decode measurement.
        frame = b"\x01\x00\xff\xff" + bytes(12) if probe else bytes(16)
        stream.writeframes(frame * 1000 * 45)
    return audio.getvalue()


@unittest.skipUnless(os.environ.get("EMOSONIC_PLAYWRIGHT_TESTS") == "1", "requires opt-in and Playwright Chromium")
class V3BrowserTests(unittest.TestCase):
    def test_real_player_control_and_offline_queue(self):
        from playwright.sync_api import sync_playwright, expect

        fixture = test_player.PlayerTestCase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        app = fixture.client.application
        app.config["WEBAPP"].update(mount_emosonic=True, emo_ws_enabled=True,
                                    emo_strict_v2_core_enabled=True,
                                    emo_strict_v2_handoff_enabled=True,
                                    emo_strict_v2_broadcast_enabled=True)
        readiness = patch("supysonic.emo.strict_v2_readiness.get_code_conformance_readiness",
                          return_value={"core": True, "handoff": True, "broadcast": True, "follow": False})
        readiness.start()
        self.addCleanup(readiness.stop)
        app.teardown_request(lambda exc: close_connection())
        init_socketio(app)
        sent = []
        send = ws._send

        def count(sid, kind, action, *args, **kwargs):
            if action in ("handoff.play", "handoff.release", "device.state.request"):
                sent.append(action)
            return send(sid, kind, action, *args, **kwargs)

        counter = patch.object(ws, "_send", side_effect=count)
        counter.start()
        self.addCleanup(counter.stop)
        failures = []
        log_error = logger.error

        def record_error(message, *args, **kwargs):
            if "v3_message_failure" in message:
                # Record only code locations. Session data and HTTP URLs stay out of test output.
                frames = traceback.extract_tb(sys.exc_info()[2])
                failures.append([(os.path.basename(f.filename), f.lineno, f.name) for f in frames])
            return log_error(message, *args, **kwargs)

        capture = patch.object(logger, "error", side_effect=record_error)
        capture.start()
        self.addCleanup(capture.stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        probe = os.environ.get("EMOSONIC_WEB_AUDIO_PROBE") == "1"
        audio = pcm_audio(probe)
        with sync_playwright() as browser_api:
            browser = browser_api.chromium.launch(channel=os.environ.get("EMOSONIC_CHROMIUM_CHANNEL"))
            context = browser.new_context(base_url=origin)
            context.set_default_timeout(7000)
            realtime = True

            def local(route):
                if not route.request.url.startswith(origin + "/"):
                    route.abort()
                elif not realtime and "/emo/ws" in route.request.url:
                    # Keep library HTTP and media delivery available throughout the outage.
                    route.abort()
                elif "/rest/stream.view?" in route.request.url:
                    headers = {"Accept-Ranges": "bytes"}
                    portion = re.fullmatch(r"bytes=(\d+)-(\d*)", route.request.headers.get("range", ""))
                    if portion:
                        start = int(portion[1])
                        end = min(int(portion[2] or len(audio)-1), len(audio)-1)
                        headers["Content-Range"] = f"bytes {start}-{end}/{len(audio)}"
                        route.fulfill(status=206, content_type="audio/wav", headers=headers, body=audio[start:end+1])
                    else:
                        route.fulfill(status=200, content_type="audio/wav", headers=headers, body=audio)
                else:
                    route.continue_()

            context.route("**/*", local)
            response = context.request.post("/user/login", form={"user": "alice", "password": "Alic3"})
            self.assertTrue(response.ok)
            player = context.new_page()
            control = context.new_page()
            peer_context = browser.new_context(base_url=origin)
            peer_context.set_default_timeout(7000)
            peer_context.route("**/*", local)
            self.assertTrue(peer_context.request.post(
                "/user/login", form={"user": "alice", "password": "Alic3"}).ok)
            peer = peer_context.new_page()
            for page in [player, peer]:
                page.add_init_script("""
                  window.mediaEvents = {loadedmetadata:0, ended:0, play:0, pause:0};
                  for (const type of Object.keys(window.mediaEvents)) {
                    document.addEventListener(type, event => {
                      if (event.target.id !== 'strict-player-audio' || !event.isTrusted) return;
                      window.mediaEvents[type]++;
                      window.mediaEvents[type+'At'] = Date.now();
                    }, true);
                  }
                """)
            errors = []
            requests = []
            for page in [player, control, peer]:
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("response", lambda res: requests.append((res.request.method,res.url.split("?")[0],res.status)))
            player.goto("/player")
            control.goto("/control")
            try:
                expect(player.locator("#stage-network")).to_have_text(re.compile("^(Connected|已连接)$"), timeout=14000)
                if probe:
                    player.evaluate(FRAME_PROBE)
                player.locator("#tab-search").click()
                player.locator("#strict-search").fill("Socket")
                player.locator("#strict-search-button").click()
                player.locator("#strict-search-results .song-copy").first.click()
                expect(player.locator("#strict-pause")).to_be_visible()
                player.locator("#strict-search-results button", has_text="+").first.click()
                expect(player.locator("#queue-count")).to_have_text("(2)")
                control.locator(".choose-source").first.click()
                control.locator("#precision-tab").click()
                expect(control.locator("#strict-control-queue li")).to_have_count(2)
                control.locator('[data-control="player.pause"]').click()
                expect(player.locator("#strict-play")).to_be_visible()
                control.locator("#strict-clear-queue").click()
                control.locator('#clear-choice [value="keepCurrent"]').click()
                expect(player.locator("#queue-count")).to_have_text("(1)")
                player.locator("#strict-play").click()
                expect(player.locator("#strict-pause")).to_be_visible()
                peer.goto("/player")
                expect(peer.locator("#stage-network")).to_have_text(re.compile("^(Connected|已连接)$"))
                if probe:
                    peer.evaluate(FRAME_PROBE)
                peer.locator("#tab-search").click()
                peer.locator("#strict-search").fill("Another")
                peer.locator("#strict-search-button").click()
                peer.locator("#strict-search-results .song-copy").first.click()
                peer.locator("#strict-pause").click()
                player.locator("#follow-options summary").click()
                player.locator("#sync-devices button", has_text=re.compile("Join sync|加入同步")).click()
                expect(peer.locator("#stage-mode")).to_have_text(re.compile("一起听|Sync"))
                expect(peer.locator("#strict-now-playing")).to_have_text("Socket Song")
                expect(control.locator("#strict-selected-context")).not_to_have_text("")
                player.wait_for_function("!document.querySelector('audio').paused")
                peer.wait_for_function("!document.querySelector('audio').paused")
                control.locator('[data-control="player.pause"]').click()
                for page in (player, peer):
                    page.wait_for_function("document.querySelector('audio').paused")
                pause_delta = abs(player.evaluate("mediaEvents.pauseAt") - peer.evaluate("mediaEvents.pauseAt"))
                control.locator('[data-control="player.play"]').click()
                for page in (player, peer):
                    page.wait_for_function("!document.querySelector('audio').paused")
                play_delta = abs(player.evaluate("mediaEvents.playAt") - peer.evaluate("mediaEvents.playAt"))
                print("Group events delta in ms", pause_delta, play_delta)
                control.locator("#strict-library-query").fill("Socket")
                control.locator("#strict-library-search button").click()
                expect(control.locator("#strict-library-results option").first).to_contain_text("Socket")
                control.locator("#strict-library-add").click()
                control.locator("#queue-append").click()
                expect(control.locator("#strict-control-queue li")).to_have_count(2)
                control.locator("#strict-control-queue li .song-copy").last.click()
                expect(control.locator("#strict-control-queue li").last).to_have_class(re.compile("is-current"))
                player.locator("#group-summary button", has_text=re.compile("Stop sync|结束同步")).click()
                # A different controller ended the group. An observer must explicitly choose a new target.
                expect(peer.locator("#stage-mode")).to_have_text(re.compile("Unavailable|目标不可用"))
                peer.locator("#follow-options summary").click()
                peer.locator("#sync-devices button", has_text=re.compile("Control here|切回本机控制")).click()
                expect(peer.locator("#strict-now-playing")).to_have_text("Another Track")
                expect(peer.locator("#strict-play")).to_be_visible()
                if probe:
                    player.wait_for_function("mediaEdges.at(-1)?.[0] === true")
                    peer.wait_for_function("mediaEdges.at(-1)?.[0] === false")
                    player.evaluate("""() => document.addEventListener('click', () => {
                        window.transferClick = Date.now();
                    }, {once:true,capture:true})""")
                sent.clear()
                player.locator("#sync-devices button", has_text=re.compile("Switch playback|切换播放")).first.click()
                expect(peer.locator("#strict-now-playing")).to_have_text("Socket Song")
                expect(peer.locator("#strict-pause")).to_be_visible()
                player.locator("#sync-devices button", has_text=re.compile("Control here|切回本机控制")).click()
                expect(player.locator("#queue-count")).to_have_text("(0)")
                self.assertEqual(sent, ["handoff.play", "handoff.release"])
                if probe:
                    clicked = player.evaluate("transferClick")
                    peer.wait_for_function("start => mediaEdges.some(([on,t]) => on && t >= start)", arg=clicked)
                    player.wait_for_function("start => mediaEdges.some(([on,t]) => !on && t >= start)", arg=clicked)
                    first = peer.evaluate("start => mediaEdges.find(([on,t]) => on && t >= start)[1]", clicked)
                    stopped = player.evaluate("start => mediaEdges.find(([on,t]) => !on && t >= start)[1]", clicked)
                    print("Click to decoded PCM and source silence (ms), overlap (+) or gap (-), messages:",
                          first - clicked, stopped - clicked, stopped - first, sent)
                player.locator("#strict-search-results .song-copy").first.click()
                expect(player.locator("#strict-pause")).to_be_visible()
                for title, count in (("Another", 2), ("Socket", 3)):
                    player.locator("#strict-search").fill(title)
                    player.locator("#strict-search-button").click()
                    expect(player.locator("#strict-search-results .song-copy").first).to_contain_text(title)
                    player.locator("#strict-search-results button", has_text="+").first.click()
                    expect(player.locator("#queue-count")).to_have_text(f"({count})")
                player.wait_for_function("document.querySelector('audio').currentTime > 0.1")
                loaded = player.evaluate("mediaEvents.loadedmetadata")
                ended = player.evaluate("mediaEvents.ended")
                realtime = False
                expect(player.locator("#stage-network")).to_have_text(re.compile("Offline|已离线"), timeout=18000)
                expect(control.locator("#strict-control-connection")).to_have_text(re.compile("Offline|已离线"), timeout=18000)
                expect(player.locator("#strict-pause")).to_be_visible()
                self.assertEqual(player.evaluate("mediaEvents.loadedmetadata"), loaded)

                def drag_to_end():
                    bar = player.locator("#strict-progress")
                    bar.scroll_into_view_if_needed()
                    box = bar.bounding_box()
                    y = box["y"] + box["height"]/2
                    player.mouse.move(box["x"] + box["width"]*.35, y)
                    player.mouse.down()
                    player.mouse.move(box["x"] + (box["width"]-16)*.95 + 8, y, steps=6)
                    player.mouse.up()
                    player.wait_for_function("document.querySelector('audio').currentTime > 39")
                    return player.locator("audio").evaluate("audio => audio.currentTime")

                seek = drag_to_end()
                expect(player.locator("#strict-now-playing")).to_have_text("Another Track")
                player.wait_for_function("mediaEvents.ended === " + str(ended+1))
                player.locator("audio").evaluate("a => a.dispatchEvent(new Event('ended'))")
                player.wait_for_function("document.querySelector('audio').currentTime > 0.25")
                expect(player.locator("#strict-now-playing")).to_have_text("Another Track")
                self.assertEqual(player.evaluate("mediaEvents.loadedmetadata"), loaded+1)
                player.locator("#strict-next").click()
                expect(player.locator("#strict-now-playing")).to_have_text("Socket Song")
                self.assertEqual(player.evaluate("mediaEvents.loadedmetadata"), loaded+2)
                for _ in range(2):
                    player.locator("#queue-repeat").click()
                expect(player.locator("#queue-repeat")).to_have_text(re.compile("Repeat one|单曲循环"))
                drag_to_end()
                player.wait_for_function("mediaEvents.ended === " + str(ended+2))
                player.wait_for_function("document.querySelector('audio').currentTime < 2")
                player.locator("audio").evaluate("a => a.dispatchEvent(new Event('ended'))")
                player.wait_for_function("document.querySelector('audio').currentTime > 0.25")
                expect(player.locator("#strict-now-playing")).to_have_text("Socket Song")
                before = player.locator("audio").evaluate("a => a.currentTime")
                realtime = True
                for page, selector in [(player, "#stage-network"), (control, "#strict-control-connection")]:
                    expect(page.locator(selector)).to_have_text(re.compile("^(Connected|已连接)$"), timeout=18000)
                after = player.locator("audio").evaluate("a => a.currentTime")
                self.assertGreater(after, before)
                self.assertEqual(player.evaluate("mediaEvents.loadedmetadata"), loaded+2)
                self.assertEqual(player.evaluate("mediaEvents.ended"), ended+2)
                print("A -> B -> A2 -> A2. Seek, before and after reconnect (s), metadata loads, EOF:",
                      round(seek, 3), round(before, 3), round(after, 3), 2, 2)
                expect(player.locator("#queue-count")).to_have_text("(3)")
                # Re-select the original physical player in the remote console after it re-registers.
                identity = player.locator("#strict-client-id").text_content()
                choices = control.locator("#strict-device-list button")
                expect(choices).to_have_count(2, timeout=18000)
                for candidate in choices.all():
                    candidate.click()
                    if control.locator("#selected-client-id").text_content() == identity:
                        break
                self.assertEqual(control.locator("#selected-client-id").text_content(), identity)
                rows = control.locator("#strict-control-queue li")
                expect(rows.locator(".song-copy")).to_have_text(["Socket Song", "Another Track", "Socket Song"])
                expect(rows.last).to_have_class(re.compile("is-current"))
                context.set_offline(True)
                expect(player.locator("#stage-network")).to_have_text(re.compile("Offline|已离线"), timeout=18000)
                player.locator("#strict-pause").click()
                expect(player.locator("#strict-play")).to_be_visible()
                player.locator("#strict-clear-queue").click()
                player.locator('#clear-choice [value="all"]').click()
                expect(player.locator("#queue-count")).to_have_text("(0)")
                self.assertFalse(failures, failures)
                self.assertFalse(errors)
            except Exception:
                print("Media and slider", player.evaluate("""() => {
                    const a = document.querySelector("audio"), bar = document.querySelector("#strict-progress");
                    return [a.currentTime,a.duration,a.paused,bar.disabled,bar.value,window.mediaEvents];
                }"""))
                print("Page errors:", errors)
                print("Realtime requests:", [r for r in requests if "/emo/" in r[1] or r[2]>=400][-25:])
                for page, selector in [(player, "#strict-player-log"), (control, "#strict-control-log"),
                                       (peer, "#strict-player-log")]:
                    if page.locator(selector).count():
                        print(page.locator(selector).text_content(timeout=1000))
                raise
            finally:
                peer_context.close()
                context.close()
                browser.close()
