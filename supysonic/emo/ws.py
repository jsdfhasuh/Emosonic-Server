"""The sole /emo Socket.IO namespace. Only R6.1 device sessions are routable."""

import hashlib
import itertools
import logging
import os
import threading
import time
from typing import Optional

from flask import current_app, request, session
from flask_socketio import Namespace, SocketIO

from ..db import connection_scope
from ..logging_utils import format_log_event
from ..managers.user import UserManager
from .browser_auth import BROWSER_OTP_PREFIX, browser_one_time_passwords
from .strict_v2_readiness import get_effective_profile_readiness, is_local_test_evidence_allowed
from .strict_v2_safety import resolve_allowed_origins, strict_v2_safety as safety
from .v3_contract import MAX_BYTES, PROTOCOL, Rejected, check, check_size, identifier, validate_request
from .v3_runtime import Account, Client
from .v3_sync import EmoSyncState, SyncStore
from .ws_state import get_state


logger = logging.getLogger(__name__)
socketio = SocketIO(async_mode=os.environ.get("EMO_SOCKETIO_ASYNC_MODE") or None)
state = get_state()
epochs = itertools.count(int(time.time() * 1000))


def _authenticate(payload: dict) -> Optional[str]:
    name, password = payload["u"], payload["p"]
    with connection_scope(reuse=True):
        if password.startswith(BROWSER_OTP_PREFIX):
            browser_session = session.get("emo_browser_session_id")
            if session.get("userid") and isinstance(browser_session, str) and browser_session:
                user = UserManager.get(session["userid"])
                if (user and user.name == name and
                        browser_one_time_passwords.consume(name, browser_session, password)):
                    return user.name
        # The reserved browser marker can also be part of a real password.
        user = UserManager.try_auth(name, password)
        return user.name if user else None


def _trace_id(value: Optional[str]) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12] if value else "-"


def _trace_operation(action: str, payload: dict) -> None:
    operation = payload.get("handoffId") or payload.get("operationId")
    logger.info(
        "%s action=%s command=%s operation=%s membership=%s plan=%s success=%s",
        "[[EMO_HANDOFF]]" if operation else "[[QUEUE_SYNC]]",
        action, _trace_id(payload.get("commandId")), _trace_id(operation),
        _trace_id(payload.get("membershipId")), _trace_id(payload.get("planId")), payload.get("success", "-"),
    )


def _log_socket_access(event: str) -> None:
    name = current_app.extensions.get("supysonic_access_logger_name", "supysonic")
    logging.getLogger(f"{name}.access").info(format_log_event(
        "access", "socket", type="SOCKET", remote=request.remote_addr or "-",
        path=request.path or "/emo/ws", socket_event=event, sid=_trace_id(request.sid),
    ))


def _send(sid: str, kind: str, action: str, payload: dict, request_id: Optional[str] = None) -> None:
    session_info = state.get_session(sid)
    if session_info is None:
        return
    msg = {
        "type": kind, "action": action, "payload": payload,
        "connectionNonce": session_info["connectionNonce"],
        "connectionEpoch": session_info["connectionEpoch"],
    }
    if request_id:
        msg["requestId"] = request_id
    check_size(msg)
    if not safety.reserve_emit(sid):
        socketio.server.disconnect(sid, namespace="/emo")
        return
    try:
        socketio.emit("message", msg, to=sid, namespace="/emo")
        if payload.get("planId") or action in (
            "handoff.play", "handoff.release", "sync.prepare", "sync.promote", "command.result"
        ):
            _trace_operation(action, payload)
    finally:
        safety.release_emit(sid)


class Runtime:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.accounts: dict[str, Account] = {}
        self.replaced: set[str] = set()
        self.running = True

    def tick(self) -> None:
        while self.running:
            socketio.sleep(0.5)
            with self.lock:
                if not self.running:
                    break
                for account in self.accounts.values():
                    try:
                        account.tick()
                    except Exception:
                        logger.exception("V3 playback timeout processing failed")

    def application(self, user: str) -> Account:
        if user not in self.accounts:
            self.accounts[user] = Account(user, _send, SyncStore())
        return self.accounts[user]

    def register(self, user: str, sid: str, p: dict) -> tuple:
        from .broadcast_store import isPermanentDeviceDecommissioned

        info = state.get_session(sid)
        check(info and info["authenticated"] and info["userName"] == user
              and sid not in self.replaced, "unauthorized")
        config = current_app.config["WEBAPP"]
        readiness = get_effective_profile_readiness(
            config, allow_local_test_evidence=is_local_test_evidence_allowed(config, current_app.testing)
        )
        check(readiness["core"], "capability_unavailable")
        check(not isPermanentDeviceDecommissioned(user, p["clientId"], p["deviceSessionId"]), "forbidden")
        account = self.application(user)
        caps = dict(p["capabilities"])
        caps["canHandoff"] &= readiness["handoff"]
        caps["canSyncPlay"] &= readiness["broadcast"]
        existing = account.devices.get(p["clientId"])
        if existing and existing.sid == sid:
            check(existing.ref["deviceSessionId"] == p["deviceSessionId"] and
                  existing.profile["capabilities"] == caps and existing.profile["roles"] == p["roles"],
                  "target_changed")
        else:
            check(not state.get_client_for_sid(sid), "target_changed")
            profile = dict(p, capabilities=caps, connectionEpoch=next(epochs))
            client = Client(sid, profile)
            state.register_client(sid, client.name, dict(profile, userName=user))
            if existing:
                self.replaced.add(existing.sid)
            account.attach(client)
        reply = {"protocolVersion": PROTOCOL, "clientId": p["clientId"],
                 "deviceSessionId": p["deviceSessionId"], "serverTimeMs": account.now(),
                 "negotiatedCapabilities": caps}
        return account, reply


def playback_devices_v3(user_name: Optional[str]) -> dict:
    """HTTP adapter. Only the existing server-side administrator view requests all users."""
    runtime = current_app.extensions.get("emo_v3")
    empty = {"devices": [], "groups": [], "complete": False}
    if not runtime:
        return empty
    with runtime.lock:
        if user_name is not None:
            account = runtime.accounts.get(user_name)
            return account.listing() if account else empty
        for name, account in runtime.accounts.items():
            data = account.listing(full=True)
            for row in data["devices"]:
                entry = state.get_client(row["clientId"], name)
                if entry:
                    row.update(connectedAt=entry["connectedAt"], lastSeenAt=entry["lastSeenAt"])
            for key in ("devices", "groups"):
                empty[key].extend(dict(row, userName=name) for row in data[key])
        empty["complete"] = True
        return empty


def init_socketio(app) -> SocketIO:
    config = app.config["WEBAPP"]
    safety.configure(config)
    safety.begin_startup_recovery()
    try:
        socketio.init_app(
            app, path="/emo/ws", max_http_buffer_size=MAX_BYTES, async_handlers=False,
            cors_allowed_origins=resolve_allowed_origins(config, development=config.get("emo_development_mode", False)),
            ping_interval=config.get("emo_socketio_ping_interval", 25),
            ping_timeout=config.get("emo_socketio_ping_timeout", 20),
        )
        with connection_scope(reuse=True):
            EmoSyncState.create_table(safe=True)
        runtime = Runtime()
        app.extensions["emo_v3"] = runtime
        safety.complete_startup_recovery()
        if not app.testing:
            socketio.start_background_task(runtime.tick)
        logger.info("emo event=playback_protocol protocol_version=%s", PROTOCOL)
    except Exception:
        safety.fail_startup_recovery()
        raise
    return socketio


def begin_shutdown(timeout_seconds: Optional[float] = None) -> bool:
    if timeout_seconds is None:
        timeout_seconds = current_app.config["WEBAPP"].get("emo_strict_shutdown_grace_seconds", 5)
    drained = safety.begin_shutdown(float(timeout_seconds))
    runtime = current_app.extensions["emo_v3"]
    runtime.running = False
    for sid in state.list_session_sids():
        socketio.server.disconnect(sid, namespace="/emo")
    return drained


class EmoNamespace(Namespace):
    def on_connect(self) -> Optional[bool]:
        if (not current_app.config["WEBAPP"].get("emo_ws_enabled", True)
                or not safety.accepts_connections() or not state.try_register_session(
                    request.sid, request.remote_addr or "unknown",
                    safety.limit("unauthenticated_connections_per_ip"),
                )):
            return False
        _log_socket_access("connect")
        return None

    def on_disconnect(self, _reason: object = None) -> None:
        runtime = current_app.extensions["emo_v3"]
        with runtime.lock:
            runtime.replaced.discard(request.sid)
            info, profile = state.unregister_session(request.sid)
            if info:
                safety.clear_connection(info["connectionNonce"])
            if profile:
                account = runtime.accounts.get(profile["userName"])
                client = account and account.devices.get(profile["clientId"])
                if client and client.sid == request.sid:
                    account.detach(client)
        _log_socket_access("disconnect")

    def on_message(self, message: dict) -> None:
        sid = request.sid
        if (not isinstance(message, dict) or not identifier(message.get("requestId"))
                or not identifier(message.get("action"))):
            socketio.server.disconnect(sid, namespace="/emo")
            return
        action, rid = message["action"], message["requestId"]
        if not safety.begin_request():
            return
        try:
            validate_request(message)
            info = state.touch_session(sid)
            check(info, "unauthorized")
            if "connectionNonce" in message or "connectionEpoch" in message:
                check(message.get("connectionNonce") == info["connectionNonce"] and
                      type(message.get("connectionEpoch")) is int and
                      message["connectionEpoch"] == info["connectionEpoch"], "target_changed")
            p = message["payload"]
            feedback = info["authenticated"] and action in (
                "command.result", "handoff.complete", "sync.ready", "sync.promoted", "device.state.report",
            )
            if not feedback:
                retry = safety.check_rate_limit(info["connectionNonce"], action, p)
                check(not retry, "rate_limited", retryAfterMs=retry)
            if action == "auth.login":
                check(not info["authenticated"], "unauthorized")
                user = _authenticate(p)
                check(user, "unauthorized")
                check(state.try_authenticate_session(sid, user, safety.limit("authenticated_connections_per_user")),
                      "rate_limited")
                _send(sid, "system", "system.ack",
                      {"authenticated": True, "userName": user, "action": action}, rid)
                return
            user = info["userName"]
            check(user and info["authenticated"], "unauthorized")
            runtime = current_app.extensions["emo_v3"]
            with runtime.lock:
                if action == "device.register":
                    account, reply = runtime.register(user, sid, p)
                    _send(sid, "system", "system.ack", dict(reply, action=action), rid)
                    account.changed()
                    client = account.devices.get(p["clientId"])
                    if client and client.sid == sid:
                        account.groups.resume(client)
                    return
                account = runtime.accounts.get(user)
                client = account and account.devices.get(info["clientId"])
                current = client and client.sid == sid and state.matches_current_physical_generation(
                    user, client.name, client.ref["deviceSessionId"], sid,
                    info["connectionNonce"], info["connectionEpoch"],
                )
                if feedback:
                    expected = account.rate_class(client, action, p) if current else None
                    retry = safety.check_rate_limit(info["connectionNonce"], action, p, rate_class=expected)
                    check(not retry, "rate_limited", retryAfterMs=retry)
                check(current, "unauthorized")
                if action == "system.ping":
                    state.record_clock_ping(sid)
                    _send(sid, "system", "system.pong", {"serverTimeMs": account.now()}, rid)
                    return
                reply = account.handle(client, action, p)
                _send(sid, "system", "system.ack", dict(reply, action=action), rid)
                if action in ("handoff.start", "handoff.complete", "sync.promoted", "sync.ready"):
                    _trace_operation(action, dict(reply, membershipId=p.get("membershipId")))
        except Rejected as exc:
            _send(sid, "system", "system.error", {
                "action": action, "code": exc.code, "message": exc.code, **exc.details,
            }, rid)
        except Exception as exc:
            logger.error("emo event=v3_message_failure error=%s", type(exc).__name__)
            _send(sid, "system", "system.error", {
                "action": action, "code": "internal_error", "message": "Internal server error",
            }, rid)
        finally:
            safety.finish_request()


socketio.on_namespace(EmoNamespace("/emo"))
