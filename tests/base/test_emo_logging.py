import io
import logging
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from supysonic.db import release_database
from supysonic.emo.legacy_ws import socketio
from supysonic.logging_manager import _close_managed_handlers
from supysonic.managers.user import UserManager
from tests.base.legacy_emo import create_application

from tests.base.test_emo_ws import STRICT_V2_CAPABILITIES
from tests.testbase import TestConfig


class EmoLoggingTestCase(unittest.TestCase):
    def setUp(self):
        self._db = tempfile.mkstemp()
        self._dir = tempfile.mkdtemp()
        self.config = TestConfig(True, False)
        self.config.BASE["database_uri"] = "sqlite:///" + self._db[1]
        self.config.WEBAPP["cache_dir"] = self._dir
        self.config.WEBAPP["log_dir"] = self._dir
        self.config.WEBAPP["log_level"] = "INFO"
        self.config.WEBAPP["mount_emosonic"] = True
        self.config.WEBAPP["emo_strict_v2_core_enabled"] = True
        self.config.WEBAPP["emo_development_mode"] = True
        self.config.WEBAPP["emo_strict_v2_allow_local_test_evidence"] = True
        self.uploadDir = os.path.join(self._dir, "uploaded-emo-logs")
        self.config.WEBAPP["emo_log_upload_dir"] = self.uploadDir
        self.app = create_application(self.config)
        self.client = self.app.test_client()
        self.http_client = self.app.test_client()
        UserManager.add("alice", "Alic3", admin=True)
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            if client.is_connected(namespace="/emo"):
                client.disconnect(namespace="/emo")
        release_database()
        _close_managed_handlers(logging.getLogger("supysonic"))
        shutil.rmtree(self._dir)
        os.close(self._db[0])
        os.remove(self._db[1])

    def readEmoLog(self):
        with open(os.path.join(self._dir, "emo.log"), "r", encoding="utf-8") as f:
            return f.read()

    def request(self, client, kind, action, request_id, payload):
        client.emit("message", {
            "type": kind, "action": action, "requestId": request_id,
            "payload": payload,
        }, namespace="/emo")
        messages = []
        for event in client.get_received("/emo"):
            if event["name"] == "message":
                args = event["args"]
                messages.append(args[0] if isinstance(args, list) else args)
        return messages

    def connect_device(self, client_id="player-1", roles=("player",)):
        client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
        self.clients.append(client)
        auth = self.request(client, "auth", "auth.login", "auth-" + client_id, {
            "u": "alice", "p": "Alic3",
        })
        self.assertEqual(auth[0]["action"], "system.ack")
        replies = self.request(client, "device", "device.register", "register-" + client_id, {
            "clientId": client_id, "protocolVersion": "2.12.0", "deviceName": client_id, "roles": list(roles),
            "deviceSessionId": "device:" + client_id,
            "capabilities": STRICT_V2_CAPABILITIES,
        })
        self.assertTrue(any(
            msg["action"] == "system.ack" and msg["payload"]["action"] == "device.register"
            for msg in replies
        ), replies)
        return client

    def ensure_context(self, player):
        replies = self.request(player, "command", "playback.context.ensure", "ensure", {
            "deviceSessionId": "device:player-1", "queueSongIds": ["private-song"],
            "currentIndex": 0, "positionMs": 0, "state": "paused",
        })
        return next(msg["payload"] for msg in replies if msg["action"] == "playback.context.ensure")

    def test_logs_auth_login_and_device_register_to_emo_log(self):
        self.connect_device()
        content = self.readEmoLog()
        self.assertIn("emo event=auth_login result=success user=alice client_request_id=auth-player-1", content)
        self.assertIn("emo event=device_register result=success", content)
        self.assertIn("client_request_id=register-player-1", content)
        self.assertNotIn("Alic3", content)

    def test_logs_failed_auth_without_password(self):
        client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
        self.clients.append(client)

        client.emit(
            "message",
            {
                "type": "auth",
                "action": "auth.login",
                "requestId": "auth-fail-1",
                "payload": {"u": "alice", "p": "wrong-password"},
            },
            namespace="/emo",
        )
        client.get_received("/emo")

        content = self.readEmoLog()

        self.assertIn(
            "emo event=auth_login result=failure user=alice client_request_id=auth-fail-1 action=auth.login",
            content,
        )
        self.assertNotIn("wrong-password", content)

    def test_logs_http_auth_failure_without_password(self):
        rv = self.client.get("/emo/getVersion?u=alice&p=wrong-password&f=json")

        self.assertEqual(rv.status_code, 200)
        content = self.readEmoLog()

        self.assertIn("emo event=auth_failure", content)
        self.assertIn("result=failure", content)
        self.assertIn("user=alice", content)
        self.assertIn("reason=wrong_credentials", content)
        self.assertNotIn("wrong-password", content)

    def test_logs_upload_log_missing_file_part(self):
        rv = self.client.post("/emo/upload_log?u=alice&p=Alic3")

        self.assertEqual(rv.status_code, 400)
        content = self.readEmoLog()

        self.assertIn("emo event=upload_log_failed", content)
        self.assertIn("result=bad_request", content)
        self.assertIn("reason=no_file_part", content)

    def test_logs_upload_log_empty_filename(self):
        rv = self.client.post(
            "/emo/upload_log?u=alice&p=Alic3",
            data={"file": (io.BytesIO(b"test"), "")},
            content_type="multipart/form-data",
        )

        self.assertEqual(rv.status_code, 400)
        content = self.readEmoLog()

        self.assertIn("emo event=upload_log_failed", content)
        self.assertIn("result=bad_request", content)
        self.assertIn("reason=empty_filename", content)

    def test_logs_upload_log_success(self):
        rv = self.client.post(
            "/emo/upload_log?u=alice&p=Alic3",
            data={"file": (io.BytesIO(b"test"), "mobile.log")},
            content_type="multipart/form-data",
        )

        self.assertEqual(rv.status_code, 200)
        content = self.readEmoLog()

        self.assertIn("emo event=upload_log_succeeded", content)
        self.assertIn("result=success", content)
        self.assertIn("user=alice", content)
        self.assertIn("filename=mobile.log", content)
        self.assertIn("path=/emo/upload_log", content)

    def test_logs_upload_log_uses_configured_upload_directory(self):
        rv = self.client.post(
            "/emo/upload_log?u=alice&p=Alic3",
            data={"file": (io.BytesIO(b"configured log"), "configured.log")},
            content_type="multipart/form-data",
        )

        self.assertEqual(rv.status_code, 200)
        savedPath = rv.get_json()["path"]
        self.assertTrue(savedPath.startswith(self.uploadDir))
        self.assertTrue(os.path.isfile(savedPath))

        listResponse = self.client.get("/emo/logs?u=alice&p=Alic3")
        self.assertEqual(listResponse.status_code, 200)
        self.assertIn(os.path.basename(savedPath).encode("utf-8"), listResponse.data)

    def test_logs_upload_log_save_failure(self):
        with patch("werkzeug.datastructures.FileStorage.save", side_effect=OSError("disk full")):
            rv = self.client.post(
                "/emo/upload_log?u=alice&p=Alic3",
                data={"file": (io.BytesIO(b"test"), "mobile.log")},
                content_type="multipart/form-data",
            )

        self.assertEqual(rv.status_code, 500)
        content = self.readEmoLog()

        self.assertIn("emo event=upload_log_failed", content)
        self.assertIn("result=server_error", content)
        self.assertIn("reason=save_failed", content)
        self.assertIn("user=alice", content)
        self.assertIn("filename=mobile.log", content)

    def test_logs_view_log_missing_file(self):
        rv = self.client.get("/emo/viewlog?u=alice&p=Alic3&filename=missing.log")

        self.assertEqual(rv.status_code, 404)
        content = self.readEmoLog()

        self.assertIn("emo event=view_log_failed", content)
        self.assertIn("result=not_found", content)
        self.assertIn("filename=missing.log", content)

    def test_logs_download_log_missing_file(self):
        rv = self.client.get("/emo/downloadlog?u=alice&p=Alic3&filename=missing.log")

        self.assertEqual(rv.status_code, 404)
        content = self.readEmoLog()

        self.assertIn("emo event=download_log_failed", content)
        self.assertIn("result=not_found", content)
        self.assertIn("filename=missing.log", content)

    def test_logs_context_subscription_and_unsubscription(self):
        context = self.ensure_context(self.connect_device())
        observer = self.connect_device("observer", ("controller",))
        for action in ("subscribe", "unsubscribe"):
            messages = self.request(observer, "state", "playback.context." + action, action, {
                "playbackContextId": context["playbackContextId"],
            })
            self.assertTrue(any(msg["action"] == "system.ack" for msg in messages), messages)
            line = next(line for line in self.readEmoLog().splitlines()
                        if "event=playback_context_" + action + " " in line)
            self.assertIn("result=success", line)
            self.assertIn("source_client_id=observer", line)
            self.assertIn("client_request_id=" + action, line)

    def test_logs_bad_message_when_action_is_missing(self):
        client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
        self.clients.append(client)

        client.emit(
            "message",
            {
                "type": "auth",
                "requestId": "missing-action-1",
                "payload": {},
            },
            namespace="/emo",
        )
        self.assertFalse(client.is_connected(namespace="/emo"))

        content = self.readEmoLog()

        self.assertIn("emo event=bad_message", content)
        self.assertIn("result=bad_request", content)
        self.assertIn("reason=invalid_correlation", content)

    def test_logs_unauthorized_action_before_authentication(self):
        client = socketio.test_client(self.app, namespace="/emo", flask_test_client=self.http_client)
        self.clients.append(client)

        client.emit(
            "message",
            {
                "type": "command",
                "action": "player.pause",
                "requestId": "unauthorized-1",
                "payload": {"playbackContextId": "test-context", "baseControlVersion": 1},
            },
            namespace="/emo",
        )
        client.get_received("/emo")

        content = self.readEmoLog()

        self.assertIn("emo event=unauthorized_action", content)
        self.assertIn("action=player.pause", content)
        self.assertIn("result=unauthorized", content)
        self.assertIn("client_request_id=unauthorized-1", content)

    def test_logs_unsupported_action(self):
        controller = self.connect_device("controller-1", ("controller",))

        controller.emit(
            "message",
            {
                "type": "command",
                "action": "player.shuffleEverything",
                "requestId": "unsupported-1",
                "payload": {},
            },
            namespace="/emo",
        )
        controller.get_received("/emo")

        content = self.readEmoLog()

        self.assertIn("emo event=strict_v2_contract_rejected result=not_supported", content)
        self.assertIn("action=player.shuffleEverything", content)
        self.assertIn("client_request_id=unsupported-1", content)

    def test_logs_context_feedback_and_queue_changes_without_track_ids(self):
        player = self.connect_device()
        context = self.ensure_context(player)
        context_id = context["playbackContextId"]
        now = round(time.time() * 1000)
        self.request(player, "event", "playback.update", "feedback", {
            "playbackContextId": context_id, "deviceSessionId": "device:player-1",
            "origin": "passive", "appliedControlVersion": context["controlVersion"],
            "trackId": "private-song", "state": "paused", "positionMs": 0,
            "positionSampledAtServerMs": now, "playbackRate": 1, "clientSeq": 1,
        })
        self.request(player, "state", "queue.context.sync", "sync", {
            "playbackContextId": context_id, "deviceSessionId": "device:player-1",
            "queueSongIds": ["private-song", "second-private-song"], "currentIndex": 0,
            "positionMs": 0, "positionSampledAtServerMs": now,
            "baseQueueRevision": context["queueRevision"],
        })
        content = self.readEmoLog()
        for expected, request_id in (("playback_update result=passive", "feedback"),
                                     ("queue_context_sync result=success", "sync")):
            line = next(line for line in content.splitlines() if "event=" + expected in line)
            self.assertIn("source_client_id=player-1", line)
            self.assertIn("client_request_id=" + request_id, line)
        self.assertNotIn("private-song", content)

    def test_logs_dispatched_context_control(self):
        player = self.connect_device()
        context = self.ensure_context(player)
        controller = self.connect_device("controller", ("controller",))
        replies = self.request(controller, "command", "player.pause", "pause-1", {
            "playbackContextId": context["playbackContextId"],
            "baseControlVersion": context["controlVersion"],
        })
        self.assertTrue(any(
            msg["action"] == "system.ack" and msg["requestId"] == "pause-1"
            for msg in replies
        ), replies)
        line = next(line for line in self.readEmoLog().splitlines() if "event=control_forward" in line)
        self.assertIn("action=player.pause", line)
        self.assertIn("result=success", line)
        self.assertIn("client_request_id=pause-1", line)
        self.assertIn("source_client_id=controller", line)

    def test_logs_missing_control_context(self):
        controller = self.connect_device("controller", ("controller",))
        self.request(controller, "command", "player.pause", "missing-context", {
            "playbackContextId": "missing", "baseControlVersion": 1,
        })
        content = self.readEmoLog()
        self.assertIn("result=not_found", content)
        self.assertIn("action=player.pause", content)
        self.assertIn("client_request_id=missing-context", content)
