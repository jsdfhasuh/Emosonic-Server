import secrets
import threading
import time
from contextlib import contextmanager
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .handoff_offers import DepartureOffers


DEFAULT_CLIENT_STALE_SECONDS = 90
STRICT_CONNECTION_EPOCH = 1


def _new_connection_nonce() -> str:
    return secrets.token_urlsafe(32)


def _timestamp_ms(now=None):
    now = time.time() if now is None else now
    return int(now * 1000)


def _timestamp_ms_from_payload(payload, now=None):
    if not isinstance(payload, dict):
        return _timestamp_ms(now)
    server_updated_at_ms = payload.get("serverUpdatedAtMs")
    if isinstance(server_updated_at_ms, (int, float)):
        return int(server_updated_at_ms)
    updated_at = payload.get("updatedAt")
    if isinstance(updated_at, (int, float)):
        return int(updated_at * 1000)
    return _timestamp_ms(now)


def _int_or_default(value, default=0):
    if type(value) is int:
        return value
    return default


def _playback_context_timeline_id(playback_context_id):
    return f"playback:{playback_context_id}"


def _queue_track_id(queue_song_ids, current_index):
    if queue_song_ids and 0 <= current_index < len(queue_song_ids):
        return queue_song_ids[current_index]
    return None


def _require_non_empty_generation_string(value, field_name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("%s must be a non-empty string" % field_name)
    return value


_physical_generation_lifecycle_locks = {}
_physical_generation_lifecycle_locks_guard = threading.Lock()


@contextmanager
def strictPhysicalGenerationLockSet(
    generation_keys: Iterable[Tuple[str, str]],
) -> Iterator[None]:
    """Serialize live replacement and dispatch for stable client keys."""
    normalized_keys = []
    for generation_key in generation_keys:
        if (
            not isinstance(generation_key, tuple)
            or len(generation_key) != 2
        ):
            raise ValueError("Physical generation key must be a pair")
        user_name = _require_non_empty_generation_string(
            generation_key[0],
            "userName",
        )
        client_id = _require_non_empty_generation_string(
            generation_key[1],
            "clientId",
        )
        normalized_keys.append((user_name, client_id))
    normalized_keys = sorted(set(normalized_keys))
    locks = []
    with _physical_generation_lifecycle_locks_guard:
        for generation_key in normalized_keys:
            locks.append(
                _physical_generation_lifecycle_locks.setdefault(
                    generation_key,
                    threading.RLock(),
                )
            )
    for lifecycle_lock in locks:
        lifecycle_lock.acquire()
    try:
        yield
    finally:
        for lifecycle_lock in reversed(locks):
            lifecycle_lock.release()


class QueueRevisionMismatchError(Exception):
    def __init__(self, current_revision):
        super().__init__("Queue revision mismatch")
        self.current_revision = current_revision


class ClientSeqStaleError(Exception):
    def __init__(self, current_seq):
        super().__init__("Client sequence is stale")
        self.current_seq = current_seq


class PlaybackAuthorityMismatchError(Exception):
    def __init__(self, current_authority_client_id):
        super().__init__("Playback authority mismatch")
        self.current_authority_client_id = current_authority_client_id


class PlaybackControlVersionMismatchError(Exception):
    def __init__(self, current_control_version):
        super().__init__("Playback control version mismatch")
        self.current_control_version = current_control_version


class PlaybackContextConflictError(Exception):
    def __init__(self, playback_context_id, existing_context=None):
        super().__init__("Playback context already belongs to another resource")
        self.playback_context_id = playback_context_id
        self.existing_context = dict(existing_context or {})


class WebSocketState:
    def __init__(self):
        self._lock = threading.RLock()
        # sid -> session metadata for each live Socket.IO connection
        self._sessions = {}
        # clientId -> sid lookup for command routing
        self._client_to_sid = {}
        # clientId -> registered device metadata
        self._clients = {}
        # follower clientId -> server-owned follow relationship
        self._follow_relationships = {}
        # prepareId -> pending two-phase playback control state
        self._pending_prepares = {}
        # playbackContextId -> server-owned playback context
        self._playback_contexts = {}
        # (playbackContextId, clientId) -> device feedback state
        self._device_playback_states = {}
        # (playbackContextId, clientId, connectionNonce, connectionEpoch) -> sequence record
        self._strict_feedback_sequences = {}
        # (userName, clientId, deviceSessionId) -> live device volume state
        self._device_volume_states = {}
        # (userName, clientId, deviceSessionId, connectionNonce, connectionEpoch) -> sequence record
        self._strict_device_volume_sequences = {}
        # handoffId -> playback authority handoff state
        self._handoffs = {}
        # (userName, requestId) -> handoffId for idempotent start requests
        self._handoff_request_index = {}
        self.departure_offers = DepartureOffers()
        # sid -> subscribed playbackContextIds
        self._playback_context_subscriptions = {}

    @staticmethod
    def _client_key(user_name, client_id):
        return (user_name, client_id)

    def _find_client_key_locked(self, client_id, user_name=None):
        if user_name is not None:
            key = self._client_key(user_name, client_id)
            return key if key in self._clients else None
        matches = [key for key in self._clients if key[1] == client_id]
        return matches[0] if len(matches) == 1 else None

    def _clear_device_volume_state_locked(
        self,
        user_name,
        client_id,
        device_session_id=None,
    ):
        for key in list(self._device_volume_states):
            if key[0] != user_name or key[1] != client_id:
                continue
            if device_session_id is not None and key[2] != device_session_id:
                continue
            self._device_volume_states.pop(key, None)

    def register_session(self, sid, remote_address=None, now=None):
        now = time.time() if now is None else now
        with self._lock:
            self._sessions[sid] = {
                "sid": sid,
                "connectedAt": now,
                "lastSeenAt": now,
                "connectionNonce": _new_connection_nonce(),
                "connectionEpoch": STRICT_CONNECTION_EPOCH,
                "authenticated": False,
                "userName": None,
                "clientId": None,
                "remoteAddress": remote_address,
                "clockPingCount": 0,
                "lastClockPingAtMs": None,
            }

    def try_register_session(
        self,
        sid,
        remote_address,
        max_unauthenticated,
        now=None,
    ):
        now = time.time() if now is None else now
        with self._lock:
            current = sum(
                1
                for session_info in self._sessions.values()
                if not session_info.get("authenticated")
                and session_info.get("remoteAddress") == remote_address
            )
            if current >= max_unauthenticated:
                return None
            self._sessions[sid] = {
                "sid": sid,
                "connectedAt": now,
                "lastSeenAt": now,
                "connectionNonce": _new_connection_nonce(),
                "connectionEpoch": STRICT_CONNECTION_EPOCH,
                "authenticated": False,
                "userName": None,
                "clientId": None,
                "remoteAddress": remote_address,
                "clockPingCount": 0,
                "lastClockPingAtMs": None,
            }
            return dict(self._sessions[sid])

    def authenticate_session(self, sid, user_name):
        with self._lock:
            session_info = self._sessions.get(sid)
            if session_info is None:
                return None
            session_info["authenticated"] = True
            session_info["userName"] = user_name
            return dict(session_info)

    def try_authenticate_session(self, sid, user_name, max_authenticated):
        with self._lock:
            session_info = self._sessions.get(sid)
            if session_info is None:
                return None
            current = sum(
                1
                for other_sid, other_session in self._sessions.items()
                if other_sid != sid
                and other_session.get("authenticated")
                and other_session.get("userName") == user_name
            )
            if current >= max_authenticated:
                return None
            session_info["authenticated"] = True
            session_info["userName"] = user_name
            return dict(session_info)

    def get_session(self, sid):
        with self._lock:
            session_info = self._sessions.get(sid)
            return dict(session_info) if session_info is not None else None

    def count_unauthenticated_sessions(self, remote_address, exclude_sid=None):
        with self._lock:
            return sum(
                1
                for sid, session_info in self._sessions.items()
                if sid != exclude_sid
                and not session_info.get("authenticated")
                and session_info.get("remoteAddress") == remote_address
            )

    def count_authenticated_sessions(self, user_name, exclude_sid=None):
        with self._lock:
            return sum(
                1
                for sid, session_info in self._sessions.items()
                if sid != exclude_sid
                and session_info.get("authenticated")
                and session_info.get("userName") == user_name
            )

    def list_session_sids(self):
        with self._lock:
            return list(self._sessions)

    def register_client(self, sid, client_id, info, now=None):
        # Registered device metadata usually includes userName, deviceName,
        # roles, sessionId, capabilities, clientId, and connectedAt.
        now = time.time() if now is None else now
        client_info = dict(info)
        client_info["clientId"] = client_id
        client_info["connectedAt"] = now
        client_info["lastSeenAt"] = now
        client_key = self._client_key(client_info.get("userName"), client_id)
        with strictPhysicalGenerationLockSet((client_key,)):
            with self._lock:
                previous_sid = self._client_to_sid.get(client_key)
                if previous_sid is not None and previous_sid != sid:
                    previous_client = self._clients.get(client_key) or {}
                    self._clear_device_volume_state_locked(
                        client_info.get("userName"),
                        client_id,
                        previous_client.get("deviceSessionId"),
                    )
                    previous_session = self._sessions.get(previous_sid)
                    if previous_session is not None:
                        previous_session["clientId"] = None
                self._clients[client_key] = client_info
                self._client_to_sid[client_key] = sid
                session_info = self._sessions.get(sid)
                if session_info is not None:
                    session_info["clientId"] = client_id
                    session_info["lastSeenAt"] = now
                    session_info["clockPingCount"] = 0
                    session_info["lastClockPingAtMs"] = None
                    if client_info.get("userName"):
                        session_info["userName"] = client_info["userName"]
                        session_info["authenticated"] = True
        return dict(client_info)

    def get_current_physical_generation(
        self,
        user_name,
        client_id,
        device_session_id,
        expected_sid=None,
    ):
        with self._lock:
            _require_non_empty_generation_string(user_name, "userName")
            _require_non_empty_generation_string(client_id, "clientId")
            _require_non_empty_generation_string(
                device_session_id,
                "deviceSessionId",
            )
            if expected_sid is not None:
                _require_non_empty_generation_string(expected_sid, "expectedSid")

            client_key = self._client_key(user_name, client_id)
            sid = self._client_to_sid.get(client_key)
            if sid is None or (expected_sid is not None and sid != expected_sid):
                return None
            session_info = self._sessions.get(sid)
            if session_info is None or not session_info.get("authenticated"):
                return None
            if (
                session_info.get("userName") != user_name
                or session_info.get("clientId") != client_id
            ):
                return None
            client_info = self._clients.get(client_key)
            if client_info is None:
                return None
            if (
                client_info.get("userName") != user_name
                or client_info.get("clientId") != client_id
                or client_info.get("deviceSessionId") != device_session_id
            ):
                return None
            connection_nonce = session_info.get("connectionNonce")
            connection_epoch = session_info.get("connectionEpoch")
            if (
                not isinstance(connection_nonce, str)
                or not connection_nonce.strip()
                or type(connection_epoch) is not int
                or connection_epoch != STRICT_CONNECTION_EPOCH
            ):
                return None
            return {
                "sid": sid,
                "userName": user_name,
                "clientId": client_id,
                "deviceSessionId": device_session_id,
                "connectionNonce": connection_nonce,
                "connectionEpoch": connection_epoch,
            }

    def matches_current_physical_generation(
        self,
        user_name,
        client_id,
        device_session_id,
        sid,
        connection_nonce,
        connection_epoch,
    ):
        with self._lock:
            _require_non_empty_generation_string(user_name, "userName")
            _require_non_empty_generation_string(client_id, "clientId")
            _require_non_empty_generation_string(
                device_session_id,
                "deviceSessionId",
            )
            _require_non_empty_generation_string(sid, "sid")
            _require_non_empty_generation_string(
                connection_nonce,
                "connectionNonce",
            )
            if (
                type(connection_epoch) is not int
                or connection_epoch != STRICT_CONNECTION_EPOCH
            ):
                raise ValueError("connectionEpoch must be exactly 1")

            client_key = self._client_key(user_name, client_id)
            if self._client_to_sid.get(client_key) != sid:
                return False
            session_info = self._sessions.get(sid)
            if session_info is None or not session_info.get("authenticated"):
                return False
            if (
                session_info.get("userName") != user_name
                or session_info.get("clientId") != client_id
                or session_info.get("connectionNonce") != connection_nonce
                or session_info.get("connectionEpoch") != connection_epoch
            ):
                return False
            client_info = self._clients.get(client_key)
            if client_info is None:
                return False
            return (
                client_info.get("userName") == user_name
                and client_info.get("clientId") == client_id
                and client_info.get("deviceSessionId") == device_session_id
            )

    def record_clock_ping(self, sid, now=None):
        now = time.time() if now is None else now
        with self._lock:
            session_info = self._sessions.get(sid)
            if session_info is None or not session_info.get("clientId"):
                return None
            session_info["clockPingCount"] = (
                _int_or_default(session_info.get("clockPingCount")) + 1
            )
            session_info["lastClockPingAtMs"] = _timestamp_ms(now)
            return {
                "connectionNonce": session_info.get("connectionNonce"),
                "clockPingCount": session_info["clockPingCount"],
                "lastClockPingAtMs": session_info["lastClockPingAtMs"],
            }

    def get_clock_gate_for_client(self, user_name, client_id):
        with self._lock:
            client_key = self._client_key(user_name, client_id)
            sid = self._client_to_sid.get(client_key)
            session_info = None if sid is None else self._sessions.get(sid)
            if session_info is None:
                return None
            return {
                "sid": sid,
                "connectionNonce": session_info.get("connectionNonce"),
                "clockPingCount": _int_or_default(
                    session_info.get("clockPingCount")
                ),
                "lastClockPingAtMs": session_info.get(
                    "lastClockPingAtMs"
                ),
            }

    def touch_session(self, sid, now=None):
        now = time.time() if now is None else now
        with self._lock:
            session_info = self._sessions.get(sid)
            if session_info is None:
                return None
            session_info["lastSeenAt"] = now
            client_id = session_info.get("clientId")
            client_key = self._client_key(session_info.get("userName"), client_id)
            if client_id and self._client_to_sid.get(client_key) == sid:
                client_info = self._clients.get(client_key)
                if client_info is not None:
                    client_info["lastSeenAt"] = now
            return dict(session_info)

    def prune_stale_clients(
        self,
        stale_after_seconds=DEFAULT_CLIENT_STALE_SECONDS,
        now=None,
        pre_remove_callback=None,
        lifecycle_key_resolver=None,
    ):
        if stale_after_seconds is None or stale_after_seconds <= 0:
            return []

        now = time.time() if now is None else now
        while True:
            with self._lock:
                observed = []
                for client_key, client_info in self._clients.items():
                    last_seen_at = client_info.get("lastSeenAt") or client_info.get(
                        "connectedAt"
                    )
                    if (
                        last_seen_at is None
                        or now - last_seen_at <= stale_after_seconds
                    ):
                        continue
                    sid = self._client_to_sid.get(client_key)
                    session_info = (
                        None if sid is None else self._sessions.get(sid)
                    )
                    observed.append(
                        (
                            client_key,
                            dict(client_info),
                            None if session_info is None else dict(session_info),
                            sid,
                        )
                    )
            if not observed:
                return []

            lifecycle_keys = {item[0] for item in observed}
            if lifecycle_key_resolver is not None:
                for _client_key, client_info, session_info, _sid in observed:
                    lifecycle_keys.update(
                        lifecycle_key_resolver(client_info, session_info) or ()
                    )

            removed = []
            retry = False
            with strictPhysicalGenerationLockSet(lifecycle_keys):
                current_observed = []
                for client_key, _client_info, _session_info, _sid in observed:
                    with self._lock:
                        client_info = self._clients.get(client_key)
                        if client_info is None:
                            continue
                        last_seen_at = client_info.get("lastSeenAt") or client_info.get(
                            "connectedAt"
                        )
                        if (
                            last_seen_at is None
                            or now - last_seen_at <= stale_after_seconds
                        ):
                            continue
                        sid = self._client_to_sid.get(client_key)
                        session_info = (
                            None if sid is None else self._sessions.get(sid)
                        )
                        current_observed.append(
                            (
                                client_key,
                                dict(client_info),
                                None
                                if session_info is None
                                else dict(session_info),
                                sid,
                            )
                        )
                if lifecycle_key_resolver is not None:
                    current_keys = {item[0] for item in current_observed}
                    for (
                        _client_key,
                        client_info,
                        session_info,
                        _sid,
                    ) in current_observed:
                        current_keys.update(
                            lifecycle_key_resolver(client_info, session_info) or ()
                        )
                    if not current_keys <= lifecycle_keys:
                        retry = True
                if retry:
                    continue

                for (
                    client_key,
                    callback_client,
                    callback_session,
                    observed_sid,
                ) in current_observed:
                    if pre_remove_callback is not None:
                        pre_remove_callback(callback_client, callback_session)
                    with self._lock:
                        client_info = self._clients.get(client_key)
                        if client_info is None:
                            continue
                        last_seen_at = client_info.get("lastSeenAt") or client_info.get(
                            "connectedAt"
                        )
                        if (
                            last_seen_at is None
                            or now - last_seen_at <= stale_after_seconds
                            or self._client_to_sid.get(client_key) != observed_sid
                        ):
                            continue
                        client_id = client_info.get("clientId")
                        if observed_sid is not None:
                            session_info = self._sessions.get(observed_sid)
                            if (
                                session_info is not None
                                and session_info.get("clientId") == client_id
                            ):
                                session_info["clientId"] = None
                        self._client_to_sid.pop(client_key, None)
                        removed_client = self._clients.pop(client_key)
                        self._clear_device_volume_state_locked(
                            removed_client.get("userName"),
                            client_id,
                            removed_client.get("deviceSessionId"),
                        )
                        self._deactivate_follow_relationships_for_client_locked(
                            client_id,
                            now=now,
                        )
                        removed.append(removed_client)
            return [dict(client) for client in removed]

    def unregister_session(self, sid):
        with self._lock:
            observed_session = self._sessions.get(sid)
            observed_client_id = (
                None
                if observed_session is None
                else observed_session.get("clientId")
            )
            observed_key = (
                self._client_key(
                    observed_session.get("userName"),
                    observed_client_id,
                )
                if observed_session is not None and observed_client_id
                else None
            )

        lifecycle_keys = () if observed_key is None else (observed_key,)
        with strictPhysicalGenerationLockSet(lifecycle_keys):
            with self._lock:
                session_info = self._sessions.pop(sid, None)
                if session_info is None:
                    return None, None
                self._playback_context_subscriptions.pop(sid, None)
                client_id = session_info.get("clientId")
                client_info = None
                if client_id:
                    client_key = self._client_key(
                        session_info.get("userName"),
                        client_id,
                    )
                    current_sid = self._client_to_sid.get(client_key)
                    if current_sid == sid:
                        self._client_to_sid.pop(client_key, None)
                        client_info = self._clients.pop(client_key, None)
                        if client_info is not None:
                            self._clear_device_volume_state_locked(
                                client_info.get("userName"),
                                client_id,
                                client_info.get("deviceSessionId"),
                            )
                        self._deactivate_follow_relationships_for_client_locked(
                            client_id
                        )
                return session_info, client_info

    def get_client(self, client_id, user_name=None):
        with self._lock:
            client_key = self._find_client_key_locked(client_id, user_name=user_name)
            client = None if client_key is None else self._clients.get(client_key)
            return dict(client) if client is not None else None

    def get_sid_for_client(self, client_id, user_name=None):
        with self._lock:
            client_key = self._find_client_key_locked(client_id, user_name=user_name)
            return None if client_key is None else self._client_to_sid.get(client_key)

    def get_client_for_sid(self, sid):
        # Resolve the current sending device from a live Socket.IO sid.
        with self._lock:
            session_info = self._sessions.get(sid)
            if session_info is None or not session_info.get("clientId"):
                return None
            client_key = self._client_key(
                session_info.get("userName"), session_info["clientId"]
            )
            client = self._clients.get(client_key)
            return dict(client) if client is not None else None

    def list_clients(self, user_name=None, stale_after_seconds=None, now=None):
        if stale_after_seconds is not None:
            self.prune_stale_clients(stale_after_seconds, now=now)
        with self._lock:
            clients = []
            for client in self._clients.values():
                if user_name is not None and client.get("userName") != user_name:
                    continue
                clients.append(dict(client))
            return clients

    def list_sids(self, user_name=None, exclude_sid=None):
        with self._lock:
            items = []
            for sid, session_info in self._sessions.items():
                if exclude_sid is not None and sid == exclude_sid:
                    continue
                client_id = session_info.get("clientId")
                if not client_id:
                    continue
                client_key = self._client_key(session_info.get("userName"), client_id)
                client = self._clients.get(client_key)
                if client is None:
                    continue
                if user_name is not None and client.get("userName") != user_name:
                    continue
                items.append((sid, dict(client)))
            return items

    def list_strict_controller_sids(self, user_name):
        with self._lock:
            items = []
            for sid, session_info in self._sessions.items():
                if (
                    not session_info.get("authenticated")
                    or session_info.get("userName") != user_name
                ):
                    continue
                client_id = session_info.get("clientId")
                if not client_id:
                    continue
                client_key = self._client_key(user_name, client_id)
                if self._client_to_sid.get(client_key) != sid:
                    continue
                client = self._clients.get(client_key)
                if client is None:
                    continue
                if "controller" not in (client.get("roles") or []):
                    continue
                capabilities = client.get("capabilities")
                if (
                    not isinstance(capabilities, dict)
                    or capabilities.get("playbackContextV2") is not True
                ):
                    continue
                items.append(sid)
            return sorted(items)

    def subscribe_playback_context(self, sid, playback_context_id):
        if not playback_context_id:
            return []
        with self._lock:
            subscriptions = self._playback_context_subscriptions.setdefault(sid, set())
            subscriptions.add(playback_context_id)
            return sorted(subscriptions)

    def unsubscribe_playback_context(self, sid, playback_context_id=None):
        with self._lock:
            if sid not in self._playback_context_subscriptions:
                return []
            if playback_context_id is None:
                self._playback_context_subscriptions[sid].clear()
            else:
                self._playback_context_subscriptions[sid].discard(playback_context_id)
            subscriptions = self._playback_context_subscriptions[sid]
            if not subscriptions:
                self._playback_context_subscriptions.pop(sid, None)
                return []
            return sorted(subscriptions)

    def list_playback_context_subscribers(
        self,
        playback_context_id,
        user_name=None,
        exclude_sid=None,
    ):
        with self._lock:
            items = []
            for sid, subscriptions in self._playback_context_subscriptions.items():
                if exclude_sid is not None and sid == exclude_sid:
                    continue
                if playback_context_id not in subscriptions:
                    continue
                session_info = self._sessions.get(sid)
                if session_info is None:
                    continue
                if user_name is not None and session_info.get("userName") != user_name:
                    continue
                items.append(sid)
            return items

    def clear_playback_context_subscriptions(self, playback_context_id):
        if not playback_context_id:
            return 0
        with self._lock:
            cleared = 0
            for sid, subscriptions in list(self._playback_context_subscriptions.items()):
                if playback_context_id not in subscriptions:
                    continue
                subscriptions.discard(playback_context_id)
                cleared += 1
                if not subscriptions:
                    self._playback_context_subscriptions.pop(sid, None)
            return cleared

    def list_context_participant_sids(
        self,
        playback_context_id,
        user_name=None,
        exclude_sid=None,
    ):
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            participant_client_ids = set()
            if context is not None and context.get("authorityClientId"):
                participant_client_ids.add(context.get("authorityClientId"))
            for state_context_id, client_id in self._device_playback_states:
                if state_context_id == playback_context_id:
                    participant_client_ids.add(client_id)

            items = []
            for client_id in participant_client_ids:
                client_key = self._find_client_key_locked(
                    client_id,
                    user_name=user_name,
                )
                sid = None if client_key is None else self._client_to_sid.get(client_key)
                if sid is None or sid == exclude_sid:
                    continue
                client = self._clients.get(client_key)
                if client is None:
                    continue
                if user_name is not None and client.get("userName") != user_name:
                    continue
                items.append(sid)
            return items

    def _copy_playback_context_locked(self, context):
        copied = dict(context)
        copied["queueSongIds"] = list(context.get("queueSongIds") or [])
        copied["sessionId"] = context.get("playbackContextId")
        copied["sourceClientId"] = context.get("authorityClientId")
        copied["timelineId"] = context.get("timelineId") or _playback_context_timeline_id(
            context.get("playbackContextId")
        )
        copied["authoritative"] = True
        return copied

    def _get_or_create_playback_context_locked(
        self,
        playback_context_id,
        user_name=None,
        authority_client_id=None,
        queue_song_ids=None,
        current_index=0,
        position_ms=0,
        now=None,
    ):
        context = self._playback_contexts.get(playback_context_id)
        if context is not None:
            if authority_client_id and not context.get("authorityClientId"):
                context["authorityClientId"] = authority_client_id
            if user_name and not context.get("userName"):
                context["userName"] = user_name
            return context

        server_updated_at_ms = _timestamp_ms(now)
        queue_song_ids = list(queue_song_ids or [])
        track_id = _queue_track_id(queue_song_ids, current_index)
        context = {
            "playbackContextId": playback_context_id,
            "sessionId": playback_context_id,
            "userName": user_name,
            "authorityClientId": authority_client_id,
            "originClientId": authority_client_id,
            "timelineId": _playback_context_timeline_id(playback_context_id),
            "queueSongIds": queue_song_ids,
            "currentIndex": current_index,
            "trackId": track_id,
            "state": "stopped",
            "positionMs": position_ms,
            "volume": None,
            "queueRevision": 0,
            "controlVersion": 0,
            "version": 0,
            "epoch": 0,
            "serverUpdatedAtMs": server_updated_at_ms,
            "updatedAt": server_updated_at_ms / 1000,
            "authoritative": True,
        }
        self._playback_contexts[playback_context_id] = context
        return context

    def get_playback_context(self, playback_context_id):
        if not playback_context_id:
            return None
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            return None if context is None else self._copy_playback_context_locked(context)

    def create_playback_context(
        self,
        playback_context_id,
        device_session_id,
        user_name,
        authority_client_id,
        queue_song_ids=None,
        current_index=0,
        position_ms=0,
        now=None,
    ):
        if not playback_context_id:
            return None, False
        server_updated_at_ms = _timestamp_ms(now)
        queue_song_ids = list(queue_song_ids or [])
        track_id = _queue_track_id(queue_song_ids, current_index)
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            if context is not None:
                return self._copy_playback_context_locked(context), False

            context = {
                "playbackContextId": playback_context_id,
                "sessionId": playback_context_id,
                "userName": user_name,
                "authorityClientId": authority_client_id,
                "originClientId": authority_client_id,
                "timelineId": _playback_context_timeline_id(playback_context_id),
                "queueSongIds": queue_song_ids,
                "currentIndex": current_index,
                "trackId": track_id,
                "state": "stopped",
                "positionMs": position_ms,
                "volume": None,
                "queueRevision": 0,
                "controlVersion": 0,
                "version": 0,
                "epoch": 0,
                "deviceSessionId": device_session_id,
                "serverUpdatedAtMs": server_updated_at_ms,
                "updatedAt": server_updated_at_ms / 1000,
                "authoritative": True,
            }
            self._playback_contexts[playback_context_id] = context
            return self._copy_playback_context_locked(context), True

    def restore_playback_context(self, playback_context_id, payload, now=None):
        if not playback_context_id or payload is None:
            return None
        queue_song_ids = list(payload.get("queueSongIds") or [])
        current_index = _int_or_default(payload.get("currentIndex"), 0)
        server_updated_at_ms = _timestamp_ms_from_payload(payload, now)
        context = {
            "playbackContextId": playback_context_id,
            "sessionId": payload.get("sessionId") or playback_context_id,
            "userName": payload.get("userName"),
            "authorityClientId": payload.get("authorityClientId"),
            "originClientId": payload.get("originClientId"),
            "timelineId": payload.get("timelineId")
            or _playback_context_timeline_id(playback_context_id),
            "queueSongIds": queue_song_ids,
            "currentIndex": current_index,
            "trackId": payload.get("trackId")
            or _queue_track_id(queue_song_ids, current_index),
            "state": payload.get("state") or "stopped",
            "positionMs": _int_or_default(payload.get("positionMs"), 0),
            "volume": payload.get("volume"),
            "queueRevision": max(0, _int_or_default(payload.get("queueRevision"), 1)),
            "controlVersion": max(0, _int_or_default(payload.get("controlVersion"), 1)),
            "version": max(0, _int_or_default(payload.get("version"), 1)),
            "epoch": max(0, _int_or_default(payload.get("epoch"), 1)),
            "serverUpdatedAtMs": server_updated_at_ms,
            "updatedAt": server_updated_at_ms / 1000,
            "authoritative": True,
        }
        for field_name in (
            "authorityDeviceSessionId",
            "creationFingerprint",
            "lifecycle",
            "closedAtMs",
            "contextType",
            "broadcastId",
            "ownerClientId",
            "participants",
            "controlPolicy",
            "followDelayMs",
            "playbackRate",
            "updatedByClientId",
            "effectiveAtServerMs",
        ):
            if field_name in payload:
                context[field_name] = payload[field_name]
        with self._lock:
            self._playback_contexts[playback_context_id] = context
            return self._copy_playback_context_locked(context)

    def update_playback_context_queue(
        self,
        playback_context_id,
        device_session_id,
        queue_song_ids,
        current_index=0,
        position_ms=0,
        source_client_id=None,
        user_name=None,
        expected_queue_revision=None,
        now=None,
    ):
        if not playback_context_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        queue_song_ids = list(queue_song_ids or [])
        with self._lock:
            is_new_context = playback_context_id not in self._playback_contexts
            context = self._get_or_create_playback_context_locked(
                playback_context_id,
                user_name=user_name,
                authority_client_id=source_client_id,
                queue_song_ids=queue_song_ids,
                current_index=current_index,
                position_ms=position_ms,
                now=now,
            )
            current_revision = context.get("queueRevision", 0)
            if (
                expected_queue_revision is not None
                and expected_queue_revision != current_revision
            ):
                raise QueueRevisionMismatchError(current_revision)

            previous_queue_song_ids = list(context.get("queueSongIds") or [])
            previous_index = (
                context.get("currentIndex", 0)
                if previous_queue_song_ids
                else None
            )
            previous_track_id = context.get("trackId")
            previous_position_ms = context.get("positionMs", 0)
            previous_state = context.get("state") or "stopped"
            previous_authority_device_session_id = context.get(
                "authorityDeviceSessionId"
            )
            next_index = current_index if queue_song_ids else None
            next_track_id = _queue_track_id(queue_song_ids, current_index)
            if not context.get("authorityClientId") and source_client_id:
                context["authorityClientId"] = source_client_id
            binding_changed = bool(
                device_session_id
                and context.get("authorityClientId") == source_client_id
                and previous_authority_device_session_id != device_session_id
            )
            if binding_changed:
                context["authorityDeviceSessionId"] = device_session_id
            if not queue_song_ids:
                next_state = "idle"
            elif (
                is_new_context
                or not previous_queue_song_ids
                or previous_state == "idle"
            ):
                next_state = "paused"
            elif previous_state in {"playing", "paused", "stopped"}:
                next_state = previous_state
            else:
                next_state = "stopped"
            control_changed = (
                is_new_context
                or binding_changed
                or previous_index != next_index
                or previous_track_id != next_track_id
                or previous_position_ms != position_ms
                or previous_state != next_state
            )
            context["originClientId"] = source_client_id or context.get("originClientId")
            context["userName"] = user_name or context.get("userName")
            context["queueSongIds"] = queue_song_ids
            context["currentIndex"] = current_index
            context["trackId"] = next_track_id
            context["state"] = next_state
            context["positionMs"] = position_ms
            context["positionSampledAtServerMs"] = server_updated_at_ms
            context["queueRevision"] = current_revision + 1
            current_control_version = context.get("controlVersion", 0)
            context["controlVersion"] = (
                current_control_version + 1
                if control_changed or current_control_version == 0
                else current_control_version
            )
            context["version"] = context.get("version", 0) + 1
            if context.get("epoch", 0) == 0:
                context["epoch"] = 1
            elif binding_changed and not is_new_context:
                context["epoch"] = context.get("epoch", 0) + 1
            context["deviceSessionId"] = device_session_id
            context["sessionId"] = playback_context_id
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            return self._copy_playback_context_locked(context)

    def update_existing_playback_context_queue(
        self,
        playback_context_id,
        device_session_id,
        queue_song_ids,
        current_index=0,
        position_ms=0,
        source_client_id=None,
        user_name=None,
        expected_queue_revision=None,
        now=None,
    ):
        if not playback_context_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        queue_song_ids = list(queue_song_ids or [])
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            if context is None:
                return None

            current_revision = context.get("queueRevision", 0)
            if (
                expected_queue_revision is not None
                and expected_queue_revision != current_revision
            ):
                raise QueueRevisionMismatchError(current_revision)

            previous_queue_song_ids = list(context.get("queueSongIds") or [])
            previous_index = (
                context.get("currentIndex", 0)
                if previous_queue_song_ids
                else None
            )
            previous_track_id = context.get("trackId")
            previous_position_ms = context.get("positionMs", 0)
            previous_state = context.get("state") or "stopped"
            previous_authority_device_session_id = context.get(
                "authorityDeviceSessionId"
            )
            next_index = current_index if queue_song_ids else None
            next_track_id = _queue_track_id(queue_song_ids, current_index)
            binding_changed = bool(
                device_session_id
                and context.get("authorityClientId") == source_client_id
                and previous_authority_device_session_id != device_session_id
            )
            if binding_changed:
                context["authorityDeviceSessionId"] = device_session_id
            if not queue_song_ids:
                next_state = "idle"
            elif not previous_queue_song_ids or previous_state == "idle":
                next_state = "paused"
            elif previous_state in {"playing", "paused", "stopped"}:
                next_state = previous_state
            else:
                next_state = "stopped"
            control_changed = (
                binding_changed
                or previous_index != next_index
                or previous_track_id != next_track_id
                or previous_position_ms != position_ms
                or previous_state != next_state
            )
            context["originClientId"] = source_client_id or context.get("originClientId")
            context["userName"] = user_name or context.get("userName")
            context["queueSongIds"] = queue_song_ids
            context["currentIndex"] = current_index
            context["trackId"] = next_track_id
            context["state"] = next_state
            context["positionMs"] = position_ms
            context["positionSampledAtServerMs"] = server_updated_at_ms
            context["queueRevision"] = current_revision + 1
            current_control_version = context.get("controlVersion", 0)
            context["controlVersion"] = (
                current_control_version + 1
                if control_changed or current_control_version == 0
                else current_control_version
            )
            context["version"] = context.get("version", 0) + 1
            if context.get("epoch", 0) == 0:
                context["epoch"] = 1
            elif binding_changed:
                context["epoch"] = context.get("epoch", 0) + 1
            context["deviceSessionId"] = device_session_id
            context["sessionId"] = playback_context_id
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            return self._copy_playback_context_locked(context)

    def apply_playback_context_control(
        self,
        playback_context_id,
        updated_by_client_id,
        state_name=None,
        position_ms=None,
        current_index=None,
        control_version=None,
        now=None,
    ):
        if not playback_context_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            if context is None:
                return None
            if state_name is not None:
                context["state"] = state_name
            if position_ms is not None:
                context["positionMs"] = position_ms
            if current_index is not None:
                if type(current_index) is not int or current_index < 0:
                    raise ValueError("currentIndex must be a non-negative integer")
                queue_song_ids = context.get("queueSongIds") or []
                if current_index >= len(queue_song_ids):
                    raise ValueError("currentIndex is out of bounds")
                previous_index = context.get("currentIndex", 0)
                previous_track_id = context.get("trackId")
                context["currentIndex"] = current_index
                context["trackId"] = queue_song_ids[current_index]
                if (
                    previous_index != current_index
                    or previous_track_id != context.get("trackId")
                ):
                    context["queueRevision"] = context.get("queueRevision", 0) + 1
                    context["epoch"] = max(1, context.get("epoch", 0) + 1)
            context["originClientId"] = updated_by_client_id or context.get("originClientId")
            if control_version is None:
                control_version = context.get("controlVersion", 0) + 1
            context["controlVersion"] = control_version
            context["version"] = context.get("version", 0) + 1
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            return self._copy_playback_context_locked(context)

    def close_playback_context(
        self,
        playback_context_id,
        updated_by_client_id=None,
        state_name="closed",
        now=None,
    ):
        if not playback_context_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            if context is None:
                return None
            context["state"] = state_name
            context["originClientId"] = updated_by_client_id or context.get("originClientId")
            context["controlVersion"] = context.get("controlVersion", 0) + 1
            context["version"] = context.get("version", 0) + 1
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            return self._copy_playback_context_locked(context)

    def record_device_playback_state(
        self,
        playback_context_id,
        device_session_id,
        client_id,
        user_name,
        playback_state,
        is_authority=False,
        mode="normal",
        now=None,
    ):
        if not playback_context_id or not client_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        payload = dict(playback_state or {})
        payload.update(
            {
                "playbackContextId": playback_context_id,
                "deviceSessionId": device_session_id,
                "sessionId": device_session_id,
                "sourceClientId": client_id,
                "state": payload.get("state") or "unknown",
                "trackId": payload.get("trackId"),
                "positionMs": payload.get("positionMs", 0),
                "volume": payload.get("volume"),
                "isAuthority": bool(is_authority),
                "mode": mode,
                "serverUpdatedAtMs": server_updated_at_ms,
                "updatedAt": server_updated_at_ms / 1000,
            }
        )
        with self._lock:
            if is_authority:
                for (state_context_id, _client_id), device_state in self._device_playback_states.items():
                    if state_context_id == playback_context_id:
                        device_state["isAuthority"] = False
            self._device_playback_states[(playback_context_id, client_id)] = payload
            return dict(payload)

    def record_strict_device_playback_state(
        self,
        playback_context_id,
        device_session_id,
        client_id,
        user_name,
        playback_state,
        connection_nonce,
        connection_epoch=1,
        is_authority=False,
        now=None,
    ):
        client_seq = playback_state.get("clientSeq")
        sequence_key = (
            playback_context_id,
            client_id,
            connection_nonce,
            connection_epoch,
        )
        fingerprint = {
            key: playback_state.get(key)
            for key in (
                "playbackContextId",
                "deviceSessionId",
                "state",
                "trackId",
                "positionMs",
                "volume",
                "muted",
                "clientSeq",
            )
            if key in playback_state
        }
        server_updated_at_ms = _timestamp_ms(now)
        with self._lock:
            previous = self._strict_feedback_sequences.get(sequence_key)
            if previous is not None:
                previous_seq = previous["clientSeq"]
                if client_seq < previous_seq:
                    raise ClientSeqStaleError(previous_seq)
                if client_seq == previous_seq:
                    if previous["fingerprint"] != fingerprint:
                        raise ClientSeqStaleError(previous_seq)
                    return dict(previous["deviceState"]), False

            payload = dict(playback_state)
            payload.update(
                {
                    "playbackContextId": playback_context_id,
                    "deviceSessionId": device_session_id,
                    "sessionId": device_session_id,
                    "sourceClientId": client_id,
                    "state": payload["state"],
                    "positionMs": payload["positionMs"],
                    "isAuthority": bool(is_authority),
                    "mode": "normal",
                    "serverUpdatedAtMs": server_updated_at_ms,
                    "updatedAt": server_updated_at_ms / 1000,
                    "userName": user_name,
                }
            )
            self._device_playback_states[(playback_context_id, client_id)] = payload
            self._strict_feedback_sequences[sequence_key] = {
                "clientSeq": client_seq,
                "fingerprint": fingerprint,
                "deviceState": dict(payload),
            }
            return dict(payload), True

    def get_device_volume_state(
        self,
        user_name: str,
        client_id: str,
        device_session_id: str,
    ) -> Optional[Dict[str, object]]:
        with self._lock:
            volume_state = self._device_volume_states.get(
                (user_name, client_id, device_session_id)
            )
            return dict(volume_state) if volume_state is not None else None

    def record_strict_device_volume_state(
        self,
        user_name: str,
        client_id: str,
        device_session_id: str,
        volume_state: Dict[str, object],
        connection_nonce: str,
        connection_epoch: int = 1,
        now: Optional[float] = None,
    ) -> Tuple[Dict[str, object], bool]:
        client_seq = volume_state.get("clientSeq")
        sequence_key = (
            user_name,
            client_id,
            device_session_id,
            connection_nonce,
            connection_epoch,
        )
        fingerprint = {
            "deviceSessionId": device_session_id,
            "volume": volume_state.get("volume"),
            "clientSeq": client_seq,
        }
        server_updated_at_ms = _timestamp_ms(now)
        with self._lock:
            previous = self._strict_device_volume_sequences.get(sequence_key)
            if previous is not None:
                previous_seq = previous["clientSeq"]
                if client_seq < previous_seq:
                    raise ClientSeqStaleError(previous_seq)
                if client_seq == previous_seq:
                    if previous["fingerprint"] != fingerprint:
                        raise ClientSeqStaleError(previous_seq)
                    return dict(previous["volumeState"]), False

            payload = {
                "sourceClientId": client_id,
                "deviceSessionId": device_session_id,
                "volume": volume_state["volume"],
                "clientSeq": client_seq,
                "serverUpdatedAtMs": server_updated_at_ms,
            }
            self._device_volume_states[
                (user_name, client_id, device_session_id)
            ] = payload
            self._strict_device_volume_sequences[sequence_key] = {
                "clientSeq": client_seq,
                "fingerprint": fingerprint,
                "volumeState": dict(payload),
            }
            return dict(payload), True

    def clear_strict_feedback_connection(self, connection_nonce):
        with self._lock:
            for key in list(self._strict_feedback_sequences):
                if key[2] == connection_nonce:
                    self._strict_feedback_sequences.pop(key, None)
            for key in list(self._strict_device_volume_sequences):
                if key[3] == connection_nonce:
                    self._strict_device_volume_sequences.pop(key, None)

    def restore_strict_playback_contexts(self, playback_contexts):
        with self._lock:
            self._sessions.clear()
            self._clients.clear()
            self._client_to_sid.clear()
            self._playback_contexts.clear()
            self._device_playback_states.clear()
            self._strict_feedback_sequences.clear()
            self._device_volume_states.clear()
            self._strict_device_volume_sequences.clear()
            self._playback_context_subscriptions.clear()
            self._follow_relationships.clear()
            self._pending_prepares.clear()
            self._handoffs.clear()
            self._handoff_request_index.clear()
            self.departure_offers.clear()
        for playback_context in playback_contexts:
            self.restore_playback_context(
                playback_context.get("playbackContextId"),
                playback_context,
            )

    def get_device_playback_state(self, playback_context_id, client_id):
        with self._lock:
            playback_state = self._device_playback_states.get(
                (playback_context_id, client_id)
            )
            return dict(playback_state) if playback_state is not None else None

    def list_device_playback_states(self, playback_context_id):
        with self._lock:
            states = []
            for (state_context_id, _client_id), playback_state in self._device_playback_states.items():
                if state_context_id != playback_context_id:
                    continue
                states.append(dict(playback_state))
            return states

    def apply_authority_playback_update(
        self,
        playback_context_id,
        device_session_id,
        client_id,
        user_name,
        playback_state,
        create_if_missing=True,
        now=None,
    ):
        if not playback_context_id or not client_id:
            return None, False
        server_updated_at_ms = _timestamp_ms(now)
        playback_state = dict(playback_state or {})
        with self._lock:
            if create_if_missing:
                context = self._get_or_create_playback_context_locked(
                    playback_context_id,
                    user_name=user_name,
                    authority_client_id=client_id,
                    now=now,
                )
            else:
                context = self._playback_contexts.get(playback_context_id)
                if context is None:
                    return None, False
            authority_client_id = context.get("authorityClientId")
            authoritative = authority_client_id in (None, client_id)
            if not authoritative:
                return self._copy_playback_context_locked(context), False

            previous_track_id = context.get("trackId")
            previous_index = context.get("currentIndex", 0)
            previous_queue_song_ids = list(context.get("queueSongIds") or [])
            if not authority_client_id:
                context["authorityClientId"] = client_id
            context["originClientId"] = playback_state.get("originClientId") or client_id
            context["userName"] = user_name or context.get("userName")
            if "queueSongIds" in playback_state:
                queue_song_ids = playback_state.get("queueSongIds")
                if not isinstance(queue_song_ids, list):
                    raise ValueError("queueSongIds must be a list")
                context["queueSongIds"] = list(queue_song_ids)
            if "currentIndex" in playback_state:
                if type(playback_state.get("currentIndex")) is not int:
                    raise ValueError("currentIndex must be an integer")
                context["currentIndex"] = playback_state["currentIndex"]
            queue_song_ids = context.get("queueSongIds") or []
            current_index = context.get("currentIndex", 0)
            if current_index < 0:
                raise ValueError("currentIndex must be a non-negative integer")
            if queue_song_ids and current_index >= len(queue_song_ids):
                raise ValueError("currentIndex is out of bounds")
            if not queue_song_ids and current_index != 0:
                raise ValueError("empty queue must use currentIndex=0")
            if "trackId" in playback_state:
                context["trackId"] = playback_state.get("trackId")
            elif (
                previous_queue_song_ids != queue_song_ids
                or previous_index != current_index
                or context.get("trackId") is None
            ):
                context["trackId"] = _queue_track_id(
                    queue_song_ids,
                    current_index,
                )
            if "state" in playback_state:
                context["state"] = playback_state.get("state") or "unknown"
            if "positionMs" in playback_state:
                if (
                    type(playback_state.get("positionMs")) is not int
                    or playback_state.get("positionMs") < 0
                ):
                    raise ValueError("positionMs must be a non-negative integer")
                context["positionMs"] = playback_state.get("positionMs", 0)
            if "logicalVolume" in playback_state:
                context["volume"] = playback_state.get("logicalVolume")
            context["deviceSessionId"] = device_session_id
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            context["version"] = context.get("version", 0) + 1
            if context.get("epoch", 0) == 0:
                context["epoch"] = 1
            elif (
                previous_track_id != context.get("trackId")
                or previous_index != context.get("currentIndex", 0)
            ):
                context["epoch"] = context.get("epoch", 0) + 1
            if context.get("controlVersion", 0) <= 0:
                context["controlVersion"] = 1
            queue_identity_changed = (
                previous_queue_song_ids != context.get("queueSongIds", [])
                or previous_index != context.get("currentIndex", 0)
            )
            if context.get("queueRevision", 0) <= 0:
                context["queueRevision"] = 1
            elif queue_identity_changed:
                context["queueRevision"] = context.get("queueRevision", 0) + 1
            return self._copy_playback_context_locked(context), True

    def transfer_playback_authority(
        self,
        playback_context_id,
        source_client_id,
        target_client_id,
        target_device_session_id=None,
        expected_control_version=None,
        next_control_version=None,
        playback_state=None,
        origin_client_id=None,
        now=None,
    ):
        if not playback_context_id:
            return None
        server_updated_at_ms = _timestamp_ms(now)
        playback_state = dict(playback_state or {})
        with self._lock:
            context = self._playback_contexts.get(playback_context_id)
            if context is None:
                return None
            current_authority = context.get("authorityClientId")
            if current_authority != source_client_id:
                raise PlaybackAuthorityMismatchError(current_authority)
            current_control_version = context.get("controlVersion", 0)
            if (
                expected_control_version is not None
                and expected_control_version != current_control_version
            ):
                raise PlaybackControlVersionMismatchError(current_control_version)

            previous_track_id = context.get("trackId")
            previous_index = context.get("currentIndex", 0)
            context["authorityClientId"] = target_client_id
            if target_device_session_id is not None:
                context["authorityDeviceSessionId"] = target_device_session_id
            context["originClientId"] = origin_client_id or source_client_id
            if "queueSongIds" in playback_state:
                context["queueSongIds"] = list(playback_state.get("queueSongIds") or [])
            if isinstance(playback_state.get("currentIndex"), int):
                context["currentIndex"] = playback_state["currentIndex"]
            if "trackId" in playback_state:
                context["trackId"] = playback_state.get("trackId")
            if "state" in playback_state:
                context["state"] = playback_state.get("state") or "unknown"
            if "positionMs" in playback_state:
                context["positionMs"] = playback_state.get("positionMs", 0)
            if "logicalVolume" in playback_state:
                context["volume"] = playback_state.get("logicalVolume")
            context["controlVersion"] = (
                next_control_version
                if type(next_control_version) is int
                else current_control_version + 1
            )
            context["version"] = context.get("version", 0) + 1
            if context.get("epoch", 0) == 0:
                context["epoch"] = 1
            elif (
                previous_track_id != context.get("trackId")
                or previous_index != context.get("currentIndex", 0)
            ):
                context["epoch"] = context.get("epoch", 0) + 1
            else:
                context["epoch"] = context.get("epoch", 0) + 1
            context["serverUpdatedAtMs"] = server_updated_at_ms
            context["updatedAt"] = server_updated_at_ms / 1000
            return self._copy_playback_context_locked(context)

    def create_playback_handoff(
        self,
        handoff_id,
        request_id,
        playback_context_id,
        user_name,
        source_client_id,
        target_client_id,
        base_control_version,
        control_version,
        snapshot,
        prepare_id=None,
        origin_client_id=None,
        source_device_session_id=None,
        source_connection_nonce=None,
        source_connection_epoch=None,
        target_device_session_id=None,
        target_connection_nonce=None,
        target_connection_epoch=None,
        now=None,
    ):
        now_ms = _timestamp_ms(now)
        origin_client_id = origin_client_id or source_client_id
        request_key = (
            (user_name, origin_client_id, request_id)
            if user_name and origin_client_id and request_id
            else None
        )
        with self._lock:
            if request_key and request_key in self._handoff_request_index:
                existing_id = self._handoff_request_index[request_key]
                existing = self._handoffs.get(existing_id)
                if existing is not None:
                    return dict(existing)
            for handoff in self._handoffs.values():
                if handoff.get("playbackContextId") != playback_context_id:
                    continue
                if handoff.get("status") in ("preparing", "ready", "committed"):
                    raise PlaybackAuthorityMismatchError(
                        handoff.get("sourceClientId")
                    )
            handoff = {
                "handoffId": handoff_id,
                "requestId": request_id,
                "playbackContextId": playback_context_id,
                "userName": user_name,
                "sourceClientId": source_client_id,
                "targetClientId": target_client_id,
                "originClientId": origin_client_id,
                "status": "preparing",
                "baseControlVersion": base_control_version,
                "controlVersion": control_version,
                "snapshot": dict(snapshot or {}),
                "createdAtMs": now_ms,
                "updatedAtMs": now_ms,
            }
            generation = {
                "sourceDeviceSessionId": source_device_session_id,
                "sourceConnectionNonce": source_connection_nonce,
                "sourceConnectionEpoch": source_connection_epoch,
                "targetDeviceSessionId": target_device_session_id,
                "targetConnectionNonce": target_connection_nonce,
                "targetConnectionEpoch": target_connection_epoch,
            }
            handoff.update(
                {
                    field_name: value
                    for field_name, value in generation.items()
                    if value is not None
                }
            )
            if prepare_id is not None:
                handoff["prepareId"] = prepare_id
            self._handoffs[handoff_id] = handoff
            if request_key:
                self._handoff_request_index[request_key] = handoff_id
            return dict(handoff)

    def get_playback_handoff(self, handoff_id):
        with self._lock:
            handoff = self._handoffs.get(handoff_id)
            return dict(handoff) if handoff is not None else None

    def discard_playback_handoff(self, handoff_id):
        with self._lock:
            handoff = self._handoffs.pop(handoff_id, None)
            if handoff is None:
                return None
            request_key = (
                handoff.get("userName"),
                handoff.get("originClientId"),
                handoff.get("requestId"),
            )
            if self._handoff_request_index.get(request_key) == handoff_id:
                self._handoff_request_index.pop(request_key, None)
            return dict(handoff)

    def get_playback_handoff_by_request(self, user_name, origin_client_id, request_id):
        if not user_name or not origin_client_id or not request_id:
            return None
        with self._lock:
            handoff_id = self._handoff_request_index.get(
                (user_name, origin_client_id, request_id)
            )
            if handoff_id is None:
                return None
            handoff = self._handoffs.get(handoff_id)
            return dict(handoff) if handoff is not None else None

    def update_playback_handoff(
        self,
        handoff_id,
        status=None,
        error_code=None,
        error_message=None,
        prepare_id=None,
        complete_expires_at_ms=None,
        snapshot=None,
        now=None,
    ):
        now_ms = _timestamp_ms(now)
        with self._lock:
            handoff = self._handoffs.get(handoff_id)
            if handoff is None:
                return None
            if status is not None:
                handoff["status"] = status
            if error_code is not None:
                handoff["errorCode"] = error_code
            if error_message is not None:
                handoff["errorMessage"] = error_message
            if prepare_id is not None:
                handoff["prepareId"] = prepare_id
            if complete_expires_at_ms is not None:
                handoff["completeExpiresAtMs"] = complete_expires_at_ms
            if snapshot is not None:
                handoff["snapshot"] = dict(snapshot)
            handoff["updatedAtMs"] = now_ms
            return dict(handoff)

    def expire_playback_handoff_if_status(
        self,
        handoff_id,
        allowed_statuses,
        status,
        error_code=None,
        error_message=None,
        now=None,
    ):
        now_ms = _timestamp_ms(now)
        with self._lock:
            handoff = self._handoffs.get(handoff_id)
            if handoff is None:
                return None
            if handoff.get("status") not in set(allowed_statuses or []):
                return None
            expires_at_ms = handoff.get("completeExpiresAtMs")
            if expires_at_ms is None or now_ms < expires_at_ms:
                return None
            handoff["status"] = status
            if error_code is not None:
                handoff["errorCode"] = error_code
            if error_message is not None:
                handoff["errorMessage"] = error_message
            handoff["updatedAtMs"] = now_ms
            return dict(handoff)

    def fail_playback_handoffs_for_disconnect(
        self,
        user_name: str,
        client_id: str,
        device_session_id: str,
        connection_nonce: str,
        connection_epoch: int,
        now: Optional[float] = None,
    ) -> List[Dict[str, object]]:
        now_ms = _timestamp_ms(now)
        terminal = []
        with self._lock:
            for handoff in self._handoffs.values():
                if handoff.get("status") not in (
                    "preparing",
                    "ready",
                    "committed",
                    "committing",
                ):
                    continue
                target_matches = (
                    handoff.get("userName") == user_name
                    and handoff.get("targetClientId") == client_id
                    and handoff.get("targetDeviceSessionId")
                    == device_session_id
                    and handoff.get("targetConnectionNonce")
                    == connection_nonce
                    and handoff.get("targetConnectionEpoch")
                    == connection_epoch
                )
                source_matches = (
                    handoff.get("userName") == user_name
                    and handoff.get("sourceClientId") == client_id
                    and handoff.get("sourceDeviceSessionId")
                    == device_session_id
                    and handoff.get("sourceConnectionNonce")
                    == connection_nonce
                    and handoff.get("sourceConnectionEpoch")
                    == connection_epoch
                )
                if target_matches:
                    handoff["status"] = "failed"
                    handoff["errorCode"] = "target_disconnected"
                    handoff["errorMessage"] = "Handoff target disconnected"
                elif source_matches:
                    handoff["status"] = "cancelled"
                    handoff["errorCode"] = "source_disconnected"
                    handoff["errorMessage"] = "Handoff source disconnected"
                else:
                    continue
                prepare_id = handoff.get("prepareId")
                if prepare_id:
                    prepare = self._pending_prepares.get(prepare_id)
                    if prepare is not None and prepare.get("status") == "preparing":
                        prepare["status"] = handoff["status"]
                        prepare["updatedAtMs"] = now_ms
                handoff["updatedAtMs"] = now_ms
                terminal.append(dict(handoff))
        return terminal

    def start_follow_relationship(
        self,
        follower_client_id,
        follower_device_session_id,
        source_client_id,
        user_name,
        source_playback_context_id,
        now=None,
    ):
        if not follower_client_id or (
            not source_client_id and not source_playback_context_id
        ):
            return None
        now_ms = _timestamp_ms(now)
        relationship = {
            "followerClientId": follower_client_id,
            "followerDeviceSessionId": follower_device_session_id,
            "sourceClientId": source_client_id,
            "userName": user_name,
            "active": True,
            "createdAtMs": now_ms,
            "updatedAtMs": now_ms,
        }
        if source_playback_context_id is not None:
            relationship["sourcePlaybackContextId"] = source_playback_context_id
        with self._lock:
            existing = self._follow_relationships.get(follower_client_id)
            if existing is not None and existing.get("createdAtMs"):
                relationship["createdAtMs"] = existing["createdAtMs"]
            self._follow_relationships[follower_client_id] = relationship
        return dict(relationship)

    def transfer_follow_relationship_source(
        self,
        lease: Dict[str, object],
        previous_source_client_id: str,
    ) -> None:
        """Refresh an existing projection without recreating stopped Follow."""
        with self._lock:
            relationship = self._follow_relationships.get(lease["followerClientId"])
            if relationship is None or any(
                relationship.get(key) != expected
                for key, expected in (
                    ("userName", lease["userName"]),
                    ("followerDeviceSessionId", lease["followerDeviceSessionId"]),
                    ("sourcePlaybackContextId", lease["sourcePlaybackContextId"]),
                    ("sourceClientId", previous_source_client_id),
                )
            ):
                return
            relationship["sourceClientId"] = lease["sourceAuthorityClientId"]
            relationship["updatedAtMs"] = lease["updatedAtMs"]

    def remove_follow_relationship(self, follower_client_id):
        with self._lock:
            relationship = self._follow_relationships.pop(
                follower_client_id,
                None,
            )
            return None if relationship is None else dict(relationship)

    def deactivate_follow_relationships_for_follower(
        self,
        follower_client_id,
        now=None,
    ):
        now_ms = _timestamp_ms(now)
        with self._lock:
            relationship = self._follow_relationships.get(follower_client_id)
            if relationship is None or not relationship.get("active"):
                return []
            relationship["active"] = False
            relationship["updatedAtMs"] = now_ms
            return [dict(relationship)]

    def stop_follow_relationships_for_context(self, playback_context_id, now=None):
        now_ms = _timestamp_ms(now)
        stopped = []
        with self._lock:
            for relationship in self._follow_relationships.values():
                if (
                    relationship.get("active")
                    and relationship.get("sourcePlaybackContextId")
                    == playback_context_id
                ):
                    relationship["active"] = False
                    relationship["updatedAtMs"] = now_ms
                    stopped.append(dict(relationship))
        return stopped

    def create_prepare(
        self,
        prepare_id,
        action,
        timeline_id,
        target_client_ids,
        required_client_ids,
        control_version,
        commit_payload,
        created_at_ms,
        expires_at_ms,
        request_sid=None,
        request_id=None,
    ):
        prepare = {
            "prepareId": prepare_id,
            "action": action,
            "timelineId": timeline_id,
            "targetClientIds": list(target_client_ids),
            "requiredClientIds": list(required_client_ids),
            "readyClientIds": set(),
            "failedClientIds": set(),
            "controlVersion": control_version,
            "commitPayload": dict(commit_payload),
            "createdAtMs": created_at_ms,
            "expiresAtMs": expires_at_ms,
            "status": "preparing",
            "requestSid": request_sid,
            "requestId": request_id,
        }
        with self._lock:
            self.supersede_prepares_for_timeline(timeline_id)
            self._pending_prepares[prepare_id] = prepare
            return self._copy_prepare_locked(prepare)

    def _copy_prepare_locked(self, prepare):
        copied = dict(prepare)
        copied["targetClientIds"] = list(prepare.get("targetClientIds") or [])
        copied["requiredClientIds"] = list(prepare.get("requiredClientIds") or [])
        copied["readyClientIds"] = set(prepare.get("readyClientIds") or set())
        copied["failedClientIds"] = set(prepare.get("failedClientIds") or set())
        copied["commitPayload"] = dict(prepare.get("commitPayload") or {})
        return copied

    def get_prepare(self, prepare_id):
        with self._lock:
            prepare = self._pending_prepares.get(prepare_id)
            return None if prepare is None else self._copy_prepare_locked(prepare)

    def update_prepare_ready(self, prepare_id, client_id, ready):
        with self._lock:
            prepare = self._pending_prepares.get(prepare_id)
            if prepare is None:
                return None
            if prepare.get("status") != "preparing":
                return self._copy_prepare_locked(prepare)
            if client_id not in set(prepare.get("targetClientIds") or []):
                return None
            if ready:
                prepare["readyClientIds"].add(client_id)
                prepare["failedClientIds"].discard(client_id)
            else:
                prepare["failedClientIds"].add(client_id)
                prepare["readyClientIds"].discard(client_id)
            return self._copy_prepare_locked(prepare)

    def finish_prepare(self, prepare_id, status):
        with self._lock:
            prepare = self._pending_prepares.get(prepare_id)
            if prepare is None:
                return None
            prepare["status"] = status
            return self._copy_prepare_locked(prepare)

    def finish_prepare_if_preparing(self, prepare_id, status):
        with self._lock:
            prepare = self._pending_prepares.get(prepare_id)
            if prepare is None or prepare.get("status") != "preparing":
                return None
            prepare["status"] = status
            return self._copy_prepare_locked(prepare)

    def supersede_prepares_for_timeline(self, timeline_id):
        now_ms = _timestamp_ms()
        superseded = []
        with self._lock:
            for prepare in self._pending_prepares.values():
                if (
                    prepare.get("timelineId") == timeline_id
                    and prepare.get("status") == "preparing"
                ):
                    prepare["status"] = "superseded"
                    superseded.append(self._copy_prepare_locked(prepare))
                    handoff_id = (prepare.get("commitPayload") or {}).get("handoffId")
                    handoff = self._handoffs.get(handoff_id)
                    if handoff is not None and handoff.get("status") == "preparing":
                        handoff["status"] = "superseded"
                        handoff["updatedAtMs"] = now_ms
            return superseded

    def get_follow_relationship(self, follower_client_id, active_only=True):
        with self._lock:
            relationship = self._follow_relationships.get(follower_client_id)
            if relationship is None:
                return None
            if active_only and not relationship.get("active"):
                return None
            return dict(relationship)

    def _deactivate_follow_relationships_for_client_locked(self, client_id, now=None):
        now_ms = _timestamp_ms(now)
        for relationship in self._follow_relationships.values():
            if not relationship.get("active"):
                continue
            follower_match = relationship.get("followerClientId") == client_id
            source_match = relationship.get("sourceClientId") == client_id
            if not follower_match and not source_match:
                continue
            if (
                source_match
                and not follower_match
                and relationship.get("sourcePlaybackContextId") is not None
            ):
                continue
            relationship["active"] = False
            relationship["updatedAtMs"] = now_ms


_state = WebSocketState()


def get_state():
    return _state
