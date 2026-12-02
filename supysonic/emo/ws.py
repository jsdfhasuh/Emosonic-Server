import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from flask import (
    current_app,
    g,
    has_app_context,
    has_request_context,
    request,
    session,
)
from flask_socketio import Namespace, SocketIO, disconnect

from ..db import (
    EmoPlaybackControlTransaction,
    User,
    close_connection,
    connection_scope,
    open_connection,
)
from ..logging_utils import format_log_event
from ..managers.user import UserManager
from .browser_auth import BROWSER_OTP_PREFIX, browser_one_time_passwords
from .broadcast_store import (
    BroadcastFeedbackSequenceConflictError,
    BroadcastFeedbackTailDurationRequired,
    BroadcastIntentConflictError,
    BroadcastLimitError,
    BroadcastNotFoundError,
    BroadcastResourceConflictError,
    BroadcastRevisionConflictError,
    abandonBroadcastRecovery,
    buildTerminalBroadcastSnapshot,
    broadcastMutationLock,
    commitBroadcastRevisionInTransaction,
    commitWaitingBroadcastInTransaction,
    compactExpiredBroadcastStates,
    createBroadcastRegistrationReplay,
    createBroadcastState,
    findNonterminalBroadcastForContext,
    getBroadcastFenceForContext,
    getBroadcastFenceForPair,
    getBroadcastIntentOutcome,
    getBroadcastStopOutcome,
    getLastBroadcastProgressAtMsInTransaction,
    getBroadcastState as getPersistentBroadcastState,
    isPermanentDeviceDecommissioned,
    listPermanentDeviceDecommissions,
    listTerminalRecoveries,
    listFullTerminalBroadcastsForSource,
    settleBroadcastFeedback,
    stopNonterminalBroadcastsForRestart,
    suspendBroadcastForAuthorityDisconnect,
    sweepBroadcastAuthorityDisconnectDeadlines,
    sweepBroadcastFeedbackDeadlines,
    terminalBroadcastState,
    terminalBroadcastStateInTransaction,
)
from .protocol_metadata import (
    get_strict_v2_metadata,
    get_strict_v2_registration_metadata,
)
from .follow_store import (
    FollowSafetyLeaseConflictError,
    FollowSafetyLeaseLimitError,
    createFollowSafetyLease,
    getFollowSafetyLeaseForFollower,
    listFollowSafetyLeasesForPhysicalGeneration,
    markFollowConnectionUnavailable,
    followSourceContextCloseLock,
    markFollowSourceContextsClosedInTransaction,
    recoverFollowSafetyLeasesForStartup,
    refreshFollowSourceGeneration,
    resumeFollowSafetyLease,
    stopFollowSafetyLease,
    sweepFollowSafetyLeaseDeadlines,
)
from .strict_v2_acceptance import consume_binding_emit_failure
from .strict_v2_contract import (
    ACTION_SCHEMAS,
    StrictRequestValidationError,
    is_strict_registration_request,
    validate_strict_output,
    validate_strict_request,
)
from .strict_v2_effective_at import (
    EffectiveAtEligibilityError,
    getTrackDurationMs,
    getVerifiedTrackTailDurationMs,
    isClockGateReady,
    projectBroadcastPositionMs,
    requireEffectiveAtPlayer,
    validateBroadcastSourceState,
)
from .strict_v2_readiness import (
    CoreProfileNotReady,
    is_local_test_evidence_allowed,
    negotiate_capabilities,
)
from .strict_v2_runtime import (
    RequestFingerprintConflict,
    StrictRequestCache,
    request_fingerprint,
)
from .strict_v2_safety import resolve_allowed_origins, strict_v2_safety
from .ws_store import (
    PlaybackContextAuthorityAmbiguousError,
    PlaybackContextBroadcastBarrierError,
    PlaybackContextCloseConflictError,
    PlaybackContextClosedError,
    PlaybackContextEnsureConflictError,
    PlaybackContextHandoffBarrierError,
    PlaybackContextIntentConflictError,
    PlaybackContextQueueRequiredError,
    PlaybackContextRestoreInProgressError,
    PlaybackPrepareAlreadyActiveError,
    PlaybackPrepareTransactionConflictError,
    PlaybackHandoffTargetConflictError,
    PlaybackContextStaleVersionError,
    PlaybackControlTransactionConflictError,
    PlaybackPassiveAppliedVersionConflictError,
    PlaybackClientSequenceConflictError,
    PlaybackLocalIntentConflictError,
    closeStrictPlaybackContextState,
    commitStrictPlaybackHandoff,
    completeStrictPlaybackHandoff,
    createPlaybackContextState,
    createStrictPlaybackHandoff,
    ensureStrictPlaybackContextState,
    createPlaybackPrepareTransaction,
    failActivePlaybackHandoffsForRestart,
    getActivePlaybackHandoffs,
    getLocalQueueState,
    getLocalQueueStates,
    getDevicePlaybackStates,
    getDevicePlaybackState,
    getPlaybackContextState,
    getPlaybackContextStateForUser,
    getPlaybackContextWithDeviceStates,
    getPlaybackContextCloseTombstone,
    getPlaybackControlTransaction,
    getPlaybackHandoff,
    getPlaybackHandoffByRequest,
    getPlaybackPrepareTransaction,
    getPlaybackState,
    getPlaybackStates,
    getQueueState,
    listActivePlaybackContextBindings,
    listActivePlaybackHandoffsForPhysicalGeneration,
    listActivePlaybackPrepareTransactions,
    listAllPendingPlaybackControlTransactions,
    listExpiredPlaybackControlTransactions,
    listPendingPlaybackControlTransactions,
    listPendingPlaybackControlTransactionsForAuthorityConnection,
    listPlaybackContexts,
    markStrictPlaybackHandoffCommitEnqueued,
    markPlaybackControlTransactionExecutionEligible,
    mutateStrictPlaybackContextControl,
    requirePlaybackHandoffTargetResourceAvailable,
    mutateStrictPlaybackContextQueue,
    recoverPendingPlaybackControlsForStartup,
    saveDevicePlaybackState,
    saveLocalQueueState,
    savePlaybackContextState,
    savePlaybackHandoff,
    savePlaybackState,
    saveQueueState,
    serializeDevicePlaybackStateV2,
    serializePlaybackContextV2,
    settlePlaybackPrepareTransaction,
    settlePlaybackControlTransaction,
    strictPlaybackContextLockSet,
    applyStrictPlaybackUpdate,
    terminateStrictPlaybackHandoff,
    updatePlaybackContextState,
)
from .ws_state import (
    BroadcastInactiveError,
    BroadcastVersionMismatchError,
    ClientSeqStaleError,
    DEFAULT_CLIENT_STALE_SECONDS,
    DEFAULT_FOLLOW_DELAY_MS,
    PlaybackAuthorityMismatchError,
    PlaybackContextConflictError,
    PlaybackControlVersionMismatchError,
    QueueRevisionMismatchError,
    get_state,
    strictPhysicalGenerationLockSet,
)


logger = logging.getLogger(__name__)
state = get_state()
async_mode = os.environ.get("EMO_SOCKETIO_ASYNC_MODE") or None
socketio_kwargs = {
    "cors_allowed_origins": None,
    "max_http_buffer_size": 256 * 1024,
    "path": "/emo/ws",
    "ping_interval": 25,
    "ping_timeout": 20,
}
if async_mode is not None:
    socketio_kwargs["async_mode"] = async_mode
socketio = SocketIO(**socketio_kwargs)
strict_request_cache = StrictRequestCache()
_control_watchdog_lock = threading.RLock()
_control_watchdog_generation = 0
_control_watchdog_tokens = {}
_CONTROL_WATCHDOG_DB_BACKOFF_SECONDS = (1, 2, 4, 8, 16, 30)
_source_terminal_replay_lock = threading.RLock()
_source_terminal_replays = {}
_ordinary_control_dispatch_barriers_guard = threading.Lock()
_ordinary_control_dispatch_barriers = {}


def _ordinary_control_dispatch_barrier(playback_context_id):
    """Return the process-local live barrier for one ordinary context."""
    with _ordinary_control_dispatch_barriers_guard:
        return _ordinary_control_dispatch_barriers.setdefault(
            playback_context_id,
            threading.RLock(),
        )


@contextmanager
def _ordinary_control_dispatch_barrier_set(playback_context_ids):
    locks = [
        _ordinary_control_dispatch_barrier(playback_context_id)
        for playback_context_id in sorted(set(playback_context_ids))
    ]
    for dispatch_lock in locks:
        dispatch_lock.acquire()
    try:
        yield
    finally:
        for dispatch_lock in reversed(locks):
            dispatch_lock.release()


def _physical_generation_key(user_name, client_id):
    if (
        isinstance(user_name, str)
        and user_name.strip()
        and isinstance(client_id, str)
        and client_id.strip()
    ):
        return user_name, client_id
    return None


def _broadcast_fence_context_for_user(user_name, fence):
    if not isinstance(fence, dict):
        return {}
    playback_context_id = fence.get("playbackContextId")
    if not isinstance(playback_context_id, str) or not playback_context_id:
        return {}
    context = getPlaybackContextStateForUser(playback_context_id, user_name)
    if context is not None and context.get("lifecycle") == "closed":
        tombstone = getPlaybackContextCloseTombstone(
            playback_context_id,
            user_name,
        )
        if tombstone is not None:
            return tombstone
    return context or {}


def _require_broadcast_fence_action_allowed(
    user_name,
    fence,
    *,
    allow_restore_pending_cleanup=False,
):
    if fence is None:
        return
    playback_context = _broadcast_fence_context_for_user(user_name, fence)
    if fence.get("phase") == "restorePending":
        if allow_restore_pending_cleanup:
            return
        raise PlaybackContextRestoreInProgressError(playback_context)
    raise PlaybackContextBroadcastBarrierError(playback_context)


def _require_broadcast_pair_action_allowed(
    user_name,
    client_id,
    device_session_id,
    *,
    allow_restore_pending_cleanup=False,
):
    fence = getBroadcastFenceForPair(
        user_name,
        client_id,
        device_session_id,
    )
    _require_broadcast_fence_action_allowed(
        user_name,
        fence,
        allow_restore_pending_cleanup=allow_restore_pending_cleanup,
    )


@contextmanager
def _strict_broadcast_start_generation_scope(
    user_name,
    playback_context_id,
    requester_client_id,
    candidate_client_ids,
):
    locked_keys = {
        key
        for key in (
            _physical_generation_key(user_name, requester_client_id),
            *(
                _physical_generation_key(user_name, client_id)
                for client_id in candidate_client_ids
            ),
        )
        if key is not None
    }
    while True:
        observed_context = getPlaybackContextStateForUser(
            playback_context_id,
            user_name,
        )
        authority_key = _physical_generation_key(
            user_name,
            None
            if observed_context is None
            else observed_context.get("authorityClientId"),
        )
        candidate_keys = set(locked_keys)
        if authority_key is not None:
            candidate_keys.add(authority_key)
        with strictPhysicalGenerationLockSet(candidate_keys):
            current_context = getPlaybackContextStateForUser(
                playback_context_id,
                user_name,
            )
            current_authority_key = _physical_generation_key(
                user_name,
                None
                if current_context is None
                else current_context.get("authorityClientId"),
            )
            if (
                current_authority_key is not None
                and current_authority_key not in candidate_keys
            ):
                locked_keys.add(current_authority_key)
                continue
            yield current_context
            return


def _control_lifecycle_keys(transaction):
    user_name = transaction.get("userName")
    keys = []
    for client_id in (
        transaction.get("requestingClientId"),
        transaction.get("authorityClientId"),
    ):
        key = _physical_generation_key(user_name, client_id)
        if key is not None:
            keys.append(key)
    return tuple(sorted(set(keys)))


def _handoff_lifecycle_keys(handoff):
    user_name = handoff.get("userName")
    keys = []
    for client_id in (
        handoff.get("sourceClientId"),
        handoff.get("targetClientId"),
    ):
        key = _physical_generation_key(user_name, client_id)
        if key is not None:
            keys.append(key)
    return tuple(sorted(set(keys)))


HANDOFF_NONTERMINAL_STATUSES = frozenset(
    ("preparing", "ready", "committed", "committing")
)


@contextmanager
def _handoff_lifecycle_scope(resolve_handoffs, base_keys=()):
    """Lock every stable client observed in a live Handoff set."""
    locked_keys = {
        key for key in base_keys if key is not None
    }
    while True:
        observed = tuple(resolve_handoffs() or ())
        candidate_keys = set(locked_keys)
        for handoff in observed:
            candidate_keys.update(_handoff_lifecycle_keys(handoff))
        with strictPhysicalGenerationLockSet(candidate_keys):
            current = tuple(resolve_handoffs() or ())
            current_keys = set(locked_keys)
            for handoff in current:
                current_keys.update(_handoff_lifecycle_keys(handoff))
            if not current_keys <= candidate_keys:
                locked_keys.update(current_keys)
                continue
            yield current
            return


@contextmanager
def _locked_handoff_lifecycle(handoff_id):
    def resolve_handoff():
        handoff = getPlaybackHandoff(handoff_id)
        return () if handoff is None else (handoff,)

    with _handoff_lifecycle_scope(resolve_handoff):
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            yield None
            return
        playback_context_id = handoff.get("playbackContextId")
        context_ids = (
            (playback_context_id,)
            if isinstance(playback_context_id, str) and playback_context_id
            else ()
        )
        with _ordinary_control_dispatch_barrier_set(context_ids):
            yield getPlaybackHandoff(handoff_id)


def _current_stable_client_generation(user_name, client_id):
    client = state.get_client(client_id, user_name=user_name)
    if client is None:
        return None
    device_session_id = client.get("deviceSessionId")
    if not isinstance(device_session_id, str) or not device_session_id:
        return None
    return state.get_current_physical_generation(
        user_name,
        client_id,
        device_session_id,
    )


def _require_device_pair_not_decommissioned(
    user_name,
    client_id,
    device_session_id,
):
    if isPermanentDeviceDecommissioned(
        user_name,
        client_id,
        device_session_id,
    ):
        raise PermissionError("Device pair is permanently decommissioned")


def _revoke_decommissioned_pair_locked(
    user_name,
    client_id,
    device_session_id,
):
    generation = state.get_current_physical_generation(
        user_name,
        client_id,
        device_session_id,
    )
    if generation is None:
        return {
            "client": None,
            "handoffTransitions": [],
            "session": None,
            "sid": None,
        }
    sid = generation["sid"]
    session_info = state.get_session(sid)
    client_info = state.get_client_for_sid(sid)
    if session_info is None or client_info is None:
        return {
            "client": None,
            "handoffTransitions": [],
            "session": None,
            "sid": None,
        }

    removed_session, removed_client = state.unregister_session(sid)
    if removed_session is not None:
        connection_nonce = removed_session.get("connectionNonce")
        if connection_nonce:
            strict_request_cache.clear_connection(connection_nonce)
            state.clear_strict_feedback_connection(connection_nonce)
            strict_v2_safety.clear_connection(connection_nonce)
            with _source_terminal_replay_lock:
                _source_terminal_replays.pop(connection_nonce, None)

    handoff_transitions = []
    try:
        _follow, handoff_transitions = _mark_profile_connection_unavailable(
            client_info,
            session_info,
        )
    except Exception:
        logger.exception(
            "Unable to transition decommissioned device profile state"
        )
    try:
        _settle_authority_connection_controls_unknown(
            generation["userName"],
            generation["clientId"],
            generation["deviceSessionId"],
            generation["connectionNonce"],
            lifecycle_locked=True,
        )
    except Exception:
        logger.exception(
            "Unable to settle decommissioned authority controls"
        )
    return {
        "client": removed_client,
        "handoffTransitions": handoff_transitions,
        "session": removed_session,
        "sid": sid,
    }


def _finish_decommissioned_pair_revoke(revocation):
    sid = revocation.get("sid")
    if sid is None:
        return False
    _emit_handoff_terminal_outcomes(
        revocation.get("handoffTransitions") or [],
        "playback.handoff.cancel",
    )
    _disconnect_strict_recipient(sid)
    client_info = revocation.get("client")
    session_info = revocation.get("session")
    user_name = (
        client_info.get("userName")
        if client_info is not None
        else (
            None
            if session_info is None
            else session_info.get("userName")
        )
    )
    if user_name and has_app_context():
        _broadcast_clients(user_name)
    return True


def _revoke_persisted_device_decommission(
    user_name,
    client_id,
    device_session_id,
):
    lifecycle_key = _physical_generation_key(user_name, client_id)

    def resolve_handoffs():
        return _active_handoffs_for_generation(
            state.get_current_physical_generation(
                user_name,
                client_id,
                device_session_id,
            )
        )

    with _handoff_lifecycle_scope(
        resolve_handoffs,
        base_keys=() if lifecycle_key is None else (lifecycle_key,),
    ):
        if not isPermanentDeviceDecommissioned(
            user_name,
            client_id,
            device_session_id,
        ):
            return False
        revocation = _revoke_decommissioned_pair_locked(
            user_name,
            client_id,
            device_session_id,
        )
    return _finish_decommissioned_pair_revoke(revocation)


def abandonBroadcastRecoveryAndDecommission(
    user_name,
    client_id,
    device_session_id,
    broadcast_id,
    request_fingerprint=None,
    abandoned_at_ms=None,
):
    lifecycle_key = _physical_generation_key(user_name, client_id)

    def resolve_handoffs():
        return _active_handoffs_for_generation(
            state.get_current_physical_generation(
                user_name,
                client_id,
                device_session_id,
            )
        )

    with _handoff_lifecycle_scope(
        resolve_handoffs,
        base_keys=() if lifecycle_key is None else (lifecycle_key,),
    ):
        outcome = abandonBroadcastRecovery(
            user_name,
            client_id,
            device_session_id,
            broadcast_id,
            request_fingerprint=request_fingerprint,
            abandoned_at_ms=abandoned_at_ms,
        )
        revocation = _revoke_decommissioned_pair_locked(
            user_name,
            client_id,
            device_session_id,
        )
    result = dict(outcome)
    result["onlineRevoked"] = _finish_decommissioned_pair_revoke(
        revocation
    )
    return result


def _sweep_permanent_device_decommissions():
    revoked = 0
    for tombstone in listPermanentDeviceDecommissions():
        if _revoke_persisted_device_decommission(
            tombstone["userName"],
            tombstone["clientId"],
            tombstone["deviceSessionId"],
        ):
            revoked += 1
    return revoked


def _revoke_decommissioned_sid_if_needed(sid):
    client_info = state.get_client_for_sid(sid)
    if client_info is None:
        return False
    user_name = client_info.get("userName")
    client_id = client_info.get("clientId")
    device_session_id = client_info.get("deviceSessionId")
    if not all(
        isinstance(value, str) and value
        for value in (user_name, client_id, device_session_id)
    ):
        return False
    if not isPermanentDeviceDecommissioned(
        user_name,
        client_id,
        device_session_id,
    ):
        return False
    return _revoke_persisted_device_decommission(
        user_name,
        client_id,
        device_session_id,
    )


def _active_handoffs_for_generation(generation):
    if generation is None:
        return []
    return listActivePlaybackHandoffsForPhysicalGeneration(
        generation["userName"],
        generation["clientId"],
        generation["deviceSessionId"],
        generation["connectionNonce"],
        generation["connectionEpoch"],
    )


def _handoff_generation_role(handoff, generation):
    if generation is None or handoff.get("userName") != generation.get("userName"):
        return None
    for role in ("source", "target"):
        prefix = role[0].lower() + role[1:]
        if (
            handoff.get("%sClientId" % prefix) == generation.get("clientId")
            and handoff.get("%sDeviceSessionId" % prefix)
            == generation.get("deviceSessionId")
            and handoff.get("%sConnectionNonce" % prefix)
            == generation.get("connectionNonce")
            and handoff.get("%sConnectionEpoch" % prefix)
            == generation.get("connectionEpoch")
        ):
            return role
    return None


def _current_handoff_generation(handoff, role, expected_sid=None):
    prefix = role[0].lower() + role[1:]
    try:
        generation = state.get_current_physical_generation(
            handoff["userName"],
            handoff["%sClientId" % prefix],
            handoff["%sDeviceSessionId" % prefix],
            expected_sid=expected_sid,
        )
    except (KeyError, ValueError):
        return None
    if generation is None:
        return None
    if (
        generation["connectionNonce"]
        != handoff.get("%sConnectionNonce" % prefix)
        or generation["connectionEpoch"]
        != handoff.get("%sConnectionEpoch" % prefix)
    ):
        return None
    return generation


def _has_exact_handoff_generations(handoff):
    return all(
        isinstance(handoff.get(field_name), str)
        and bool(handoff[field_name])
        for field_name in (
            "userName",
            "sourceClientId",
            "sourceDeviceSessionId",
            "sourceConnectionNonce",
            "targetClientId",
            "targetDeviceSessionId",
            "targetConnectionNonce",
        )
    ) and all(
        type(handoff.get(field_name)) is int
        and handoff[field_name] == 1
        for field_name in (
            "sourceConnectionEpoch",
            "targetConnectionEpoch",
        )
    )


def _require_current_handoff_generations(
    handoff,
    target_expected_sid=None,
    require_source=True,
):
    source_generation = (
        _current_handoff_generation(handoff, "source")
        if require_source
        else None
    )
    if require_source and source_generation is None:
        raise PlaybackAuthorityOfflineError(
            "Playback handoff source physical generation changed"
        )
    target_generation = _current_handoff_generation(
        handoff,
        "target",
        expected_sid=target_expected_sid,
    )
    if target_generation is None:
        raise PlaybackAuthorityOfflineError(
            "Playback handoff target physical generation changed"
        )
    return source_generation, target_generation


def _settle_handoffs_for_generation(generation):
    handoffs = _active_handoffs_for_generation(generation)
    context_ids = tuple(
        sorted(
            {
                handoff["playbackContextId"]
                for handoff in handoffs
                if isinstance(handoff.get("playbackContextId"), str)
                and handoff["playbackContextId"]
            }
        )
    )
    transitioned_handoffs = []
    with _ordinary_control_dispatch_barrier_set(context_ids):
        for handoff in _active_handoffs_for_generation(generation):
            role = _handoff_generation_role(handoff, generation)
            if role is None:
                continue
            status = "failed" if role == "target" else "cancelled"
            error_code = "%s_disconnected" % role
            terminal_result = terminateStrictPlaybackHandoff(
                handoff["playbackContextId"],
                handoff["handoffId"],
                handoff["userName"],
                status,
                error_code=error_code,
                error_message="Handoff %s disconnected" % role,
                expected_generation_role=role,
                expected_device_session_id=generation["deviceSessionId"],
                expected_connection_nonce=generation["connectionNonce"],
                expected_connection_epoch=generation["connectionEpoch"],
            )
            if terminal_result is None:
                continue
            terminal_handoff, transitioned = terminal_result
            state.update_playback_handoff(
                terminal_handoff["handoffId"],
                status=terminal_handoff["status"],
                error_code=terminal_handoff.get("errorCode"),
                error_message=terminal_handoff.get("errorMessage"),
            )
            prepare_id = terminal_handoff.get("prepareId")
            if prepare_id:
                state.finish_prepare_if_preparing(prepare_id, status)
            if transitioned:
                transitioned_handoffs.append(terminal_handoff)
    return transitioned_handoffs


def _emit_handoff_terminal_outcomes(handoffs, action):
    for handoff in handoffs:
        _run_post_commit_push(
            action,
            None,
            lambda item=handoff: _broadcast_handoff_cancel(
                item,
                item.get("errorCode") or "disconnected",
            ),
        )
        _run_post_commit_push(
            action,
            None,
            lambda item=handoff: _broadcast_handoff_status(item),
        )

ALLOWED_PRE_AUTH = {"auth.login"}
EVENT_CONFIRMED_ACTIONS = {
    "device.volume.update",
    "playback.update",
    "playback.ready",
    "playback.handoff.complete",
}
CONTROL_ACTIONS = {
    "player.play",
    "player.pause",
    "player.next",
    "player.prev",
    "player.seek",
    "player.setVolume",
    "player.requestState",
    "queue.playItem",
}
SESSION_ACTIONS = {"session.subscribe", "session.unsubscribe"}
FOLLOW_ACTIONS = {"follow.start", "follow.stop"}
HANDOFF_ACTIONS = {
    "playback.handoff.start",
    "playback.handoff.cancel",
    "playback.handoff.complete",
}
BROADCAST_ACTIONS = {
    "broadcast.start",
    "broadcast.stop",
    "broadcast.queue.sync",
    "broadcast.playItem",
    "broadcast.play",
    "broadcast.pause",
    "broadcast.seek",
    "broadcast.status",
    "broadcast.feedback",
}
ACTION_EVENT_NAMES = {
    "auth.login": "auth_login",
    "device.register": "device_register",
    "device.setVolume": "device_set_volume",
    "device.volume.update": "device_volume_update",
    "session.subscribe": "session_subscribe",
    "session.unsubscribe": "session_unsubscribe",
    "follow.start": "follow_start",
    "follow.stop": "follow_stop",
    "playback.ready": "playback_ready",
    "playback.context.ensure": "playback_context_ensure",
    "playback.context.prepare": "playback_context_prepare",
    "playback.context.prepared": "playback_context_prepared",
    "playback.context.list": "playback_context_list",
    "playback.context.status": "playback_context_status",
    "playback.context.subscribe": "playback_context_subscribe",
    "playback.context.unsubscribe": "playback_context_unsubscribe",
    "playback.context.close": "playback_context_close",
    "playback.handoff.start": "playback_handoff_start",
    "playback.handoff.cancel": "playback_handoff_cancel",
    "playback.handoff.complete": "playback_handoff_complete",
    "playback.update": "playback_update",
    "queue.context.sync": "queue_context_sync",
    "queue.local.get": "queue_local_get",
    "queue.local.set": "queue_local_set",
    "queue.session.sync": "queue_session_sync",
    "queue.ready.complete": "queue_ready_complete",
    "broadcast.start": "broadcast_start",
    "broadcast.stop": "broadcast_stop",
    "broadcast.queue.sync": "broadcast_queue_sync",
    "broadcast.playItem": "broadcast_play_item",
    "broadcast.play": "broadcast_play",
    "broadcast.pause": "broadcast_pause",
    "broadcast.seek": "broadcast_seek",
    "broadcast.status": "broadcast_status",
    "broadcast.feedback": "broadcast_feedback",
}

CONTROL_POLICIES = {
    "owner_only",
    "controllers_only",
    "participants_can_control",
    "participants_and_controllers_can_control",
}

CAPABILITY_EFFECTIVE_AT = "effectiveAtPlayback"
CAPABILITY_PLAYBACK_PREPARE = "playbackPrepare"
CAPABILITY_PLAYBACK_CONTEXT_V2 = "playbackContextV2"
CAPABILITY_CAN_PLAY = "canPlay"
CAPABILITY_CAN_PAUSE = "canPause"
CAPABILITY_CAN_SEEK = "canSeek"
CAPABILITY_CAN_SET_VOLUME = "canSetVolume"
CAPABILITY_REMOTE_VOLUME_CONTROL = "remoteVolumeControl"
CAPABILITY_SUPPORTS_FOLLOW = "supportsFollow"
CAPABILITY_SUPPORTS_BROADCAST = "supportsBroadcast"
STRICT_BROADCAST_PARTICIPANT_CAPABILITIES = (
    CAPABILITY_SUPPORTS_BROADCAST,
    CAPABILITY_CAN_PLAY,
    CAPABILITY_CAN_PAUSE,
    CAPABILITY_CAN_SEEK,
)
STRICT_V2_REQUIRED_CAPABILITIES = (
    CAPABILITY_PLAYBACK_CONTEXT_V2,
    CAPABILITY_PLAYBACK_PREPARE,
    CAPABILITY_EFFECTIVE_AT,
    CAPABILITY_CAN_PLAY,
    CAPABILITY_CAN_PAUSE,
    CAPABILITY_CAN_SEEK,
    CAPABILITY_CAN_SET_VOLUME,
    CAPABILITY_SUPPORTS_FOLLOW,
    CAPABILITY_SUPPORTS_BROADCAST,
)
STRICT_V2_OPTIONAL_CAPABILITIES = (CAPABILITY_REMOTE_VOLUME_CONTROL,)
PROTOCOL_LEGACY = "legacy"
PROTOCOL_SINGLE_FUTURE = "single_future"
PROTOCOL_TWO_PHASE = "two_phase"
TWO_PHASE_COMMIT_LEAD_MS = 350
SINGLE_PHASE_COMMIT_LEAD_MS = 700
PREPARE_TIMEOUT_MS = 1200
CONTEXT_PREPARE_TIMEOUT_MS = 10000
DEFAULT_CONTROL_EXECUTION_TIMEOUT_MS = 15000
HANDOFF_PREPARE_TIMEOUT_MS = 8000
HANDOFF_COMPLETE_TIMEOUT_MS = 5000
BROADCAST_AUTHORITY_DISCONNECT_TIMEOUT_MS = 30000


class BroadcastConflictError(Exception):
    def __init__(
        self,
        message: str,
        current_version: Optional[int] = None,
        current_control_version: Optional[int] = None,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.current_version = current_version
        self.current_control_version = current_control_version
        self.retryable = retryable


class BroadcastRateLimitedError(Exception):
    def __init__(self, message, retry_after_ms=1000):
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


class QueueConflictError(Exception):
    def __init__(self, message, current_queue_revision=None):
        super().__init__(message)
        self.current_queue_revision = current_queue_revision


class ControlConflictError(Exception):
    def __init__(
        self,
        message,
        current_control_version=None,
        playback_context_id=None,
        current_epoch=None,
        current_version=None,
        current_queue_revision=None,
    ):
        super().__init__(message)
        self.current_control_version = current_control_version
        self.playback_context_id = playback_context_id
        self.current_epoch = current_epoch
        self.current_version = current_version
        self.current_queue_revision = current_queue_revision


class PlaybackAuthorityOfflineError(Exception):
    pass


class CapabilityRequiredError(PermissionError):
    pass


class FollowConflictError(Exception):
    def __init__(self, message, playback_context_id=None):
        super().__init__(message)
        self.playback_context_id = playback_context_id


class FollowControlForbiddenError(PermissionError):
    pass


def _log_emo_event(level, event, **fields):
    if has_request_context() and getattr(g, "emo_strict_request", False):
        allowed_fields = {
            "action",
            "authority_client_id",
            "authority_device_session_id",
            "client_request_id",
            "context_count",
            "exception_type",
            "failed_sid_count",
            "recipient_count",
            "reason",
            "result",
            "source_client_id",
            "user",
        }
        fields = {
            key: value
            for key, value in fields.items()
            if key in allowed_fields
        }
        started_at = getattr(g, "emo_request_started_at", None)
        if started_at is not None:
            fields["latency_ms"] = max(
                0,
                int((time.monotonic() - started_at) * 1000),
            )
    logger.log(level, format_log_event("emo", event, **fields))


def _build_queue_summary(session_id, source_client_id, queue_song_ids, current_index, position_ms, **extra):
    fields = {
        "session_id": session_id,
        "source_client_id": source_client_id,
        "queue_size": len(queue_song_ids),
        "current_index": current_index,
        "position_ms": position_ms,
    }
    fields.update(extra)
    return fields


def _build_playback_summary(session_id, source_client_id, payload, **extra):
    fields = {
        "session_id": session_id,
        "source_client_id": source_client_id,
        "playback_state": payload.get("state") or "-",
        "track_id": payload.get("trackId") or "-",
        "position_ms": payload.get("positionMs", 0),
    }
    fields.update(extra)
    return fields


def _get_action_event_name(action):
    if action in CONTROL_ACTIONS:
        return "control_forward"
    return ACTION_EVENT_NAMES.get(action)


def _get_client_stale_seconds():
    value = current_app.config["WEBAPP"].get(
        "emo_client_timeout", DEFAULT_CLIENT_STALE_SECONDS
    )
    try:
        value = float(value)
    except (TypeError, ValueError):
        return DEFAULT_CLIENT_STALE_SECONDS
    return value if value > 0 else None


def _get_control_execution_timeout_ms():
    value = current_app.config["WEBAPP"].get(
        "emo_strict_execution_timeout_ms",
        DEFAULT_CONTROL_EXECUTION_TIMEOUT_MS,
    )
    if isinstance(value, bool):
        return DEFAULT_CONTROL_EXECUTION_TIMEOUT_MS
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_CONTROL_EXECUTION_TIMEOUT_MS
    return value if value > 0 else DEFAULT_CONTROL_EXECUTION_TIMEOUT_MS


def _list_clients(user_name=None, session_id=None):
    _prune_stale_profile_clients(_get_client_stale_seconds())
    return state.list_clients(
        user_name=user_name,
        session_id=session_id,
    )


def _serialize_client_info_v2(client, target_client=None):
    client_capabilities = client.get("capabilities")
    if not isinstance(client_capabilities, dict):
        client_capabilities = {}
    target_capabilities = _client_capabilities(target_client)
    capability_names = (
        STRICT_V2_REQUIRED_CAPABILITIES + STRICT_V2_OPTIONAL_CAPABILITIES
    )
    capabilities = {
        capability: (
            client_capabilities[capability]
            if type(client_capabilities.get(capability)) is bool
            else False
        )
        for capability in capability_names
    }
    payload = {
        "clientId": client.get("clientId"),
        "deviceSessionId": client.get("deviceSessionId"),
        "deviceName": client.get("deviceName"),
        "roles": list(client.get("roles") or []),
        "capabilities": capabilities,
    }
    if isinstance(client.get("alias"), str) and client.get("alias"):
        payload["alias"] = client["alias"]
    if target_capabilities.get(CAPABILITY_REMOTE_VOLUME_CONTROL) is True:
        volume_state = state.get_device_volume_state(
            client.get("userName"),
            client.get("clientId"),
            client.get("deviceSessionId"),
        )
        if volume_state is not None:
            payload["volumeState"] = {
                "volume": volume_state["volume"],
                "clientSeq": volume_state["clientSeq"],
                "serverUpdatedAtMs": volume_state["serverUpdatedAtMs"],
            }
    return payload


def _serialize_clients_for_target(clients, target_client):
    if _is_strict_playback_context_v2(target_client):
        return [
            _serialize_client_info_v2(client, target_client)
            for client in sorted(clients, key=lambda item: item.get("clientId") or "")
        ]
    return clients


def _build_action_log_context(action, request_id, current_user_name, current_client, payload, message):
    context = {
        "action": action,
        "client_request_id": request_id,
    }
    if current_user_name:
        context["user"] = current_user_name
    if current_client is not None:
        context["source_client_id"] = current_client.get("clientId")
        context["session_id"] = payload.get("sessionId") or current_client.get("sessionId")
    elif payload.get("sessionId"):
        context["session_id"] = payload.get("sessionId")

    target_client_id = message.get("targetClientId")
    if target_client_id:
        context["target_client_id"] = target_client_id
    return context


def init_socketio(app):
    webapp_config = app.config["WEBAPP"]
    development = bool(webapp_config.get("emo_development_mode", False))
    allowed_origins = resolve_allowed_origins(
        webapp_config,
        development=development,
    )
    strict_v2_safety.configure(webapp_config)
    strict_v2_safety.begin_startup_recovery()
    try:
        socketio.init_app(
            app,
            path="/emo/ws",
            cors_allowed_origins=allowed_origins,
            max_http_buffer_size=256 * 1024,
            ping_interval=webapp_config.get("emo_socketio_ping_interval", 25),
            ping_timeout=webapp_config.get("emo_socketio_ping_timeout", 20),
        )
        strict_request_cache.clear_all()
        watchdog_generation = _reset_control_watchdog_runtime()
        recovery_result = recoverPendingPlaybackControlsForStartup(
            _server_time_ms()
        )
        recovered_controls = recovery_result["recoveredTransactions"]
        if recovered_controls:
            logger.warning(
                "Recovered %d pending strict playback controls after restart",
                len(recovered_controls),
            )
        state.restore_strict_playback_contexts(listPlaybackContexts())
        recovered_follow_leases = recoverFollowSafetyLeasesForStartup(
            _server_time_ms()
        )
        if recovered_follow_leases:
            logger.warning(
                "Recovered %d Follow safety fences after restart",
                len(recovered_follow_leases),
            )
        failed_handoffs = failActivePlaybackHandoffsForRestart()
        if failed_handoffs:
            logger.warning(
                "Marked %d active Emo handoffs failed after restart",
                len(failed_handoffs),
            )
        stopped_broadcasts = state.stop_active_broadcasts_for_restart()
        if stopped_broadcasts:
            logger.warning(
                "Marked %d active strict Emo broadcasts stopped after restart",
                len(stopped_broadcasts),
            )
        stopped_persistent_broadcasts = stopNonterminalBroadcastsForRestart()
        if stopped_persistent_broadcasts:
            logger.warning(
                "Marked %d persistent strict Emo broadcasts stopped after restart",
                len(stopped_persistent_broadcasts),
            )
        revoked_decommissioned_pairs = _sweep_permanent_device_decommissions()
        if revoked_decommissioned_pairs:
            logger.warning(
                "Revoked %d permanently decommissioned device pairs after restart",
                revoked_decommissioned_pairs,
            )
        metadata = get_strict_v2_metadata()
        logger.warning(
            format_log_event(
                "emo",
                "strict_v2_registration_metadata",
                protocol_version=metadata["protocolVersion"],
                schema_hash=metadata["schemaHash"],
                server_build_commit=metadata["serverBuildCommit"],
            )
        )
        if not app.testing or webapp_config.get(
            "emo_strict_watchdog_sweep_in_tests",
            False,
        ):
            socketio.start_background_task(
                _control_watchdog_sweep_later,
                watchdog_generation,
            )
        strict_v2_safety.complete_startup_recovery()
    except Exception:
        strict_v2_safety.fail_startup_recovery()
        raise
    return socketio


def begin_strict_v2_shutdown(timeout_seconds=None):
    if timeout_seconds is None:
        timeout_seconds = current_app.config["WEBAPP"].get(
            "emo_strict_shutdown_grace_seconds",
            5,
        )
    drained = strict_v2_safety.begin_shutdown(float(timeout_seconds))
    _settle_control_transactions_unknown(
        listAllPendingPlaybackControlTransactions(),
        emit=True,
    )
    _reset_control_watchdog_runtime()
    for sid in state.list_session_sids():
        socketio.server.disconnect(sid, namespace="/emo")
    return drained


def _get_access_logger():
    logger_name = current_app.extensions.get("supysonic_access_logger_name", "supysonic")
    return logging.getLogger(f"{logger_name}.access")


def _log_socket_access(event):
    _get_access_logger().info(
        format_log_event(
            "access",
            "socket",
            type="SOCKET",
            remote=request.remote_addr or "-",
            path=request.path or "/emo/ws",
            socket_event=event,
            sid=request.sid,
        )
    )


def _build_message(msg_type, action, payload=None, **extra):
    timestamp = time.time()
    message_payload = payload or {}
    if isinstance(message_payload, dict):
        message_payload = dict(message_payload)
        if action in {"system.ack", "system.error"}:
            request_action = (
                getattr(g, "emo_request_action", None)
                if has_request_context()
                else None
            )
            if request_action:
                message_payload["action"] = request_action
        if action == "system.error":
            retryable_codes = {
                "authority_offline",
                "restore_in_progress",
                "rate_limited",
                "internal_error",
            }
            message_payload.setdefault(
                "retryable",
                message_payload.get("code") in retryable_codes,
            )
        if (
            "serverUpdatedAtMs" in message_payload
            and not action.startswith("broadcast.")
        ):
            message_payload.setdefault("serverTimeMs", int(timestamp * 1000))
    message = {
        "type": msg_type,
        "action": action,
        "payload": message_payload,
        "timestamp": timestamp,
    }
    message.update(extra)
    return message


def _message_for_recipient(message, target_sid, recipient_client=None):
    """Add strict-v2 connection provenance for one Socket.IO recipient."""
    target_client = recipient_client
    if target_client is None:
        target_client = state.get_client_for_sid(target_sid)
    strict_target = _is_strict_playback_context_v2(target_client)
    strict_request_reply = (
        has_request_context()
        and target_sid == request.sid
        and getattr(g, "emo_strict_request", False)
    )
    if not strict_target and not strict_request_reply:
        return message

    outgoing = dict(message)
    if outgoing.get("action") not in {"system.ack", "system.error", "system.pong", "device.list"}:
        outgoing.pop("targetClientId", None)
    outgoing_payload = _strip_strict_transport_fields(outgoing.get("payload"))
    if (
        isinstance(outgoing_payload, dict)
        and not (
            outgoing.get("action") == "system.ack"
            and outgoing_payload.get("action") == "broadcast.status"
        )
        and outgoing.get("action")
        not in {
            "system.pong",
            "broadcast.start",
            "broadcast.play",
            "broadcast.pause",
            "broadcast.seek",
            "broadcast.playItem",
            "broadcast.queue.sync",
            "broadcast.progress",
            "broadcast.state.sync",
            "broadcast.resume",
            "broadcast.resync",
            "player.play",
            "player.pause",
            "player.seek",
            "queue.playItem",
        }
    ):
        outgoing_payload.pop("serverTimeMs", None)
    outgoing["payload"] = outgoing_payload
    if strict_target:
        session_info = state.get_session(target_sid)
        if session_info is not None:
            connection_nonce = session_info.get("connectionNonce")
            if isinstance(connection_nonce, str) and connection_nonce:
                outgoing["connectionNonce"] = connection_nonce
                outgoing["connectionEpoch"] = 1
    validate_strict_output(outgoing, registered=strict_target)
    return outgoing


def _strip_strict_transport_fields(value):
    if isinstance(value, dict):
        return {
            key: _strip_strict_transport_fields(item)
            for key, item in value.items()
            if key not in {"sessionId", "targetClientId"}
        }
    if isinstance(value, list):
        return [_strip_strict_transport_fields(item) for item in value]
    return value


def _emit_message(
    message,
    target_sid=None,
    record_settlement=True,
    emit_reserved=False,
    recipient_client=None,
):
    """Emit a message to one recipient with its strict-v2 provenance."""
    if target_sid is None:
        if not has_request_context():
            raise RuntimeError("A target Socket.IO sid is required outside a request")
        target_sid = request.sid
    outgoing = _message_for_recipient(
        message,
        target_sid,
        recipient_client=recipient_client,
    )
    settled_request_id = (
        getattr(g, "emo_settled_request_id", None)
        if record_settlement and has_request_context()
        else None
    )
    if (
        settled_request_id is not None
        and target_sid == request.sid
        and outgoing.get("requestId") == settled_request_id
    ):
        _log_emo_event(
            logging.ERROR,
            "duplicate_settlement",
            result="suppressed",
            action=outgoing.get("action"),
            client_request_id=settled_request_id,
        )
        return
    cache_context = (
        getattr(g, "emo_request_cache_context", None)
        if record_settlement and has_request_context()
        else None
    )
    settlement_stored = (
        cache_context is not None
        and target_sid == request.sid
        and outgoing.get("requestId") == cache_context["requestId"]
    )
    if settlement_stored:
        strict_request_cache.store_result(
            cache_context["connectionNonce"],
            cache_context["requestId"],
            cache_context["fingerprint"],
            {"messages": [outgoing]},
        )
        g.emo_settled_request_id = cache_context["requestId"]
        g.emo_request_cache_context = None

    reserved = emit_reserved or strict_v2_safety.reserve_emit(target_sid)
    if not reserved:
        if settlement_stored:
            _log_emo_event(
                logging.ERROR,
                "settlement_emit",
                result="send_buffer_full",
                action=outgoing.get("action"),
                client_request_id=outgoing.get("requestId"),
            )
            return
        raise RuntimeError("Socket.IO send buffer is full")
    try:
        try:
            socketio.emit(
                "message",
                outgoing,
                to=target_sid,
                namespace="/emo",
            )
        except Exception as exc:
            if not settlement_stored:
                raise
            _log_emo_event(
                logging.ERROR,
                "settlement_emit",
                result="emit_failed",
                action=outgoing.get("action"),
                client_request_id=outgoing.get("requestId"),
                exception_type=type(exc).__name__,
            )
    finally:
        if not emit_reserved:
            strict_v2_safety.release_emit(target_sid)


def _store_event_confirmations(messages):
    if not has_request_context():
        raise RuntimeError("Event confirmations require a request context")
    cache_context = getattr(g, "emo_request_cache_context", None)
    if cache_context is None:
        return
    outgoing = [
        _message_for_recipient(message, request.sid)
        for message in messages
        if message is not None
    ]
    if not outgoing:
        raise RuntimeError("Event-confirmed request produced no canonical confirmation")
    strict_request_cache.store_result(
        cache_context["connectionNonce"],
        cache_context["requestId"],
        cache_context["fingerprint"],
        {"messages": outgoing},
    )
    g.emo_settled_request_id = cache_context["requestId"]
    g.emo_request_cache_context = None


def _server_time_ms():
    return int(time.time() * 1000)


def _new_prepare_id():
    return f"prep-{uuid.uuid4().hex[:12]}"


def _new_handoff_id():
    return f"handoff-{uuid.uuid4().hex[:12]}"


def _device_session_id(client):
    if not isinstance(client, dict):
        return None
    return client.get("deviceSessionId") or client.get("sessionId")


def _resolve_device_session_id(payload, current_client):
    return (
        payload.get("deviceSessionId")
        or payload.get("sessionId")
        or _device_session_id(current_client)
    )


def _resolve_playback_context_id(payload, current_client):
    return (
        payload.get("playbackContextId")
        or payload.get("sessionId")
        or _device_session_id(current_client)
    )


def _is_context_payload(payload):
    return "playbackContextId" in payload or "deviceSessionId" in payload


def _is_follow_context_payload(payload):
    return "sourcePlaybackContextId" in payload or "playbackContextId" in payload


def _is_strict_playback_context_v2(client):
    return _client_supports(client, CAPABILITY_PLAYBACK_CONTEXT_V2)


def _reject_session_id_for_strict_v2(payload, strict_v2):
    if strict_v2 and "sessionId" in payload:
        raise ValueError("sessionId is not allowed in PlaybackContext v2 payload")


def _resolve_v2_device_session_id(payload, current_client, strict_v2=False):
    _reject_session_id_for_strict_v2(payload, strict_v2)
    current_device_session_id = None
    if isinstance(current_client, dict):
        current_device_session_id = current_client.get("deviceSessionId")
    return payload.get("deviceSessionId") or current_device_session_id


def _resolve_v2_playback_context_id(payload, strict_v2=False):
    _reject_session_id_for_strict_v2(payload, strict_v2)
    return payload.get("playbackContextId")


def _client_capabilities(client):
    capabilities = client.get("capabilities") if isinstance(client, dict) else None
    return capabilities if isinstance(capabilities, dict) else {}


def _client_supports(client, capability):
    return _client_capabilities(client).get(capability) is True


def _select_playback_protocol(client_ids, user_name=None):
    if not client_ids:
        return PROTOCOL_LEGACY

    clients = []
    for client_id in client_ids:
        client = state.get_client(client_id, user_name=user_name)
        if client is None or not _has_role(client, "player"):
            return PROTOCOL_LEGACY
        clients.append(client)

    if all(
        _client_supports(client, CAPABILITY_EFFECTIVE_AT)
        and _client_supports(client, CAPABILITY_PLAYBACK_PREPARE)
        for client in clients
    ):
        return PROTOCOL_TWO_PHASE
    if all(_client_supports(client, CAPABILITY_EFFECTIVE_AT) for client in clients):
        return PROTOCOL_SINGLE_FUTURE
    return PROTOCOL_LEGACY


def _commit_lead_ms(protocol):
    if protocol == PROTOCOL_SINGLE_FUTURE:
        return SINGLE_PHASE_COMMIT_LEAD_MS
    return TWO_PHASE_COMMIT_LEAD_MS


def _effective_at_server_ms(protocol):
    return _server_time_ms() + _commit_lead_ms(protocol)


def _send_ack(request_id=None, payload=None, recipient_client=None):
    if has_request_context() and getattr(g, "emo_suppress_success_ack", False):
        return
    _emit_message(
        _build_message("system", "system.ack", payload, requestId=request_id),
        recipient_client=recipient_client,
    )


def _live_context_cursor_fields(playback_context, user_name):
    if not isinstance(playback_context, dict):
        return {}
    if playback_context.get("userName") != user_name:
        return {}
    if playback_context.get("lifecycle") != "active":
        return {}
    return {
        "playbackContextId": playback_context.get("playbackContextId"),
        "currentEpoch": playback_context.get("epoch"),
        "currentControlVersion": playback_context.get("controlVersion"),
        "currentQueueRevision": playback_context.get("queueRevision"),
        "currentVersion": playback_context.get("version"),
    }


def _closed_context_cursor_fields(playback_context, user_name):
    if not isinstance(playback_context, dict):
        return {}
    if playback_context.get("userName") != user_name:
        return {}
    fields = {
        "playbackContextId": playback_context.get("playbackContextId"),
        "currentEpoch": playback_context.get("finalEpoch", playback_context.get("epoch")),
        "currentControlVersion": playback_context.get(
            "finalControlVersion",
            playback_context.get("controlVersion"),
        ),
        "currentQueueRevision": playback_context.get(
            "finalQueueRevision",
            playback_context.get("queueRevision"),
        ),
        "currentVersion": playback_context.get(
            "finalVersion",
            playback_context.get("version"),
        ),
    }
    if any(value is None for value in fields.values()):
        return {}
    return fields


def _send_error(code, message, request_id=None, **fields):
    current_client = (
        state.get_client_for_sid(request.sid) if has_request_context() else None
    )
    if _is_strict_playback_context_v2(current_client):
        if code == "stale_client_seq":
            code = "client_sequence_conflict"
        elif code == "follow_control_forbidden":
            code = "forbidden"
    payload = {"code": code, "message": message}
    payload.update({key: value for key, value in fields.items() if value is not None})
    _emit_message(_build_message("system", "system.error", payload, requestId=request_id))


def _send_direct_response(msg_type, action, request_id, payload):
    _emit_message(
        _build_message(
            msg_type,
            action,
            payload,
            requestId=request_id,
        )
    )


def _prepare_strict_request_cache(
    message,
    session_info,
    action,
    request_id,
):
    connection_nonce = (
        None if session_info is None else session_info.get("connectionNonce")
    )
    fingerprint = request_fingerprint(
        message.get("type"),
        action,
        message.get("payload"),
    )
    try:
        lookup = strict_request_cache.lookup_or_reserve(
            connection_nonce,
            request_id,
            fingerprint,
        )
    except RequestFingerprintConflict as exc:
        _send_error("conflict", str(exc), request_id)
        return False
    if lookup.status == "cached":
        for cached_message in lookup.result["messages"]:
            _emit_message(
                cached_message,
                request.sid,
                record_settlement=False,
            )
        return False
    if lookup.status == "in_flight":
        _log_emo_event(
            logging.INFO,
            "strict_v2_duplicate_in_flight",
            action=action,
            client_request_id=request_id,
            sid=request.sid,
        )
        return False
    g.emo_request_cache_context = {
        "connectionNonce": connection_nonce,
        "requestId": request_id,
        "fingerprint": fingerprint,
    }
    g.emo_suppress_success_ack = action in EVENT_CONFIRMED_ACTIONS

    retry_after_ms = strict_v2_safety.check_rate_limit(
        connection_nonce,
        action,
        message.get("payload"),
    )
    if retry_after_ms is None:
        return True
    _log_emo_event(
        logging.WARNING,
        "strict_v2_rate_limit",
        result="rate_limited",
        action=action,
        client_request_id=request_id,
        user=None if session_info is None else session_info.get("userName"),
        source_client_id=None,
    )
    _send_error(
        "rate_limited",
        "Strict-v2 request rate limit exceeded",
        request_id,
        retryAfterMs=retry_after_ms,
    )
    return False


def _run_post_commit_push(action, request_id, push):
    try:
        return push()
    except Exception:
        _log_emo_event(
            logging.ERROR,
            "post_commit_push",
            result="emit_failed",
            action=action,
            client_request_id=request_id,
        )
        return None


def _get_session_user():
    user_id = session.get("userid")
    if not user_id:
        return None
    open_connection(reuse=True)
    try:
        return UserManager.get(user_id)
    except Exception:  # pragma: nocover
        return None
    finally:
        close_connection()


def _authenticate(payload: Dict[str, object]) -> Optional[User]:
    user_name = payload.get("u")
    password = payload.get("p")
    if not user_name or not password:
        return None

    if isinstance(password, str) and password.startswith(BROWSER_OTP_PREFIX):
        session_user = _get_session_user()
        browser_session_id = session.get("emo_browser_session_id")
        if (
            session_user is not None
            and session_user.name == user_name
            and isinstance(browser_session_id, str)
            and browser_session_id
            and browser_one_time_passwords.consume(
                user_name,
                browser_session_id,
                password,
            )
        ):
            return session_user

    open_connection(reuse=True)
    try:
        return UserManager.try_auth(user_name, password)
    finally:
        close_connection()


def _broadcast_clients(user_name: str) -> None:
    """Broadcast topology snapshots only to legacy clients."""
    clients = _list_clients(user_name=user_name)
    for target_sid, target_client in state.list_sids(user_name=user_name):
        if target_client is None or _is_strict_playback_context_v2(target_client):
            continue
        message = _build_message(
            "state",
            "device.list",
            {"devices": _serialize_clients_for_target(clients, target_client)},
        )
        _emit_message(message, target_sid)


def _disconnect_strict_recipient(target_sid):
    try:
        socketio.server.disconnect(target_sid, namespace="/emo")
    except Exception:
        logger.exception(
            "Unable to disconnect a stale strict-v2 recipient"
        )


def _consume_acceptance_binding_emit_failure(user_name, target_sid):
    if not has_app_context() or not is_local_test_evidence_allowed(
        current_app.config["WEBAPP"],
        current_app.testing,
    ):
        return False
    target_client = state.get_client_for_sid(target_sid)
    if not isinstance(target_client, dict):
        return False
    client_id = target_client.get("clientId")
    device_session_id = target_client.get("deviceSessionId")
    if not isinstance(client_id, str) or not isinstance(device_session_id, str):
        return False
    if not consume_binding_emit_failure(
        user_name,
        client_id,
        device_session_id,
    ):
        return False
    _log_emo_event(
        logging.WARNING,
        "strict_v2_acceptance_fault",
        result="injected",
        fault="binding_emit_failure",
        user=user_name,
        client_id=client_id,
        device_session_id=device_session_id,
        sid=target_sid,
    )
    return True


def _broadcast_playback_context_bindings_changed(
    user_name,
    affected_authority_pairs,
):
    authority_pairs = sorted(
        {
            tuple(authority_pair)
            for authority_pair in affected_authority_pairs
            if (
                isinstance(authority_pair, (list, tuple))
                and len(authority_pair) == 3
                and authority_pair[0] == user_name
            )
        }
    )
    for _, authority_client_id, authority_device_session_id in authority_pairs:
        recipient_sids = state.list_strict_controller_sids(user_name)
        failed_sids = []
        for target_sid in recipient_sids:
            if not strict_v2_safety.reserve_emit(target_sid):
                failed_sids.append(target_sid)
                _disconnect_strict_recipient(target_sid)
                continue
            try:
                if _consume_acceptance_binding_emit_failure(
                    user_name,
                    target_sid,
                ):
                    raise RuntimeError(
                        "injected strict-v2 acceptance binding emit failure"
                    )
                _emit_message(
                    _build_message(
                        "event",
                        "playback.context.bindings.changed",
                        {
                            "authorityClientId": authority_client_id,
                            "authorityDeviceSessionId": (
                                authority_device_session_id
                            ),
                        },
                    ),
                    target_sid,
                    record_settlement=False,
                    emit_reserved=True,
                )
            except Exception:
                failed_sids.append(target_sid)
                _disconnect_strict_recipient(target_sid)
            finally:
                strict_v2_safety.release_emit(target_sid)
        _log_emo_event(
            logging.INFO if not failed_sids else logging.ERROR,
            "playback_context_bindings_changed",
            result="success" if not failed_sids else "recipient_failed",
            user=user_name,
            authority_client_id=authority_client_id,
            authority_device_session_id=authority_device_session_id,
            recipient_count=len(recipient_sids),
            failed_sid_count=len(failed_sids),
        )


def _broadcast_queue(user_name, session_id):
    queue_state = state.get_queue(session_id)
    if queue_state is None:
        return
    message = _build_message("state", "queue.session.sync", queue_state)
    target_sids = {
        sid for sid, _ in state.list_sids(user_name=user_name, session_id=session_id)
    }
    target_sids.update(state.list_subscribers(session_id, user_name=user_name))
    for target_sid in target_sids:
        _emit_message(message, target_sid)


def _broadcast_playback_state(user_name, session_id):
    playback_states = state.list_playback_states(session_id)
    if not playback_states:
        return
    target_sids = {
        sid for sid, _ in state.list_sids(user_name=user_name, session_id=session_id)
    }
    target_sids.update(state.list_subscribers(session_id, user_name=user_name))
    for playback_state in playback_states:
        message = _build_message("state", "playback.update", playback_state)
        for target_sid in target_sids:
            _emit_message(message, target_sid)


def _broadcast_playback_context_queue(user_name, playback_context_id):
    context = state.get_playback_context(playback_context_id)
    if context is None:
        return
    message = _build_message("state", "queue.session.sync", context)
    for target_sid, target_client in state.list_sids(user_name=user_name):
        if (
            target_client is not None
            and _is_strict_playback_context_v2(target_client)
        ):
            continue
        _emit_message(message, target_sid)


def _broadcast_context_queue_v2(user_name, playback_context_id):
    context = state.get_playback_context(playback_context_id)
    if context is None:
        return
    message = _build_message(
        "state",
        "queue.context.sync",
        _build_context_queue_payload_v2(context),
    )
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    target_sids.update(
        state.list_context_participant_sids(
            playback_context_id,
            user_name=user_name,
        )
    )
    for target_sid in target_sids:
        target_client = state.get_client_for_sid(target_sid)
        if (
            target_client is None
            or not _is_strict_playback_context_v2(target_client)
        ):
            continue
        _emit_message(message, target_sid)


def _build_context_queue_payload_v2(context):
    payload = {
        "playbackContextId": context.get("playbackContextId"),
        "authorityClientId": context.get("authorityClientId"),
        "authorityDeviceSessionId": context.get("authorityDeviceSessionId"),
        "queueSongIds": list(context.get("queueSongIds") or []),
        "state": context.get("state") or "idle",
        "positionMs": context.get("positionMs", 0),
        "positionSampledAtServerMs": context.get(
            "positionSampledAtServerMs",
            context.get("serverUpdatedAtMs"),
        ),
        "queueRevision": context.get("queueRevision", 1),
        "controlVersion": context.get("controlVersion", 1),
        "version": context.get("version", 1),
        "epoch": context.get("epoch", 1),
        "serverUpdatedAtMs": context.get("serverUpdatedAtMs"),
    }
    queue_song_ids = payload["queueSongIds"]
    if queue_song_ids:
        payload["currentIndex"] = context.get("currentIndex", 0)
        payload["trackId"] = context.get("trackId") or queue_song_ids[
            payload["currentIndex"]
        ]
    timeline_id = context.get("timelineId")
    if timeline_id is not None:
        payload["timelineId"] = timeline_id
    return payload


def _broadcast_playback_context_state(user_name, playback_context_id):
    context = state.get_playback_context(playback_context_id)
    if context is None:
        return
    message = _build_message("state", "playback.update", context)
    target_sids = {
        sid for sid, _ in state.list_sids(user_name=user_name)
    }
    for target_sid in target_sids:
        _emit_message(message, target_sid)


def _broadcast_playback_context_state_v2(user_name, playback_context_id):
    context = state.get_playback_context(playback_context_id)
    if context is None:
        return
    message = _build_playback_context_status_message(context)
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    target_sids.update(
        state.list_context_participant_sids(
            playback_context_id,
            user_name=user_name,
        )
    )
    for target_sid in target_sids:
        _emit_message(message, target_sid)
    return message


def _build_playback_context_status_message(context):
    return _build_message(
        "state",
        "playback.context.status",
        _build_playback_context_status_payload(context),
    )


def _build_v2_playback_update_payload(device_state):
    if not isinstance(device_state, dict):
        return None
    required_fields = (
        "playbackContextId",
        "sourceClientId",
        "deviceSessionId",
        "origin",
        "controlVersion",
        "appliedControlVersion",
        "state",
        "positionMs",
        "positionSampledAtServerMs",
        "playbackRate",
        "clientSeq",
        "serverUpdatedAtMs",
    )
    payload = {
        field_name: device_state.get(field_name)
        for field_name in required_fields
    }
    if not all(
        payload.get(field_name) is not None
        for field_name in required_fields
    ):
        return None
    for field_name in (
        "trackId",
        "volume",
        "muted",
        "executionStatus",
        "commandControlVersion",
        "intentId",
        "supersededThroughControlVersion",
        "queueIndex",
        "errorCode",
        "errorMessage",
    ):
        if field_name in device_state and device_state[field_name] is not None:
            payload[field_name] = device_state[field_name]
    return payload


def _broadcast_v2_playback_update(user_name, playback_context_id, device_state):
    message = _build_v2_playback_update_message(device_state)
    if message is None:
        return
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    target_sids.update(
        state.list_context_participant_sids(
            playback_context_id,
            user_name=user_name,
        )
    )
    for target_sid in target_sids:
        _emit_message(message, target_sid)
    return message


def _build_v2_playback_update_message(device_state):
    payload = _build_v2_playback_update_payload(device_state)
    if payload is None:
        return None
    return _build_message("event", "playback.update", payload)


def _broadcast_playback_context_closed_v2(user_name, playback_context_id):
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    target_sids.update(
        state.list_context_participant_sids(
            playback_context_id,
            user_name=user_name,
        )
    )
    message = _build_message(
        "event",
        "playback.context.closed",
        {"playbackContextId": playback_context_id},
    )
    for target_sid in target_sids:
        _emit_message(message, target_sid)


def _save_playback_state_snapshot(user_name, playback_state):
    if not playback_state:
        return
    session_id = playback_state.get("sessionId")
    source_client_id = playback_state.get("sourceClientId")
    if not session_id or not source_client_id:
        return
    savePlaybackState(session_id, user_name, source_client_id, playback_state)


def _save_playback_context_snapshot(user_name, playback_context):
    if not playback_context:
        return
    playback_context_id = playback_context.get("playbackContextId")
    if not playback_context_id:
        return
    savePlaybackContextState(playback_context_id, user_name, playback_context)


def _create_playback_context_snapshot(user_name, playback_context):
    if not playback_context:
        return False
    playback_context_id = playback_context.get("playbackContextId")
    if not playback_context_id:
        return False
    return createPlaybackContextState(playback_context_id, user_name, playback_context)


def _update_playback_context_snapshot(user_name, playback_context):
    if not playback_context:
        return False
    playback_context_id = playback_context.get("playbackContextId")
    if not playback_context_id:
        return False
    return updatePlaybackContextState(playback_context_id, user_name, playback_context)


def _save_device_playback_state_snapshot(user_name, device_state):
    if not device_state:
        return
    playback_context_id = device_state.get("playbackContextId")
    device_session_id = device_state.get("deviceSessionId") or device_state.get("sessionId")
    source_client_id = device_state.get("sourceClientId")
    if not playback_context_id or not device_session_id or not source_client_id:
        return
    saveDevicePlaybackState(
        playback_context_id,
        device_session_id,
        user_name,
        source_client_id,
        device_state,
        is_authority=device_state.get("isAuthority") is True,
        mode=device_state.get("mode") or "normal",
    )


def _broadcast_local_queue(user_name, session_id, client_id):
    local_queue = state.get_local_queue(session_id, client_id)
    if local_queue is None:
        return
    message = _build_message("state", "queue.local.set", local_queue)
    target_sids = {
        sid for sid, _ in state.list_sids(user_name=user_name, session_id=session_id)
    }
    target_sids.update(state.list_subscribers(session_id, user_name=user_name))
    for target_sid in target_sids:
        _emit_message(message, target_sid)


def _broadcast_local_queue_to_client(user_name, target_client_id, session_id, client_id):
    local_queue = state.get_local_queue(session_id, client_id)
    if local_queue is None:
        return
    payload = dict(local_queue)
    message = _build_message("state", "queue.local.set", payload)
    message["targetClientId"] = target_client_id
    target_sid = state.get_sid_for_client(target_client_id, user_name=user_name)
    if target_sid:
        _emit_message(message, target_sid)


def _broadcast_queue_ready_complete(user_name, session_id, ready_payload, exclude_sid=None):
    message = _build_message("state", "queue.ready.complete", ready_payload)
    target_sids = {
        sid for sid, _ in state.list_sids(user_name=user_name, session_id=session_id)
    }
    target_sids.update(state.list_subscribers(session_id, user_name=user_name))
    if exclude_sid is not None:
        target_sids.discard(exclude_sid)
    for target_sid in target_sids:
        _emit_message(message, target_sid)


def _push_session_snapshot(sid, session_id):
    _restorePersistedState(sid, session_id)


def _restorePersistedState(sid, session_id):
    client_info = state.get_client_for_sid(sid)
    client_id = None if client_info is None else client_info.get("clientId")

    queue_state = state.get_queue(session_id)
    if queue_state is None:
        queue_state = getQueueState(session_id)
        if queue_state is not None:
            queue_state = state.restore_queue(
                session_id,
                queue_state,
            )

    if queue_state is not None:
        _emit_message(_build_message("state", "queue.session.sync", queue_state), sid)

    local_queues = state.list_local_queues(session_id)
    if not local_queues:
        local_queues = getLocalQueueStates(session_id)
        restored_local_queues = []
        for local_queue in local_queues:
            restored_local_queues.append(
                state.restore_local_queue(
                    session_id,
                    local_queue.get("sourceClientId"),
                    local_queue,
                )
            )
        local_queues = [
            local_queue
            for local_queue in restored_local_queues
            if local_queue is not None
        ]
    logger.debug("First Restoring %d local queues for session %s, sid %s", len(local_queues), session_id, sid)
    for local_queue in local_queues:
        logger.debug(
            "Restoring local_queue sourceClientId=%s, client_id=%s",
            local_queue.get("sourceClientId"),
            client_id,
        )
        if client_id and local_queue.get("sourceClientId") == client_id:
            continue  # Skip sending the local queue back to its own client, as it should already have the latest state
        _emit_message(_build_message("state", "queue.local.set", local_queue), sid)

    if client_id:
        active_broadcast_id = state.get_active_broadcast_for_client(client_id)
        active_broadcast = (
            None if active_broadcast_id is None else state.get_broadcast(active_broadcast_id)
        )
        if active_broadcast is not None:
            participant_state = (
                state.get_broadcast_participant_state(active_broadcast_id, client_id)
                or {}
            )
            state.update_broadcast_participant_state(
                active_broadcast_id,
                client_id,
                session_id,
                participant_state,
                online=True,
            )
            _emit_message(
                _build_message(
                    "state",
                    "broadcast.status",
                    _build_broadcast_status_payload(active_broadcast),
                ),
                sid,
            )

    playback_states = state.list_playback_states(session_id)
    if not playback_states:
        playback_states = getPlaybackStates(session_id)
        restored_playback_states = []
        for playback_state in playback_states:
            restored_playback_states.append(
                state.restore_playback_state(
                    session_id,
                    playback_state.get("sourceClientId"),
                    playback_state,
                )
            )
        playback_states = [
            playback_state
            for playback_state in restored_playback_states
            if playback_state is not None
        ]

    for playback_state in playback_states:
        _emit_message(_build_message("state", "playback.update", playback_state), sid)


def _prepare_device_registration(user_name, payload):
    client_id = payload.get("clientId")
    if not isinstance(client_id, str) or not client_id:
        raise ValueError("clientId must be a non-empty string")

    roles = payload.get("roles")
    if roles is None:
        roles = []
    if not isinstance(roles, list):
        raise ValueError("roles must be a list")

    device_name = payload.get("deviceName")
    capabilities = payload.get("capabilities") or {}
    strict_v2 = (
        isinstance(capabilities, dict)
        and capabilities.get(CAPABILITY_PLAYBACK_CONTEXT_V2) is True
    )
    if strict_v2:
        if not strict_v2_safety.startup_recovery_complete():
            raise CoreProfileNotReady(
                "strict-v2 Core startup recovery is not complete"
            )
        if not roles or len(roles) > 2 or len(set(roles)) != len(roles):
            raise ValueError("strict-v2 roles must contain distinct player/controller values")
        if not all(role in {"player", "controller"} for role in roles):
            raise ValueError("strict-v2 roles contain an unsupported value")
        roles = [role for role in ("player", "controller") if role in roles]
        for capability in STRICT_V2_REQUIRED_CAPABILITIES:
            if type(capabilities.get(capability)) is not bool:
                raise ValueError(
                    f"strict-v2 capabilities.{capability} must be a boolean"
                )
        if not isinstance(device_name, str) or not device_name.strip():
            raise ValueError("strict-v2 deviceName must be a non-empty string")
        negotiated_capabilities = negotiate_capabilities(
            capabilities,
            roles,
            current_app.config["WEBAPP"],
            allow_local_test_evidence=is_local_test_evidence_allowed(
                current_app.config["WEBAPP"],
                current_app.testing,
            ),
        )
    else:
        if device_name is None:
            device_name = client_id
        if not isinstance(device_name, str):
            raise ValueError("deviceName must be a string")
        device_name = device_name.strip() or client_id

    device_name = device_name.strip()
    alias = payload.get("alias")
    if alias is None:
        alias = payload.get("deviceAlias")
    if alias is None:
        alias = device_name

    if not isinstance(alias, str):
        raise ValueError("alias must be a string")
    if strict_v2 and not alias.strip():
        raise ValueError("strict-v2 alias must be a non-empty string")
    alias = alias.strip() or device_name
    if strict_v2:
        _reject_session_id_for_strict_v2(payload, strict_v2=True)
        device_session_id = payload.get("deviceSessionId")
    else:
        device_session_id = payload.get("deviceSessionId") or payload.get("sessionId") or client_id
    if not isinstance(device_session_id, str) or not device_session_id:
        raise ValueError("deviceSessionId must be a non-empty string")

    client_info = {
        "userName": user_name,
        "deviceName": device_name,
        "alias": alias,
        "roles": roles,
        "deviceSessionId": device_session_id,
        "capabilities": negotiated_capabilities if strict_v2 else capabilities,
    }
    if strict_v2:
        client_info["rawCapabilities"] = dict(capabilities)
        if "handoffRestoreVersion" in payload:
            if type(payload["handoffRestoreVersion"]) is not int or payload["handoffRestoreVersion"] != 1:
                raise ValueError("handoffRestoreVersion must be integer 1")
            if ("player" in roles and negotiated_capabilities.get(CAPABILITY_PLAYBACK_PREPARE)
                    and negotiated_capabilities.get(CAPABILITY_EFFECTIVE_AT)):
                client_info["handoffRestoreVersion"] = 1
    if not strict_v2:
        client_info["sessionId"] = device_session_id

    client_info["clientId"] = client_id
    return client_id, client_info


def _strict_registration_ack_fields(client: dict, session_info: dict) -> dict:
    restore = client.get("handoffRestoreVersion") == 1
    fields = {
        "negotiatedCapabilities": dict(client["capabilities"]),
        "strictV2": get_strict_v2_registration_metadata(
            (session_info or {}).get("connectionNonce"), handoff_restore=restore
        ),
    }
    if restore:
        fields["handoffRestoreVersion"] = 1
    return fields


def _register_device(sid, user_name, payload, *, prepared=None):
    if prepared is None:
        prepared = _prepare_device_registration(user_name, payload)
    client_id, client_info = prepared
    return state.register_client(sid, client_id, client_info)


def _route_command(sender, message):
    target_client_id, target_sid, target_client = _resolve_control_target(sender, message)

    outgoing = _build_message(
        "command",
        message["action"],
        message["payload"],
        requestId=message.get("requestId"),
        sourceClientId=sender["clientId"],
        targetClientId=target_client_id,
    )
    _emit_message(outgoing, target_sid)


def _resolve_control_target(sender, message):
    target_client_id = message.get("targetClientId")
    if not target_client_id:
        raise ValueError("Missing targetClientId")

    user_name = sender.get("userName")
    target_sid = state.get_sid_for_client(target_client_id, user_name=user_name)
    target_client = state.get_client(target_client_id, user_name=user_name)
    if target_client is None and state.get_client(target_client_id) is not None:
        raise PermissionError("Cross-user control is not allowed")
    if target_sid is None or target_client is None:
        raise LookupError("Target client is offline")

    if target_client.get("userName") != sender.get("userName"):
        raise PermissionError("Cross-user control is not allowed")

    _ensure_not_follow_source_control(sender, target_client_id, message["action"])

    return target_client_id, target_sid, target_client


def _get_active_follow_relationship(client_id):
    if not client_id:
        return None
    return state.get_follow_relationship(client_id)


def _ensure_not_follow_source_control(current_client, target_client_id, action):
    if current_client is None:
        return
    relationship = _get_active_follow_relationship(current_client.get("clientId"))
    if relationship is None:
        return
    if relationship.get("sourceClientId") != target_client_id:
        return
    if action in CONTROL_ACTIONS:
        raise FollowControlForbiddenError(
            "Follow participants cannot control the source timeline"
        )


def _ensure_not_follow_source_context_control(current_client, playback_context_id, action):
    if current_client is None:
        return
    relationship = _get_active_follow_relationship(current_client.get("clientId"))
    if relationship is None:
        return
    if relationship.get("sourcePlaybackContextId") != playback_context_id:
        return
    if action in CONTROL_ACTIONS:
        raise FollowControlForbiddenError(
            "Follow participants cannot control the source timeline"
        )


def _ensure_not_follow_source_queue_update(current_client, session_id, owner_client_id=None):
    if current_client is None:
        return
    relationship = _get_active_follow_relationship(current_client.get("clientId"))
    if relationship is None:
        return
    if (
        relationship.get("sourceSessionId") == session_id
        or (
            owner_client_id is not None
            and relationship.get("sourceClientId") == owner_client_id
        )
    ):
        raise FollowControlForbiddenError(
            "Follow participants cannot control the source timeline"
        )


def _new_broadcast_id():
    return f"broadcast-{uuid.uuid4().hex[:12]}"


def _is_non_negative_int(value):
    return type(value) is int and value >= 0


def _is_int(value):
    return type(value) is int


def _build_broadcast_core_payload(broadcast, extra=None):
    server_time_ms = _server_time_ms()
    server_updated_at_ms = broadcast.get("serverUpdatedAtMs")
    if server_updated_at_ms is None and isinstance(broadcast.get("updatedAt"), (int, float)):
        server_updated_at_ms = int(broadcast["updatedAt"] * 1000)
    payload = {
        "broadcastId": broadcast.get("broadcastId"),
        "timelineId": broadcast.get("timelineId") or f"broadcast:{broadcast.get('broadcastId')}",
        "authorityClientId": broadcast.get("authorityClientId") or "server",
        "originClientId": broadcast.get("originClientId") or broadcast.get("updatedByClientId"),
        "ownerClientId": broadcast.get("ownerClientId"),
        "participants": list(broadcast.get("participants") or []),
        "queueSongIds": list(broadcast.get("queueSongIds") or []),
        "currentIndex": broadcast.get("currentIndex", 0),
        "trackId": broadcast.get("trackId"),
        "positionMs": broadcast.get("positionMs", 0),
        "state": broadcast.get("state") or "stopped",
        "version": broadcast.get("version", 0),
        "epoch": broadcast.get("epoch", 0),
        "queueRevision": broadcast.get("queueRevision", 0),
        "controlVersion": broadcast.get("controlVersion", broadcast.get("version", 0)),
        "serverUpdatedAtMs": server_updated_at_ms,
        "serverTimeMs": server_time_ms,
        "playbackRate": broadcast.get("playbackRate", 1.0),
        "followDelayMs": broadcast.get("followDelayMs", DEFAULT_FOLLOW_DELAY_MS),
        "updatedByClientId": broadcast.get("updatedByClientId"),
        "controlPolicy": broadcast.get("controlPolicy"),
        "updatedAt": None if server_updated_at_ms is None else server_updated_at_ms / 1000,
    }
    if broadcast.get("playbackContextId") is not None:
        payload["playbackContextId"] = broadcast.get("playbackContextId")
        payload["contextType"] = "broadcast"
    if broadcast.get("effectiveAtServerMs") is not None:
        payload["effectiveAtServerMs"] = broadcast.get("effectiveAtServerMs")
    if extra:
        payload.update(extra)
    return payload


def _build_broadcast_status_payload(broadcast):
    return {
        "broadcast": _build_broadcast_core_payload(broadcast),
        "participantStates": state.list_broadcast_participant_states(
            broadcast.get("broadcastId")
        ),
    }


def _strict_broadcast_client_online(user_name, client_id):
    sid = state.get_sid_for_client(client_id, user_name=user_name)
    return sid is not None and socketio.server.manager.is_connected(
        sid,
        namespace="/emo",
    )


def _get_broadcast_from_payload(current_user_name, payload):
    broadcast_id = payload.get("broadcastId")
    playback_context_id = _get_broadcast_playback_context_id(payload)
    if broadcast_id is not None:
        if not isinstance(broadcast_id, str) or not broadcast_id:
            raise ValueError("broadcastId must be a non-empty string")
        broadcast = state.get_broadcast(broadcast_id)
        if broadcast is None and playback_context_id is not None:
            broadcast = _restore_broadcast_from_playback_context(
                current_user_name,
                playback_context_id,
            )
    elif playback_context_id is not None:
        broadcast = state.get_broadcast_by_playback_context(playback_context_id)
        if broadcast is None:
            broadcast = _restore_broadcast_from_playback_context(
                current_user_name,
                playback_context_id,
            )
    else:
        raise ValueError("broadcastId must be a non-empty string")
    if broadcast is None:
        raise LookupError("Broadcast not found")
    if broadcast.get("userName") != current_user_name:
        raise PermissionError("Cross-user broadcast access is not allowed")
    if broadcast_id is not None and broadcast.get("broadcastId") != broadcast_id:
        raise ValueError("broadcastId does not match playbackContextId")
    if playback_context_id is not None:
        broadcast_playback_context_id = broadcast.get("playbackContextId")
        if broadcast_playback_context_id != playback_context_id:
            raise ValueError("playbackContextId does not match broadcast")
    return broadcast


def _get_broadcast_playback_context_id(payload, strict_v2=False):
    _reject_session_id_for_strict_v2(payload, strict_v2)
    playback_context_id = payload.get("playbackContextId")
    if playback_context_id is None:
        return None
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playbackContextId must be a non-empty string")
    return playback_context_id


def _sync_broadcast_playback_context(broadcast):
    playback_context_id = broadcast.get("playbackContextId")
    if not playback_context_id:
        return None
    existing_context = state.get_playback_context(playback_context_id)
    if existing_context is None:
        persisted_context = getPlaybackContextState(playback_context_id)
        if persisted_context is not None:
            existing_context = state.restore_playback_context(
                playback_context_id,
                persisted_context,
            )
    if existing_context is not None and not (
        existing_context.get("userName") == broadcast.get("userName")
        and existing_context.get("contextType") == "broadcast"
        and existing_context.get("broadcastId") == broadcast.get("broadcastId")
    ):
        if existing_context.get("userName") != broadcast.get("userName"):
            raise PermissionError("Playback context belongs to another user")
        raise BroadcastConflictError("Playback context is already in use")
    try:
        playback_context = state.upsert_broadcast_playback_context(
            playback_context_id,
            broadcast.get("broadcastId"),
            broadcast.get("userName"),
            broadcast.get("authorityClientId") or "server",
            broadcast.get("originClientId") or broadcast.get("updatedByClientId"),
            broadcast.get("participants") or [],
            broadcast.get("queueSongIds") or [],
            owner_client_id=broadcast.get("ownerClientId"),
            control_policy=broadcast.get("controlPolicy"),
            follow_delay_ms=broadcast.get("followDelayMs"),
            current_index=broadcast.get("currentIndex", 0),
            position_ms=broadcast.get("positionMs", 0),
            state_name=broadcast.get("state") or "stopped",
            queue_revision=broadcast.get("queueRevision"),
            control_version=broadcast.get(
                "controlVersion",
                broadcast.get("version"),
            ),
            version=broadcast.get("version"),
            epoch=broadcast.get("epoch"),
            timeline_id=broadcast.get("timelineId"),
        )
    except PlaybackContextConflictError:
        raise BroadcastConflictError("Playback context is already in use")
    if playback_context is not None:
        _save_playback_context_snapshot(broadcast.get("userName"), playback_context)
    return playback_context


def _restore_broadcast_from_playback_context(user_name, playback_context_id):
    playback_context = _get_existing_playback_context(
        playback_context_id,
        user_name,
    )
    if playback_context is None or playback_context.get("contextType") != "broadcast":
        return None
    _ensure_playback_context_for_user(playback_context, user_name)
    try:
        broadcast = state.restore_broadcast_playback_context(playback_context)
    except PlaybackContextConflictError:
        raise BroadcastConflictError("Playback context is already in use")
    if broadcast is None:
        return None

    participant_ids = set(broadcast.get("participants") or [])
    for device_state in getDevicePlaybackStates(playback_context_id):
        client_id = (
            device_state.get("clientId")
            or device_state.get("sourceClientId")
            or device_state.get("ownerClientId")
        )
        if client_id not in participant_ids:
            continue
        state.update_broadcast_participant_state(
            broadcast.get("broadcastId"),
            client_id,
            device_state.get("deviceSessionId") or device_state.get("sessionId"),
            device_state,
            online=state.get_sid_for_client(client_id, user_name=user_name) is not None,
        )
    return broadcast


def _ensure_broadcast_playback_context_available(user_name, playback_context_id):
    if not playback_context_id:
        return
    existing_context = _get_existing_playback_context(
        playback_context_id,
        user_name,
    )
    if existing_context is None:
        return
    _ensure_playback_context_for_user(existing_context, user_name)
    raise BroadcastConflictError("Playback context is already in use")


def _validate_control_policy(control_policy):
    if control_policy is None:
        return "participants_and_controllers_can_control"
    if control_policy not in CONTROL_POLICIES:
        raise ValueError("Unsupported broadcast controlPolicy")
    return control_policy


def _validate_broadcast_queue(queue_song_ids, current_index, position_ms):
    if not isinstance(queue_song_ids, list):
        raise ValueError("queueSongIds must be a list")
    if not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids):
        raise ValueError("queueSongIds must contain non-empty strings")
    if not _is_int(current_index):
        raise ValueError("currentIndex must be an integer")
    if not _is_int(position_ms):
        raise ValueError("positionMs must be an integer")
    if queue_song_ids:
        if current_index < 0 or current_index >= len(queue_song_ids):
            raise ValueError("currentIndex is out of bounds")
        if position_ms < 0:
            raise ValueError("positionMs must be >= 0")
    elif current_index != 0 or position_ms != 0:
        raise ValueError("empty queue must use currentIndex=0 and positionMs=0")


def _get_broadcast_base_control_version(payload):
    if "baseControlVersion" in payload:
        base_version = payload.get("baseControlVersion")
        if not _is_int(base_version):
            raise ValueError("baseControlVersion must be an integer")
        return base_version
    base_version = payload.get("baseVersion")
    if not _is_int(base_version):
        raise ValueError("baseVersion must be an integer")
    return base_version


def _get_optional_broadcast_base_control_version(payload):
    if "baseControlVersion" in payload or "baseVersion" in payload:
        return _get_broadcast_base_control_version(payload)
    return None


def _ensure_broadcast_base_control_version_current(broadcast, expected_version):
    if expected_version is None:
        return
    current_control_version = broadcast.get(
        "controlVersion",
        broadcast.get("version"),
    )
    if current_control_version != expected_version:
        raise BroadcastConflictError(
            "Broadcast control version conflict",
            current_version=broadcast.get("version"),
            current_control_version=current_control_version,
        )


def _get_optional_source_base_control_version(payload):
    if "baseControlVersion" not in payload:
        return None
    base_version = payload.get("baseControlVersion")
    if not _is_int(base_version):
        raise ValueError("baseControlVersion must be an integer")
    return base_version


def _get_base_queue_revision(payload):
    if "baseQueueRevision" not in payload:
        return None
    base_revision = payload.get("baseQueueRevision")
    if not _is_int(base_revision):
        raise ValueError("baseQueueRevision must be an integer")
    return base_revision


def _update_active_broadcast_state(
    broadcast_id,
    updated_by_client_id,
    supersede_pending=True,
    **kwargs,
):
    try:
        updated = state.update_broadcast_state(
            broadcast_id,
            updated_by_client_id,
            require_active=True,
            **kwargs,
        )
    except BroadcastInactiveError as exc:
        raise ValueError(str(exc))
    except BroadcastVersionMismatchError as exc:
        raise BroadcastConflictError(
            "Broadcast control version conflict",
            current_version=exc.current_version,
            current_control_version=exc.current_control_version,
        )
    if updated is None:
        raise LookupError("Broadcast not found")
    if supersede_pending:
        _supersede_prepares_for_timeline(
            updated.get("timelineId") or f"broadcast:{broadcast_id}"
        )
    _sync_broadcast_playback_context(updated)
    return updated


def _has_role(client, role):
    return role in (client.get("roles") or [])


def _handle_device_set_volume(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None or not _has_role(current_client, "controller"):
        raise PermissionError("Device volume control requires the controller role")
    if not _client_supports(
        current_client,
        CAPABILITY_REMOTE_VOLUME_CONTROL,
    ):
        raise CapabilityRequiredError(
            "Controller did not negotiate remoteVolumeControl"
        )

    target_client_id = payload["targetClientId"]
    target_device_session_id = payload["targetDeviceSessionId"]
    target_client = state.get_client(
        target_client_id,
        user_name=current_user_name,
    )
    target_sid = state.get_sid_for_client(
        target_client_id,
        user_name=current_user_name,
    )
    if target_client is None or target_sid is None:
        raise LookupError("Target device is not online")
    if target_client.get("deviceSessionId") != target_device_session_id:
        raise LookupError("Target device session is not online")
    if not _has_role(target_client, "player"):
        raise PermissionError("Target device is not a player")
    if not _client_supports(
        target_client,
        CAPABILITY_REMOTE_VOLUME_CONTROL,
    ):
        raise CapabilityRequiredError(
            "Target device did not negotiate remoteVolumeControl"
        )
    if not _client_supports(target_client, CAPABILITY_CAN_SET_VOLUME):
        raise CapabilityRequiredError("Target device cannot set volume")
    if not socketio.server.manager.is_connected(target_sid, namespace="/emo"):
        raise LookupError("Target device socket is not online")
    if not strict_v2_safety.reserve_emit(target_sid):
        raise LookupError("Target device send buffer is unavailable")
    try:
        _emit_message(
            _build_message(
                "command",
                "device.setVolume",
                {
                    "sourceClientId": current_client.get("clientId"),
                    "volume": payload["volume"],
                },
            ),
            target_sid,
            emit_reserved=True,
        )
    finally:
        strict_v2_safety.release_emit(target_sid)
    _send_ack(request_id)


def _build_device_volume_update_message(volume_state):
    if not isinstance(volume_state, dict):
        return None
    return _build_message(
        "event",
        "device.volume.update",
        {
            "sourceClientId": volume_state.get("sourceClientId"),
            "deviceSessionId": volume_state.get("deviceSessionId"),
            "volume": volume_state.get("volume"),
            "clientSeq": volume_state.get("clientSeq"),
            "serverUpdatedAtMs": volume_state.get("serverUpdatedAtMs"),
        },
    )


def _broadcast_device_volume_update(user_name, source_sid, volume_state):
    message = _build_device_volume_update_message(volume_state)
    if message is None:
        return None
    target_sids = {source_sid}
    for target_sid, target_client in state.list_sids(user_name=user_name):
        if (
            _has_role(target_client, "controller")
            and _client_supports(
                target_client,
                CAPABILITY_REMOTE_VOLUME_CONTROL,
            )
        ):
            target_sids.add(target_sid)
    for target_sid in sorted(target_sids):
        _emit_message(message, target_sid)
    return message


def _handle_device_volume_update(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None or not _has_role(current_client, "player"):
        raise PermissionError("Device volume feedback requires the player role")
    if not _client_supports(
        current_client,
        CAPABILITY_REMOTE_VOLUME_CONTROL,
    ) or not _client_supports(current_client, CAPABILITY_CAN_SET_VOLUME):
        raise CapabilityRequiredError(
            "Device did not negotiate remote volume feedback"
        )
    if payload["deviceSessionId"] != current_client.get("deviceSessionId"):
        raise PermissionError("deviceSessionId does not match the registered device")
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    if not isinstance(connection_nonce, str) or not connection_nonce:
        raise PermissionError("Registered connection provenance is missing")

    volume_state, created = state.record_strict_device_volume_state(
        current_user_name,
        current_client.get("clientId"),
        current_client.get("deviceSessionId"),
        payload,
        connection_nonce,
    )
    update_message = _build_device_volume_update_message(volume_state)
    _store_event_confirmations([update_message])
    if created:
        _run_post_commit_push(
            "device.volume.update",
            request_id,
            lambda: _broadcast_device_volume_update(
                current_user_name,
                request.sid,
                volume_state,
            ),
        )
    else:
        _run_post_commit_push(
            "device.volume.update",
            request_id,
            lambda: _emit_message(update_message, request.sid),
        )
    return volume_state


def _can_control_broadcast(client, broadcast):
    if client.get("userName") != broadcast.get("userName"):
        return False

    client_id = client.get("clientId")
    if client_id == broadcast.get("ownerClientId"):
        return True

    is_participant = client_id in (broadcast.get("participants") or [])
    is_controller = _has_role(client, "controller")
    control_policy = broadcast.get("controlPolicy") or "participants_and_controllers_can_control"

    if control_policy == "participants_can_control":
        return is_participant
    if control_policy == "controllers_only":
        return is_controller
    if control_policy == "participants_and_controllers_can_control":
        return is_participant or is_controller
    if control_policy == "owner_only":
        return False
    return False


def _require_broadcast_control(current_client, broadcast):
    if current_client is None:
        raise PermissionError("Register the device before controlling broadcast")
    if not _can_control_broadcast(current_client, broadcast):
        raise PermissionError("Broadcast control is not allowed")


def _resolve_broadcast_start_participants(current_user_name, current_client, payload):
    target_mode = payload.get("targetMode")
    if target_mode not in (
        "selectedClients",
        "allOnlinePlayers",
        "allOnlinePlayersExceptSelf",
    ):
        raise ValueError("Unsupported broadcast targetMode")

    participants = []
    skipped_client_ids = []
    seen = set()

    def maybe_add_client(client_id):
        if not isinstance(client_id, str) or not client_id:
            raise ValueError("targetClientIds must contain non-empty strings")
        if client_id in seen:
            return
        seen.add(client_id)

        client = state.get_client(client_id, user_name=current_user_name)
        if client is None:
            if state.get_client(client_id) is not None:
                raise PermissionError("Cross-user broadcast target is not allowed")
            skipped_client_ids.append(client_id)
            return
        if client.get("userName") != current_user_name:
            raise PermissionError("Cross-user broadcast target is not allowed")
        if not _has_role(client, "player"):
            skipped_client_ids.append(client_id)
            return
        if (
            _is_strict_playback_context_v2(client)
            and not _client_supports(client, CAPABILITY_SUPPORTS_BROADCAST)
        ):
            skipped_client_ids.append(client_id)
            return
        participants.append(client_id)

    if target_mode == "selectedClients":
        target_client_ids = payload.get("targetClientIds")
        if not isinstance(target_client_ids, list):
            raise ValueError("targetClientIds must be a list")
        for client_id in target_client_ids:
            maybe_add_client(client_id)
    else:
        for client in _list_clients(user_name=current_user_name):
            if not _has_role(client, "player"):
                continue
            if (
                target_mode == "allOnlinePlayersExceptSelf"
                and client.get("clientId") == current_client.get("clientId")
            ):
                continue
            maybe_add_client(client.get("clientId"))

    if not participants:
        raise ValueError("broadcast.start requires at least one online player participant")
    return participants, skipped_client_ids


def _strict_broadcast_participant_eligible(client):
    return (
        client is not None
        and _has_role(client, "player")
        and all(
            _client_supports(client, capability)
            for capability in STRICT_BROADCAST_PARTICIPANT_CAPABILITIES
        )
    )


def _get_strict_broadcast_context(current_user_name, playback_context_id):
    context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    _ensure_playback_context_active(context)
    return context


def _get_online_strict_broadcast_authority(current_user_name, context):
    authority_client_id = context.get("authorityClientId")
    authority = state.get_client(
        authority_client_id,
        user_name=current_user_name,
    )
    authority_sid = state.get_sid_for_client(
        authority_client_id,
        user_name=current_user_name,
    )
    if authority is None or authority_sid is None:
        raise PlaybackAuthorityOfflineError("Playback context authority is offline")
    if not socketio.server.manager.is_connected(authority_sid, namespace="/emo"):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority socket is unavailable"
        )
    if authority.get("deviceSessionId") != context.get("authorityDeviceSessionId"):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority device is not connected"
        )
    if not _strict_broadcast_participant_eligible(authority):
        raise CapabilityRequiredError(
            "Playback context authority lacks Broadcast playback capabilities"
        )
    return authority


def _get_exact_online_strict_broadcast_authority(
    current_user_name,
    context,
):
    authority_client_id = context.get("authorityClientId")
    authority_device_session_id = context.get("authorityDeviceSessionId")
    generation = state.get_current_physical_generation(
        current_user_name,
        authority_client_id,
        authority_device_session_id,
    )
    if generation is None:
        raise PlaybackAuthorityOfflineError(
            "Playback context authority generation is offline"
        )
    authority = state.get_client(
        authority_client_id,
        user_name=current_user_name,
    )
    if authority is None or authority.get("deviceSessionId") != (
        authority_device_session_id
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority device is not connected"
        )
    if not socketio.server.manager.is_connected(
        generation["sid"],
        namespace="/emo",
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority socket is unavailable"
        )
    if not _strict_broadcast_participant_eligible(authority):
        raise CapabilityRequiredError(
            "Playback context authority lacks Broadcast playback capabilities"
        )
    return authority, generation


def _resolve_strict_broadcast_start_participants(
    current_user_name,
    context,
    payload,
    candidate_client_ids,
):
    authority_client_id = context["authorityClientId"]
    requested_participants = payload.get("participants")
    participants = []
    participant_generations = {}
    skipped_client_ids = set()
    explicit = requested_participants is not None
    candidate_ids = list(candidate_client_ids)
    candidate_ids = sorted(set(candidate_ids) - {authority_client_id})
    if explicit and len(candidate_ids) > 20:
        raise ValueError("Broadcast participants exceeds 20 ordinary devices")
    for client_id in sorted(set(candidate_ids)):
        if client_id == authority_client_id:
            continue
        client = state.get_client(client_id, user_name=current_user_name)
        if client is None:
            other_user_client = state.get_client(client_id)
            if other_user_client is not None:
                raise PermissionError("Cross-user broadcast target is not allowed")
            if explicit:
                skipped_client_ids.add(client_id)
            continue
        if client.get("userName") != current_user_name:
            raise PermissionError("Cross-user broadcast target is not allowed")
        device_session_id = client.get("deviceSessionId")
        generation = state.get_current_physical_generation(
            current_user_name,
            client_id,
            device_session_id,
        )
        if generation is None or not socketio.server.manager.is_connected(
            generation["sid"],
            namespace="/emo",
        ):
            if explicit:
                skipped_client_ids.add(client_id)
            continue
        try:
            requireEffectiveAtPlayer(
                state,
                current_user_name,
                client_id,
            )
        except EffectiveAtEligibilityError:
            if explicit:
                skipped_client_ids.add(client_id)
            continue
        bindings = listActivePlaybackContextBindings(
            current_user_name,
            client_id,
            device_session_id,
        )
        if len(bindings) != 1:
            if explicit:
                skipped_client_ids.add(client_id)
            continue
        suspended_context_id = bindings[0]["playbackContextId"]
        if suspended_context_id == context["playbackContextId"]:
            continue
        suspended = getPlaybackContextState(suspended_context_id)
        if suspended is None or suspended.get("lifecycle") != "active":
            if explicit:
                skipped_client_ids.add(client_id)
            continue
        try:
            requirePlaybackHandoffTargetResourceAvailable(
                playback_context_id=suspended_context_id,
                user_name=current_user_name,
                client_id=client_id,
                device_session_id=device_session_id,
            )
        except PlaybackContextHandoffBarrierError as exc:
            raise BroadcastConflictError(str(exc)) from exc
        device_state = getDevicePlaybackState(suspended_context_id, client_id)
        applied_control_version = (
            0
            if device_state is None
            or device_state.get("contextEpoch") != suspended.get("epoch")
            else device_state.get("appliedControlVersion", 0)
        )
        participants.append(
            {
                "clientId": client_id,
                "deviceSessionId": device_session_id,
                "suspendedPlaybackContextId": suspended_context_id,
                "suspendedEpoch": suspended["epoch"],
                "suspendedVersion": suspended["version"],
                "suspendedQueueRevision": suspended["queueRevision"],
                "suspendedControlVersion": suspended["controlVersion"],
                "suspendedAppliedControlVersion": applied_control_version,
            }
        )
        participant_generations[(client_id, device_session_id)] = generation

    if not explicit and len(participants) > 20:
        skipped_client_ids.update(
            item["clientId"] for item in participants[20:]
        )
        participants = participants[:20]
    if not participants:
        raise ValueError(
            "Broadcast start requires at least one eligible ordinary participant"
        )
    participant_ids = [item["clientId"] for item in participants]
    return (
        participants,
        sorted(skipped_client_ids - set(participant_ids)),
        participant_generations,
    )


def _expire_broadcast_authority_disconnect_later(
    broadcast_id,
    deadline_ms,
):
    delay_seconds = max(0, deadline_ms - _server_time_ms()) / 1000
    socketio.sleep(delay_seconds)
    stopped = state.stop_broadcast_if_authority_deadline(
        broadcast_id,
        deadline_ms,
    )
    if stopped is None:
        return
    _run_post_commit_push(
        "broadcast.stop",
        None,
        lambda: _broadcast_to_participants(
            stopped,
            "broadcast.stop",
            "command",
            stopped.get("authorityClientId"),
        ),
    )


def _suspend_strict_broadcasts_for_authority_disconnect(client_info):
    client_id = client_info.get("clientId")
    user_name = client_info.get("userName")
    device_session_id = client_info.get("deviceSessionId")
    server_time_ms = _server_time_ms()
    deadline_ms = server_time_ms + BROADCAST_AUTHORITY_DISCONNECT_TIMEOUT_MS
    persisted = suspendBroadcastForAuthorityDisconnect(
        user_name,
        client_id,
        device_session_id,
        server_time_ms,
        deadline_ms,
    )
    if persisted is not None:
        _run_post_commit_push(
            "broadcast.waiting",
            None,
            lambda: _emit_r18_broadcast_projection(persisted),
        )
        return [persisted]
    if _is_strict_playback_context_v2(client_info):
        return []
    for broadcast in state.list_broadcasts(user_name=user_name):
        if broadcast.get("authorityClientId") != client_id:
            continue
        if broadcast.get("authorityClientId") == "server":
            continue
        deadline_ms = _server_time_ms() + BROADCAST_AUTHORITY_DISCONNECT_TIMEOUT_MS
        suspended = state.suspend_broadcast_for_authority_disconnect(
            broadcast["broadcastId"],
            client_id,
            device_session_id,
            deadline_ms,
        )
        if suspended is None:
            continue
        suspended["effectiveAtServerMs"] = _effective_at_server_ms(
            PROTOCOL_SINGLE_FUTURE
        )
        _run_post_commit_push(
            "broadcast.pause",
            None,
            lambda: _broadcast_to_participants(
                suspended,
                "broadcast.pause",
                "command",
                client_id,
            ),
        )
        _run_post_commit_push(
            "broadcast.stop",
            None,
            lambda: socketio.start_background_task(
                _expire_broadcast_authority_disconnect_later,
                broadcast["broadcastId"],
                deadline_ms,
            ),
        )


def _prepare_strict_broadcast_participant_registration(client_info):
    if client_info is None or not _has_role(client_info, "player"):
        return None
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    if not isinstance(connection_nonce, str) or not connection_nonce:
        return None
    return createBroadcastRegistrationReplay(
        client_info["userName"],
        client_info["clientId"],
        client_info["deviceSessionId"],
        connection_nonce,
        _server_time_ms(),
        allow_nonterminal=_strict_broadcast_participant_eligible(
            client_info
        ),
    )


def _is_critical_broadcast_registration_replay(replay):
    if replay is None or not replay.get("created"):
        return False
    delivery = replay.get("delivery") or {}
    return delivery.get("action") in {"stop", "restore"}


def _emit_strict_broadcast_participant_registration(
    replay,
    recipient_client=None,
):
    if replay is None or not replay.get("created"):
        return
    delivery = replay["delivery"]
    _emit_message(
        _build_message(
            "event",
            "broadcast.%s" % delivery["action"],
            delivery["payload"],
        ),
        request.sid,
        recipient_client=recipient_client,
    )


def _prepare_strict_broadcast_source_terminal_registration(client_info):
    if client_info is None or not _has_role(client_info, "player"):
        return []
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    if not isinstance(connection_nonce, str) or not connection_nonce:
        return []
    with _source_terminal_replay_lock:
        seen = set(_source_terminal_replays.get(connection_nonce, ()))
    return [
        item
        for item in listFullTerminalBroadcastsForSource(
            client_info["userName"],
            client_info["clientId"],
            client_info["deviceSessionId"],
        )
        if item["broadcastId"] not in seen
    ]


def _emit_strict_broadcast_source_terminal_registration(replays):
    if not replays:
        return
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    for replay in replays:
        _emit_message(
            _build_message(
                "event",
                "broadcast.stop",
                replay["snapshot"],
            ),
            request.sid,
        )
        if isinstance(connection_nonce, str) and connection_nonce:
            with _source_terminal_replay_lock:
                _source_terminal_replays.setdefault(
                    connection_nonce,
                    set(),
                ).add(replay["broadcastId"])


def _broadcast_to_participants(broadcast, action, msg_type, source_client_id, request_id=None, extra_payload=None):
    payload = _build_broadcast_core_payload(broadcast, extra_payload)
    for target_client_id in broadcast.get("participants") or []:
        target_client = state.get_client(
            target_client_id,
            user_name=broadcast.get("userName"),
        )
        if (
            _is_strict_playback_context_v2(target_client)
            and not _client_supports(target_client, CAPABILITY_SUPPORTS_BROADCAST)
        ):
            continue
        target_sid = state.get_sid_for_client(
            target_client_id,
            user_name=broadcast.get("userName"),
        )
        if target_sid is None:
            continue
        message = _build_message(
            msg_type,
            action,
            payload,
            requestId=request_id,
            sourceClientId=source_client_id,
            targetClientId=target_client_id,
        )
        _emit_message(message, target_sid)


def _broadcast_status_to_requester(broadcast):
    _emit_message(
        _build_message(
            "state",
            "broadcast.status",
            _build_broadcast_status_payload(broadcast),
        )
    )


def _estimate_broadcast_position_ms(broadcast, now=None):
    position_ms = broadcast.get("positionMs", 0)
    if broadcast.get("state") != "playing":
        return position_ms

    now = time.time() if now is None else now
    updated_at = broadcast.get("updatedAt")
    if not isinstance(updated_at, (int, float)):
        return position_ms
    return max(0, int(position_ms + ((now - updated_at) * 1000)))


def _required_broadcast_ready_clients(owner_client_id, participant_ids):
    if owner_client_id in participant_ids:
        return [owner_client_id]
    return list(participant_ids)


def _send_playback_prepare(prepare, payload):
    commit_payload = prepare.get("commitPayload") or {}
    user_name = commit_payload.get("userName")
    handoff_id = commit_payload.get("handoffId")
    strict_handoff = commit_payload.get("_strictV2Handoff") is True
    handoff = (
        state.get_playback_handoff(handoff_id) or getPlaybackHandoff(handoff_id)
        if handoff_id
        else None
    )
    sent_target_ids = set()
    for target_client_id in prepare.get("targetClientIds") or []:
        target_client = state.get_client(target_client_id, user_name=user_name)
        exact_handoff = (
            handoff is not None and _has_exact_handoff_generations(handoff)
        )
        target_generation = (
            _current_handoff_generation(handoff, "target")
            if exact_handoff
            else None
        )
        if exact_handoff:
            if target_generation is None:
                return False
            target_sid = target_generation["sid"]
        else:
            target_sid = state.get_sid_for_client(
                target_client_id,
                user_name=user_name,
            )
        if target_client is None or target_sid is None:
            if strict_handoff:
                return False
            continue
        target_payload = dict(payload)
        is_context_prepare = _is_context_payload(target_payload)
        target_payload["deviceSessionId"] = _device_session_id(target_client)
        if not is_context_prepare or not _is_strict_playback_context_v2(target_client):
            target_payload["sessionId"] = _device_session_id(target_client)
        elif _is_strict_playback_context_v2(target_client):
            target_payload.pop("targetClientId", None)
        if _is_strict_playback_context_v2(target_client):
            message = _build_message(
                "command",
                "playback.prepare",
                target_payload,
            )
        else:
            message = _build_message(
                "command",
                "playback.prepare",
                target_payload,
                requestId=f"{prepare['prepareId']}-{target_client_id}",
                targetClientId=target_client_id,
            )
        _emit_message(message, target_sid)
        sent_target_ids.add(target_client_id)
    return not strict_handoff or sent_target_ids == set(
        prepare.get("targetClientIds") or []
    )


def _send_target_player_play(
    target_client_id,
    source_client_id,
    request_id,
    session_id,
    effective_at_server_ms,
    control_version,
    extra_payload=None,
    user_name=None,
):
    target_sid = state.get_sid_for_client(target_client_id, user_name=user_name)
    if target_sid is None:
        return
    target_client = state.get_client(target_client_id, user_name=user_name)
    payload = {
        "effectiveAtServerMs": effective_at_server_ms,
        "controlVersion": control_version,
    }
    if not _is_strict_playback_context_v2(target_client):
        payload["sessionId"] = session_id
    payload.update(extra_payload or {})
    _emit_message(
        _build_message(
            "command",
            "player.play",
            payload,
            requestId=request_id,
            sourceClientId=source_client_id,
            targetClientId=target_client_id,
        ),
        target_sid,
    )


def _send_strict_handoff_commit(
    handoff: Dict[str, object],
    playback_context_id: str,
    handoff_id: str,
    source_client_id: str,
    control_version: int,
    server_time_ms: int,
    effective_at_server_ms: int,
    position_ms: int,
    playback_rate: float,
) -> bool:
    target_generation = _current_handoff_generation(handoff, "target")
    if target_generation is None:
        return False
    _emit_message(
        _build_message(
            "command",
            "player.play",
            {
                "playbackContextId": playback_context_id,
                "handoffId": handoff_id,
                "controlVersion": control_version,
                "sourceClientId": source_client_id,
                "serverTimeMs": server_time_ms,
                "effectiveAtServerMs": effective_at_server_ms,
                "positionMs": position_ms,
                "playbackRate": playback_rate,
            },
        ),
        target_generation["sid"],
    )
    return True


def _prepare_ready_to_commit(prepare, now_ms=None):
    now_ms = _server_time_ms() if now_ms is None else now_ms
    ready = set(prepare.get("readyClientIds") or set())
    failed = set(prepare.get("failedClientIds") or set())
    targets = set(prepare.get("targetClientIds") or [])
    required = set(prepare.get("requiredClientIds") or [])
    if required & failed:
        return False
    if targets and targets <= ready:
        return True
    return bool(required and required <= ready and now_ms >= prepare.get("expiresAtMs", 0))


def _create_broadcast_prepare(
    action,
    current_user_name,
    current_client,
    participant_ids,
    request_id,
    request_sid,
    commit_payload,
):
    prepare_id = _new_prepare_id()
    now_ms = _server_time_ms()
    try:
        prepare = state.create_prepare(
            prepare_id,
            action,
            commit_payload["timelineId"],
            participant_ids,
            _required_broadcast_ready_clients(
                commit_payload["ownerClientId"],
                participant_ids,
            ),
            commit_payload["controlVersion"],
            commit_payload,
            now_ms,
            now_ms + PREPARE_TIMEOUT_MS,
            request_sid=request_sid,
            request_id=request_id,
        )
    except PlaybackContextConflictError:
        raise BroadcastConflictError("Playback context is already in use")
    prepare_payload = {
        "prepareId": prepare_id,
        "broadcastId": commit_payload["broadcastId"],
        "ownerClientId": commit_payload["ownerClientId"],
        "timelineId": commit_payload["timelineId"],
        "sourceClientId": current_client.get("clientId"),
        "queueSongIds": list(commit_payload.get("queueSongIds") or []),
        "currentIndex": commit_payload.get("currentIndex", 0),
        "trackId": commit_payload.get("trackId"),
        "positionMs": commit_payload.get("positionMs", 0),
        "controlVersion": commit_payload["controlVersion"],
        "state": "playing",
    }
    if commit_payload.get("playbackContextId") is not None:
        prepare_payload["playbackContextId"] = commit_payload.get("playbackContextId")
        prepare_payload["contextType"] = "broadcast"
    _send_playback_prepare(prepare, prepare_payload)
    socketio.start_background_task(_expire_prepare_later, prepare_id)
    _send_ack(
        request_id,
        {
            "preparing": True,
            "prepareId": prepare_id,
            "broadcastId": commit_payload["broadcastId"],
            "participants": list(participant_ids),
            "protocolPath": PROTOCOL_TWO_PHASE,
        },
    )
    _log_emo_event(
        logging.INFO,
        "playback_prepare",
        result="created",
        user=current_user_name,
        client_request_id=request_id,
        source_client_id=current_client.get("clientId"),
        broadcast_id=commit_payload["broadcastId"],
        prepare_id=prepare_id,
        protocol_path=PROTOCOL_TWO_PHASE,
    )
    return prepare


def _expire_prepare_later(prepare_id):
    prepare = state.get_prepare(prepare_id)
    if prepare is None:
        return
    delay_ms = max(0, prepare.get("expiresAtMs", 0) - _server_time_ms())
    socketio.sleep(delay_ms / 1000)
    _expire_prepare(prepare_id)


def _expire_prepare(prepare_id, _handoff_lifecycle_locked=False):
    prepare = state.get_prepare(prepare_id)
    if prepare is None or prepare.get("status") != "preparing":
        return None
    now_ms = _server_time_ms()
    if now_ms < prepare.get("expiresAtMs", 0):
        return None
    if _prepare_ready_to_commit(prepare, now_ms=now_ms):
        return _commit_prepare(prepare)
    commit_payload = prepare.get("commitPayload") or {}
    handoff_id = commit_payload.get("handoffId")
    if handoff_id and not _handoff_lifecycle_locked:
        with _locked_handoff_lifecycle(handoff_id):
            return _expire_prepare(
                prepare_id,
                _handoff_lifecycle_locked=True,
            )
    if handoff_id:
        terminal_result = terminateStrictPlaybackHandoff(
            commit_payload.get("playbackContextId"),
            handoff_id,
            commit_payload.get("userName"),
            "timed_out",
            error_code="prepare_timeout",
            error_message="Handoff prepare timed out",
        )
        if terminal_result is None:
            return None
        handoff, transitioned = terminal_result
        state.update_playback_handoff(
            handoff_id,
            status=handoff.get("status"),
            error_code=handoff.get("errorCode"),
            error_message=handoff.get("errorMessage"),
        )
        if not transitioned:
            return None
    timed_out = state.finish_prepare_if_preparing(prepare_id, "timed_out")
    if timed_out is None:
        return None
    if handoff_id:
        target_client = state.get_client(
            commit_payload.get("targetClientId"),
            user_name=commit_payload.get("userName"),
        )
        if _is_strict_playback_context_v2(target_client):
            _run_post_commit_push(
                "playback.handoff.start",
                prepare.get("requestId"),
                lambda: _broadcast_handoff_cancel(
                    handoff,
                    "prepare_timeout",
                ),
            )
            _run_post_commit_push(
                "playback.handoff.start",
                prepare.get("requestId"),
                lambda: _broadcast_handoff_status(
                    handoff,
                ),
            )
        else:
            _send_handoff_release(
                handoff,
                handoff.get("targetClientId"),
                "timed_out",
                request_id=prepare.get("requestId"),
                authority_client_id=handoff.get("sourceClientId"),
                source_client_id=handoff.get("sourceClientId"),
            )
    else:
        _update_handoff_for_prepare(
            timed_out,
            "timed_out",
            error_code="prepare_timeout",
            error_message="Handoff prepare timed out",
        )
    _log_emo_event(
        logging.INFO,
        "playback_prepare",
        result="timed_out",
        action=prepare.get("action"),
        prepare_id=prepare_id,
        timeline_id=prepare.get("timelineId"),
        source_client_id=commit_payload.get("sourceClientId"),
        target_client_id=commit_payload.get("targetClientId"),
        broadcast_id=commit_payload.get("broadcastId"),
    )
    return timed_out


def _update_handoff_for_prepare(
    prepare,
    status,
    error_code=None,
    error_message=None,
    post_commit_action=None,
    post_commit_request_id=None,
):
    commit_payload = prepare.get("commitPayload") or {}
    handoff_id = commit_payload.get("handoffId")
    if not handoff_id:
        return None

    handoff = state.update_playback_handoff(
        handoff_id,
        status=status,
        error_code=error_code,
        error_message=error_message,
    )
    if handoff is None:
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            return None
        handoff = dict(handoff)
        handoff["status"] = status
        if error_code is not None:
            handoff["errorCode"] = error_code
        if error_message is not None:
            handoff["errorMessage"] = error_message
    savePlaybackHandoff(handoff)
    target_client = state.get_client(
        handoff.get("targetClientId") or commit_payload.get("targetClientId"),
        user_name=handoff.get("userName"),
    )
    if _is_strict_playback_context_v2(target_client) and status in {
        "failed",
        "timed_out",
    }:
        if post_commit_action == "playback.ready":
            _store_event_confirmations(
                [_build_handoff_status_message(handoff)]
            )
        push = lambda: _broadcast_handoff_cancel(
            handoff,
            error_code or status,
            include_sid=prepare.get("requestSid"),
        )
        if post_commit_action is None:
            push()
        else:
            _run_post_commit_push(
                post_commit_action,
                post_commit_request_id,
                push,
            )
        return handoff
    release_reason = None
    if status == "timed_out":
        release_reason = "timed_out"
    elif status in ("aborted", "superseded"):
        release_reason = "aborted"
    if release_reason is not None:
        _send_handoff_release(
            handoff,
            handoff.get("targetClientId") or commit_payload.get("targetClientId"),
            release_reason,
            request_id=prepare.get("requestId"),
            authority_client_id=handoff.get("sourceClientId"),
            source_client_id=handoff.get("sourceClientId"),
        )
    return handoff


def _supersede_prepares_for_timeline(timeline_id):
    superseded_prepares = state.supersede_prepares_for_timeline(timeline_id)
    for prepare in superseded_prepares or []:
        _update_handoff_for_prepare(
            prepare,
            "superseded",
            error_code="prepare_superseded",
            error_message="Handoff prepare was superseded",
        )
    return superseded_prepares


def _expire_handoff_complete_later(handoff_id):
    handoff = state.get_playback_handoff(handoff_id)
    if handoff is None:
        return
    expires_at_ms = handoff.get("completeExpiresAtMs")
    if expires_at_ms is None:
        return
    delay_ms = max(0, expires_at_ms - _server_time_ms())
    socketio.sleep(delay_ms / 1000)
    _expire_handoff_complete(handoff_id)


def _expire_handoff_complete(handoff_id, _handoff_lifecycle_locked=False):
    if not _handoff_lifecycle_locked:
        with _locked_handoff_lifecycle(handoff_id):
            return _expire_handoff_complete(
                handoff_id,
                _handoff_lifecycle_locked=True,
            )
    handoff = state.get_playback_handoff(handoff_id) or getPlaybackHandoff(
        handoff_id
    )
    target_client = None if handoff is None else state.get_client(
        handoff.get("targetClientId"),
        user_name=handoff.get("userName"),
    )
    if (
        handoff is not None
        and handoff.get("status") == "ready"
        and not _is_strict_playback_context_v2(target_client)
    ):
        expires_at_ms = handoff.get("completeExpiresAtMs")
        if expires_at_ms is None or _server_time_ms() < expires_at_ms:
            return None
        expired = state.expire_playback_handoff_if_status(
            handoff_id,
            ("ready",),
            "timed_out",
            error_code="complete_timeout",
            error_message="Handoff complete timed out",
            now=_server_time_ms() / 1000,
        )
        if expired is not None:
            savePlaybackHandoff(expired)
            _send_handoff_release(
                expired,
                expired.get("targetClientId"),
                "timed_out",
                request_id=expired.get("requestId"),
                authority_client_id=expired.get("sourceClientId"),
                source_client_id=expired.get("sourceClientId"),
            )
        return expired
    if handoff is None or handoff.get("status") not in (
        "committed",
        "committing",
    ):
        return None
    expires_at_ms = handoff.get("completeExpiresAtMs")
    if expires_at_ms is None or _server_time_ms() < expires_at_ms:
        return None

    terminal_result = terminateStrictPlaybackHandoff(
        handoff.get("playbackContextId"),
        handoff_id,
        handoff.get("userName"),
        "timed_out",
        error_code="commit_timeout",
        error_message="Handoff commit timed out",
    )
    if terminal_result is None:
        return None
    expired, transitioned = terminal_result
    state.update_playback_handoff(
        handoff_id,
        status=expired.get("status"),
        error_code=expired.get("errorCode"),
        error_message=expired.get("errorMessage"),
    )
    if not transitioned:
        return None

    target_client = state.get_client(
        expired.get("targetClientId"),
        user_name=expired.get("userName"),
    )
    if _is_strict_playback_context_v2(target_client):
        _run_post_commit_push(
            "playback.handoff.complete",
            expired.get("requestId"),
            lambda: _broadcast_handoff_cancel(
                expired,
                "commit_timeout",
            ),
        )
        _run_post_commit_push(
            "playback.handoff.complete",
            expired.get("requestId"),
            lambda: _broadcast_handoff_status(
                expired,
            ),
        )
    else:
        _send_handoff_release(
            expired,
            expired.get("targetClientId"),
            "timed_out",
            request_id=expired.get("requestId"),
            authority_client_id=expired.get("sourceClientId"),
            source_client_id=expired.get("sourceClientId"),
        )
    return expired


def _commit_prepare(
    prepare,
    post_commit_request_id=None,
    _handoff_lifecycle_locked=False,
):
    if prepare.get("status") != "preparing":
        return None
    if not _prepare_ready_to_commit(prepare):
        return None
    commit_payload = prepare.get("commitPayload") or {}
    action = prepare.get("action")
    if action not in (
        "broadcast.start",
        "broadcast.playItem",
        "broadcast.play",
        "player.play",
        "queue.playItem",
        "playback.handoff.start",
    ):
        return None

    handoff_target = (
        state.get_client(
            commit_payload.get("targetClientId"),
            user_name=commit_payload.get("userName"),
        )
        if action == "playback.handoff.start"
        else None
    )
    if action == "playback.handoff.start" and _is_strict_playback_context_v2(
        handoff_target
    ):
        handoff_id = commit_payload.get("handoffId")
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            return None
        if not _handoff_lifecycle_locked:
            with _locked_handoff_lifecycle(handoff_id):
                current_prepare = state.get_prepare(prepare.get("prepareId"))
                if current_prepare is None:
                    return None
                return _commit_prepare(
                    current_prepare,
                    post_commit_request_id=post_commit_request_id,
                    _handoff_lifecycle_locked=True,
                )
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            return None
        try:
            _source_generation, target_generation = (
                _require_current_handoff_generations(handoff)
            )
        except PlaybackAuthorityOfflineError:
            terminateStrictPlaybackHandoff(
                handoff.get("playbackContextId"),
                handoff_id,
                handoff.get("userName"),
                "failed",
                error_code="target_disconnected",
                error_message="Handoff physical generation changed before commit",
            )
            return None
        server_time_ms = _server_time_ms()
        effective_at_server_ms = (
            server_time_ms + _commit_lead_ms(PROTOCOL_TWO_PHASE)
        )
        complete_expires_at_ms = (
            effective_at_server_ms + HANDOFF_COMPLETE_TIMEOUT_MS
        )
        terminal_result = commitStrictPlaybackHandoff(
            commit_payload.get("playbackContextId"),
            commit_payload.get("handoffId"),
            commit_payload.get("userName"),
            complete_expires_at_ms,
            effective_at_server_ms,
            getTrackDurationMs(
                (handoff.get("snapshot") or {}).get("trackId")
            ),
        )
        if terminal_result is None:
            return None
        handoff, transitioned = terminal_result
        if not transitioned:
            return None
        if handoff.get("status") == "failed":
            failed_prepare = state.finish_prepare_if_preparing(
                prepare["prepareId"],
                "failed",
            )
            state.update_playback_handoff(
                commit_payload["handoffId"],
                status="failed",
                error_code=handoff.get("errorCode") or "source_changed",
                error_message=handoff.get("errorMessage"),
            )
            _run_post_commit_push(
                "playback.ready",
                post_commit_request_id,
                lambda: _broadcast_handoff_cancel(
                    handoff,
                    handoff.get("errorCode") or "source_changed",
                ),
            )
            return failed_prepare or handoff
        claimed_prepare = state.finish_prepare_if_preparing(
            prepare["prepareId"],
            "committing",
        )
        if claimed_prepare is None:
            return None
        target_client = state.get_client(
            target_generation["clientId"],
            user_name=handoff.get("userName"),
        )
        if (
            target_client is None
            or _device_session_id(target_client)
            != target_generation["deviceSessionId"]
        ):
            terminal = terminateStrictPlaybackHandoff(
                commit_payload.get("playbackContextId"),
                commit_payload.get("handoffId"),
                commit_payload.get("userName"),
                "failed",
                error_code="target_disconnected",
                error_message="Handoff target changed before commit",
            )
            failed = handoff if terminal is None else terminal[0]
            state.update_playback_handoff(
                commit_payload["handoffId"],
                status="failed",
                error_code="target_disconnected",
                error_message="Handoff target changed before commit",
            )
            state.finish_prepare(prepare["prepareId"], "failed")
            return failed
        handoff = state.update_playback_handoff(
            commit_payload["handoffId"],
            status="committing",
            complete_expires_at_ms=complete_expires_at_ms,
            snapshot=handoff.get("snapshot") or {},
        ) or handoff
        if _is_strict_playback_context_v2(target_client):
            try:
                enqueued = _send_strict_handoff_commit(
                    handoff,
                    commit_payload["playbackContextId"],
                    commit_payload["handoffId"],
                    commit_payload.get("sourceClientId"),
                    handoff["controlVersion"],
                    server_time_ms,
                    effective_at_server_ms,
                    (handoff.get("snapshot") or {}).get("positionMs", 0),
                    (handoff.get("snapshot") or {}).get(
                        "playbackRate",
                        1.0,
                    ),
                )
                if not enqueued:
                    raise RuntimeError(
                        "Handoff commit could not be enqueued"
                    )
                marked = markStrictPlaybackHandoffCommitEnqueued(
                    commit_payload["playbackContextId"],
                    commit_payload["handoffId"],
                    commit_payload["userName"],
                )
                if marked is None:
                    raise RuntimeError("Playback handoff disappeared")
                handoff, _marked = marked
            except Exception as exc:
                terminal = terminateStrictPlaybackHandoff(
                    commit_payload["playbackContextId"],
                    commit_payload["handoffId"],
                    commit_payload["userName"],
                    "failed",
                    error_code="commit_failed",
                    error_message="Handoff commit could not be enqueued",
                )
                failed = handoff if terminal is None else terminal[0]
                state.update_playback_handoff(
                    commit_payload["handoffId"],
                    status="failed",
                    error_code="commit_failed",
                    error_message="Handoff commit could not be enqueued",
                )
                state.finish_prepare(prepare["prepareId"], "failed")
                logger.error(
                    "Strict handoff commit enqueue failed for %s: %s",
                    commit_payload["handoffId"],
                    type(exc).__name__,
                )
                _run_post_commit_push(
                    "playback.ready",
                    post_commit_request_id,
                    lambda: _send_handoff_cancel_to_target(
                        failed,
                        "commit_failed",
                    ),
                )
                return failed
        else:
            _send_target_player_play(
                commit_payload["targetClientId"],
                commit_payload.get("sourceClientId"),
                prepare.get("requestId"),
                _device_session_id(target_client),
                effective_at_server_ms,
                commit_payload["controlVersion"],
                extra_payload={
                    "playbackContextId": commit_payload["playbackContextId"],
                    "deviceSessionId": _device_session_id(target_client),
                    "handoffId": commit_payload["handoffId"],
                    "trackId": commit_payload.get("trackId"),
                    "positionMs": commit_payload.get("positionMs", 0),
                    "state": "playing",
                    "completeExpiresAtServerMs": complete_expires_at_ms,
                },
                user_name=commit_payload.get("userName"),
            )
        state.finish_prepare(prepare["prepareId"], "committed")
        handoff = state.update_playback_handoff(
            commit_payload["handoffId"],
            status="committed",
            complete_expires_at_ms=complete_expires_at_ms,
            snapshot=handoff.get("snapshot") or {},
        ) or handoff
        if post_commit_request_id is not None:
            _store_event_confirmations(
                [_build_handoff_status_message(handoff)]
            )
        socketio.start_background_task(
            _expire_handoff_complete_later,
            commit_payload["handoffId"],
        )
        return handoff

    claimed_prepare = state.finish_prepare_if_preparing(
        prepare["prepareId"],
        "committed",
    )
    if claimed_prepare is None:
        return None
    prepare = claimed_prepare
    commit_payload = prepare.get("commitPayload") or {}
    server_time_ms = _server_time_ms()
    effective_at_server_ms = (
        server_time_ms + _commit_lead_ms(PROTOCOL_TWO_PHASE)
    )

    if action == "broadcast.start":
        broadcast = state.create_broadcast(
            commit_payload["broadcastId"],
            commit_payload["userName"],
            commit_payload["ownerClientId"],
            commit_payload["participants"],
            commit_payload["queueSongIds"],
            commit_payload.get("currentIndex", 0),
            commit_payload.get("positionMs", 0),
            commit_payload.get("stateName", "playing"),
            commit_payload.get("controlPolicy"),
            commit_payload.get("updatedByClientId"),
            effective_at_server_ms=effective_at_server_ms,
            playback_context_id=commit_payload.get("playbackContextId"),
        )
        _sync_broadcast_playback_context(broadcast)
        for participant_id in broadcast.get("participants") or []:
            participant = state.get_client(
                participant_id,
                user_name=commit_payload.get("userName"),
            )
            if participant is None:
                continue
            state.update_broadcast_participant_state(
                broadcast["broadcastId"],
                participant_id,
                participant.get("sessionId"),
                {
                    "state": broadcast.get("state"),
                    "trackId": broadcast.get("trackId"),
                    "positionMs": broadcast.get("positionMs", 0),
                },
                online=True,
            )
        _broadcast_to_participants(
            broadcast,
            "broadcast.start",
            "command",
            commit_payload.get("sourceClientId"),
            request_id=prepare.get("requestId"),
            extra_payload={
                "autoPlay": commit_payload.get("autoPlay", True),
                "protocolPath": PROTOCOL_TWO_PHASE,
            },
        )
    elif action == "broadcast.playItem":
        broadcast = _update_active_broadcast_state(
            commit_payload["broadcastId"],
            commit_payload["updatedByClientId"],
            current_index=commit_payload["queueIndex"],
            position_ms=commit_payload.get("positionMs", 0),
            state_name="playing",
            expected_version=commit_payload.get("expectedVersion"),
            effective_at_server_ms=effective_at_server_ms,
            supersede_pending=False,
        )
        _broadcast_to_participants(
            broadcast,
            "broadcast.playItem",
            "command",
            commit_payload.get("sourceClientId"),
            request_id=prepare.get("requestId"),
            extra_payload={
                "queueIndex": commit_payload["queueIndex"],
                "protocolPath": PROTOCOL_TWO_PHASE,
            },
        )
    elif action == "broadcast.play":
        broadcast = _update_active_broadcast_state(
            commit_payload["broadcastId"],
            commit_payload["updatedByClientId"],
            state_name="playing",
            expected_version=commit_payload.get("expectedVersion"),
            effective_at_server_ms=effective_at_server_ms,
            supersede_pending=False,
        )
        _broadcast_to_participants(
            broadcast,
            "broadcast.play",
            "command",
            commit_payload.get("sourceClientId"),
            request_id=prepare.get("requestId"),
            extra_payload={"protocolPath": PROTOCOL_TWO_PHASE},
        )
    elif action in ("player.play", "queue.playItem"):
        playback_state = state.update_playback_control(
            commit_payload["sessionId"],
            commit_payload["targetClientId"],
            state_name="playing",
            track_id=commit_payload.get("trackId"),
            position_ms=commit_payload.get("positionMs", 0),
            queue_song_ids=commit_payload.get("queueSongIds"),
            current_index=commit_payload.get("currentIndex"),
            updated_by_client_id=commit_payload.get("sourceClientId"),
            effective_at_server_ms=effective_at_server_ms,
            control_version=commit_payload.get("controlVersion"),
        )
        _save_playback_state_snapshot(
            commit_payload.get("userName"),
            playback_state,
        )
        _broadcast_playback_state(
            commit_payload["userName"],
            commit_payload["sessionId"],
        )
        _send_target_player_play(
            commit_payload["targetClientId"],
            commit_payload.get("sourceClientId"),
            prepare.get("requestId"),
            commit_payload["sessionId"],
            effective_at_server_ms,
            playback_state["controlVersion"],
            user_name=commit_payload.get("userName"),
        )
        return playback_state
    elif action == "playback.handoff.start":
        target_client = state.get_client(
            commit_payload["targetClientId"],
            user_name=commit_payload.get("userName"),
        )
        target_device_session_id = _device_session_id(target_client)
        complete_expires_at_ms = (
            effective_at_server_ms + HANDOFF_COMPLETE_TIMEOUT_MS
        )
        handoff = state.update_playback_handoff(
            commit_payload["handoffId"],
            status="ready",
            complete_expires_at_ms=complete_expires_at_ms,
        )
        if handoff is not None:
            savePlaybackHandoff(handoff)
            socketio.start_background_task(
                _expire_handoff_complete_later,
                commit_payload["handoffId"],
            )
        _send_target_player_play(
            commit_payload["targetClientId"],
            commit_payload.get("sourceClientId"),
            prepare.get("requestId"),
            target_device_session_id,
            effective_at_server_ms,
            commit_payload["controlVersion"],
            extra_payload={
                "playbackContextId": commit_payload["playbackContextId"],
                "deviceSessionId": target_device_session_id,
                "handoffId": commit_payload["handoffId"],
                "trackId": commit_payload.get("trackId"),
                "positionMs": commit_payload.get("positionMs", 0),
                "state": "playing",
                "completeExpiresAtServerMs": complete_expires_at_ms,
            },
            user_name=commit_payload.get("userName"),
        )
        return handoff
    else:
        return None

    request_sid = prepare.get("requestSid")
    if request_sid:
        _emit_message(
            _build_message(
                "state",
                "broadcast.status",
                _build_broadcast_status_payload(broadcast),
                requestId=prepare.get("requestId"),
            ),
            request_sid,
        )
    return broadcast


def _resolve_control_queue(target_client_id, payload):
    session_id = payload.get("sessionId")
    queue_client_id = payload.get("clientId")
    if queue_client_id:
        queue_state = state.get_local_queue(session_id, queue_client_id)
    else:
        queue_state = state.get_queue(session_id)
    if queue_state is None:
        return None
    return queue_state


def _source_timeline_id(session_id, client_id):
    return f"session:{session_id}:client:{client_id}"


def _current_source_control_version(session_id, target_client_id):
    playback_state = state.get_playback_state(session_id, target_client_id) or {}
    current_control_version = playback_state.get("controlVersion", 0)
    queue_state = state.get_local_queue(session_id, target_client_id) or state.get_queue(session_id)
    if queue_state is not None:
        current_control_version = max(
            current_control_version,
            queue_state.get("controlVersion", 0),
        )
    return current_control_version


def _validate_source_base_control_version(
    session_id,
    target_client_id,
    payload,
    current_control_version=None,
):
    base_control_version = _get_optional_source_base_control_version(payload)
    if base_control_version is None:
        return
    if current_control_version is None:
        current_control_version = _current_source_control_version(
            session_id,
            target_client_id,
        )
    if base_control_version != current_control_version:
        raise ControlConflictError(
            "Playback control version conflict",
            current_control_version=current_control_version,
        )


def _build_source_control_commit_payload(
    current_user_name,
    current_client,
    target_client_id,
    target_client,
    action,
    payload,
):
    session_id = payload.get("sessionId") or target_client.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError(f"{action} requires a non-empty sessionId")

    playback_state = state.get_playback_state(session_id, target_client_id) or {}
    queue_state = None
    queue_song_ids = playback_state.get("queueSongIds") or []
    current_index = playback_state.get("currentIndex", 0)
    track_id = playback_state.get("trackId")
    position_ms = payload.get("positionMs", playback_state.get("positionMs", 0))

    if action in ("queue.playItem", "player.next", "player.prev"):
        queue_state = _resolve_control_queue(target_client_id, payload)
        if queue_state is None and action in ("player.next", "player.prev"):
            queue_state = state.get_local_queue(session_id, target_client_id) or state.get_queue(session_id)
        if queue_state is None:
            return None
        queue_song_ids = list(queue_state.get("queueSongIds") or [])
        if action == "player.next":
            queue_index = queue_state.get("currentIndex", 0) + 1
        elif action == "player.prev":
            queue_index = max(0, queue_state.get("currentIndex", 0) - 1)
        else:
            queue_index = payload.get("queueIndex")
        if queue_index >= len(queue_song_ids):
            raise ValueError(f"{action} queueIndex is out of bounds")
        current_index = queue_index
        track_id = queue_song_ids[current_index]
        position_ms = payload.get("positionMs", 0)
    else:
        queue_state = state.get_local_queue(session_id, target_client_id) or state.get_queue(session_id)
        if queue_state is not None:
            queue_song_ids = list(queue_state.get("queueSongIds") or [])
            current_index = queue_state.get("currentIndex", current_index)
            if not track_id and queue_song_ids and 0 <= current_index < len(queue_song_ids):
                track_id = queue_song_ids[current_index]

    if not track_id:
        return None

    timeline_id = f"session:{session_id}:client:{target_client_id}"
    current_control_version = playback_state.get("controlVersion", 0)
    if queue_state is not None:
        current_control_version = max(
            current_control_version,
            queue_state.get("controlVersion", 0),
        )
    _validate_source_base_control_version(
        session_id,
        target_client_id,
        payload,
        current_control_version=current_control_version,
    )
    control_version = current_control_version + 1
    return {
        "userName": current_user_name,
        "action": "queue.playItem" if action in ("player.next", "player.prev") else action,
        "sessionId": session_id,
        "targetClientId": target_client_id,
        "sourceClientId": current_client.get("clientId"),
        "timelineId": timeline_id,
        "queueSongIds": list(queue_song_ids or []),
        "currentIndex": current_index,
        "trackId": track_id,
        "positionMs": position_ms,
        "controlVersion": control_version,
    }


def _build_seek_media_change_commit_payload(
    current_user_name,
    current_client,
    target_client_id,
    target_client,
    payload,
):
    session_id = payload.get("sessionId") or target_client.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("player.seek requires a non-empty sessionId")

    position_ms = payload.get("positionMs")
    if not _is_non_negative_int(position_ms):
        raise ValueError("player.seek positionMs must be a non-negative integer")

    playback_state = state.get_playback_state(session_id, target_client_id) or {}
    queue_state = state.get_local_queue(session_id, target_client_id) or state.get_queue(session_id)
    queue_song_ids = list(
        (queue_state or {}).get("queueSongIds")
        or playback_state.get("queueSongIds")
        or []
    )
    current_index = playback_state.get("currentIndex", 0)
    requested_index = payload.get("queueIndex", payload.get("currentIndex"))
    requested_track_id = payload.get("trackId")

    if requested_index is not None:
        if not _is_int(requested_index) or requested_index < 0:
            raise ValueError("player.seek queueIndex must be a non-negative integer")
        if requested_index >= len(queue_song_ids):
            raise ValueError("player.seek queueIndex is out of bounds")
        current_index = requested_index
        requested_track_id = queue_song_ids[current_index]
    elif isinstance(requested_track_id, str) and requested_track_id:
        if queue_song_ids and requested_track_id in queue_song_ids:
            current_index = queue_song_ids.index(requested_track_id)
    else:
        return None

    if requested_track_id == playback_state.get("trackId"):
        return None

    current_control_version = playback_state.get("controlVersion", 0)
    if queue_state is not None:
        current_control_version = max(
            current_control_version,
            queue_state.get("controlVersion", 0),
        )
    _validate_source_base_control_version(
        session_id,
        target_client_id,
        payload,
        current_control_version=current_control_version,
    )

    return {
        "userName": current_user_name,
        "action": "queue.playItem",
        "sessionId": session_id,
        "targetClientId": target_client_id,
        "sourceClientId": current_client.get("clientId"),
        "timelineId": f"session:{session_id}:client:{target_client_id}",
        "queueSongIds": queue_song_ids,
        "currentIndex": current_index,
        "trackId": requested_track_id,
        "positionMs": position_ms,
        "controlVersion": current_control_version + 1,
    }


def _source_prepare_target_client_ids(source_client_id, user_name):
    target_client_ids = [source_client_id]
    for relationship in state.list_followers_for_source(source_client_id):
        follower_client_id = relationship.get("followerClientId")
        if not follower_client_id or follower_client_id in target_client_ids:
            continue
        follower_client = state.get_client(
            follower_client_id,
            user_name=user_name,
        )
        if follower_client is None or not _has_role(follower_client, "player"):
            continue
        if not (
            _client_supports(follower_client, CAPABILITY_EFFECTIVE_AT)
            and _client_supports(follower_client, CAPABILITY_PLAYBACK_PREPARE)
        ):
            continue
        target_client_ids.append(follower_client_id)
    return target_client_ids


def _create_source_prepare(current_user_name, current_client, target_client_id, request_id, commit_payload):
    prepare_id = _new_prepare_id()
    now_ms = _server_time_ms()
    target_client_ids = _source_prepare_target_client_ids(
        target_client_id,
        current_user_name,
    )
    prepare = state.create_prepare(
        prepare_id,
        commit_payload["action"],
        commit_payload["timelineId"],
        target_client_ids,
        [target_client_id],
        commit_payload["controlVersion"],
        commit_payload,
        now_ms,
        now_ms + PREPARE_TIMEOUT_MS,
        request_sid=request.sid,
        request_id=request_id,
    )
    _send_playback_prepare(
        prepare,
        {
            "prepareId": prepare_id,
            "sourceClientId": target_client_id,
            "timelineId": commit_payload["timelineId"],
            "queueSongIds": list(commit_payload.get("queueSongIds") or []),
            "currentIndex": commit_payload.get("currentIndex", 0),
            "trackId": commit_payload.get("trackId"),
            "positionMs": commit_payload.get("positionMs", 0),
            "controlVersion": commit_payload["controlVersion"],
            "state": "playing",
        },
    )
    socketio.start_background_task(_expire_prepare_later, prepare_id)
    _send_ack(
        request_id,
        {
            "preparing": True,
            "prepareId": prepare_id,
            "targetClientId": target_client_id,
            "targetClientIds": target_client_ids,
            "protocolPath": PROTOCOL_TWO_PHASE,
        },
    )
    _log_emo_event(
        logging.INFO,
        "playback_prepare",
        result="created",
        user=current_user_name,
        client_request_id=request_id,
        source_client_id=current_client.get("clientId"),
        target_client_id=target_client_id,
        prepare_id=prepare_id,
        protocol_path=PROTOCOL_TWO_PHASE,
    )
    return prepare


def _strict_v2_control_capability(action):
    return {
        "player.pause": CAPABILITY_CAN_PAUSE,
        "player.seek": CAPABILITY_CAN_SEEK,
    }.get(action, CAPABILITY_CAN_PLAY)


def _validate_strict_v2_control_generations(
    current_user_name,
    action,
    current_context,
    requester_generation,
    authority_generation,
):
    if (
        current_context.get("authorityClientId")
        != authority_generation["clientId"]
        or current_context.get("authorityDeviceSessionId")
        != authority_generation["deviceSessionId"]
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority binding changed"
        )

    if not state.matches_current_physical_generation(
        requester_generation["userName"],
        requester_generation["clientId"],
        requester_generation["deviceSessionId"],
        requester_generation["sid"],
        requester_generation["connectionNonce"],
        requester_generation["connectionEpoch"],
    ):
        raise PermissionError("Requester physical generation changed")
    requester_client = state.get_client(
        requester_generation["clientId"],
        user_name=current_user_name,
    )
    if requester_client is None or not _has_role(requester_client, "controller"):
        raise PermissionError("Playback control requires the controller role")

    if not state.matches_current_physical_generation(
        authority_generation["userName"],
        authority_generation["clientId"],
        authority_generation["deviceSessionId"],
        authority_generation["sid"],
        authority_generation["connectionNonce"],
        authority_generation["connectionEpoch"],
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority physical generation changed"
        )
    authority_sid = authority_generation["sid"]
    if not socketio.server.manager.is_connected(
        authority_sid,
        namespace="/emo",
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority socket is unavailable"
        )
    authority_client = state.get_client(
        authority_generation["clientId"],
        user_name=current_user_name,
    )
    if authority_client is None:
        raise PlaybackAuthorityOfflineError(
            "Playback context authority is offline"
        )
    if not _has_role(authority_client, "player"):
        raise PermissionError("Playback context authority is not a player")
    required_capability = _strict_v2_control_capability(action)
    if not _client_supports(authority_client, required_capability):
        raise CapabilityRequiredError(
            "Playback authority lacks %s" % required_capability
        )
    return requester_client, authority_client


def _strict_control_command_payload(transaction):
    accepted_target = transaction.get("acceptedTarget")
    if not isinstance(accepted_target, dict):
        raise RuntimeError("Control transaction accepted target is unavailable")
    action = transaction["action"]
    payload = {
        "playbackContextId": transaction["playbackContextId"],
        "controlVersion": transaction["commandControlVersion"],
        "sourceClientId": transaction["requestingClientId"],
        "executionTimeoutMs": transaction["executionTimeoutMs"],
    }
    dependency = transaction.get("dependsOnControlVersion")
    if dependency is not None:
        payload["dependsOnControlVersion"] = dependency
    effective_at_server_ms = transaction.get("effectiveAtServerMs")
    if effective_at_server_ms is not None:
        server_time_ms = accepted_target.get("serverTimeMs")
        if type(server_time_ms) is not int or server_time_ms < 0:
            raise RuntimeError(
                "Effective-at control transaction server time is unavailable"
            )
        payload["effectiveAtServerMs"] = effective_at_server_ms
        payload["serverTimeMs"] = server_time_ms

    if action == "queue.playItem":
        queue_song_ids = accepted_target.get("queueSongIds")
        if (
            not isinstance(queue_song_ids, list)
            or not queue_song_ids
            or not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids)
        ):
            raise RuntimeError(
                "queue.playItem accepted queue snapshot is unavailable"
            )
        payload.update(
            {
                "queueSongIds": list(queue_song_ids),
                "queueIndex": accepted_target["queueIndex"],
                "queueRevision": accepted_target["queueRevision"],
            }
        )
    elif action == "player.seek" or (
        action in {"player.play", "player.pause"} and "positionMs" in accepted_target
    ):
        payload["positionMs"] = accepted_target["positionMs"]
    return payload


def _current_routed_control_generation(transaction):
    try:
        generation = state.get_current_physical_generation(
            transaction["userName"],
            transaction["authorityClientId"],
            transaction["authorityDeviceSessionId"],
        )
    except (KeyError, ValueError):
        return None
    if generation is None or (
        generation.get("connectionNonce")
        != transaction.get("routedConnectionNonce")
        or generation.get("connectionEpoch")
        != transaction.get("routedConnectionEpoch")
    ):
        return None
    if not socketio.server.manager.is_connected(
        generation["sid"],
        namespace="/emo",
    ):
        return None
    authority_client = state.get_client(
        transaction["authorityClientId"],
        user_name=transaction["userName"],
    )
    if (
        authority_client is None
        or not _has_role(authority_client, "player")
        or not _client_supports(
            authority_client,
            _strict_v2_control_capability(transaction["action"]),
        )
    ):
        return None
    return generation


def _settle_strict_control_execution_unknown(
    playback_context_id,
    control_transaction,
    updated_context,
    authority_client_id,
):
    with _ordinary_control_dispatch_barrier(playback_context_id):
        persisted_transaction = getPlaybackControlTransaction(
            playback_context_id,
            control_transaction["epoch"],
            control_transaction["commandControlVersion"],
        )
        terminal_at_ms = _server_time_ms()
        execution_eligible_at_ms = (
            (persisted_transaction or control_transaction).get(
                "executionEligibleAtMs"
            )
        )
        if execution_eligible_at_ms is not None:
            terminal_at_ms = max(terminal_at_ms, execution_eligible_at_ms)
        applied_control_version = (
            persisted_transaction.get("appliedControlVersion")
            if persisted_transaction is not None
            and persisted_transaction.get("status") != "pending"
            else _last_applied_control_version(
                updated_context,
                authority_client_id,
            )
        )
        settlement = settlePlaybackControlTransaction(
            playback_context_id,
            control_transaction["epoch"],
            control_transaction["commandControlVersion"],
            "failed",
            terminal_at_ms,
            error_code="execution_unknown",
            applied_control_version=applied_control_version,
        )
    if settlement.transaction is not None:
        settlement_context = (
            updated_context
            if settlement.mutated
            else getPlaybackContextState(playback_context_id)
        )
        if settlement_context is not None:
            _broadcast_control_settled(
                settlement.transaction,
                settlement_context,
            )
    if settlement.mutated:
        for dependent in settlement.dependency_settlements:
            _cancel_control_watchdog(
                dependent["playbackContextId"],
                dependent["epoch"],
                dependent["commandControlVersion"],
            )
            _broadcast_control_settled(dependent, updated_context)
    return settlement


def _activate_execution_eligible_control_transaction(
    transaction,
    playback_context,
):
    persisted = getPlaybackControlTransaction(
        transaction["playbackContextId"],
        transaction["epoch"],
        transaction["commandControlVersion"],
    )
    if persisted is None or persisted.get("status") != "pending":
        return False
    if (
        persisted.get("executionEligibleAtMs") is None
        or persisted.get("watchdogDeadlineAtMs") is None
    ):
        logger.error(
            "Eligible control transaction is missing its execution lease "
            "context=%s version=%s",
            persisted["playbackContextId"],
            persisted["commandControlVersion"],
        )
        try:
            _settle_strict_control_execution_unknown(
                persisted["playbackContextId"],
                persisted,
                playback_context,
                persisted["authorityClientId"],
            )
        except Exception:
            logger.exception(
                "Unable to settle incomplete eligible control transaction"
            )
        return False

    authority_generation = _current_routed_control_generation(persisted)
    if authority_generation is None:
        try:
            _settle_strict_control_execution_unknown(
                persisted["playbackContextId"],
                persisted,
                playback_context,
                persisted["authorityClientId"],
            )
        except Exception:
            logger.exception(
                "Unable to settle unroutable eligible control transaction"
            )
        return False

    try:
        _start_control_watchdog(persisted)
    except Exception:
        try:
            _settle_strict_control_execution_unknown(
                persisted["playbackContextId"],
                persisted,
                playback_context,
                persisted["authorityClientId"],
            )
        except Exception:
            logger.exception(
                "Unable to settle eligible control watchdog failure"
            )
        logger.exception(
            "Failed to schedule dependency-eligible control watchdog "
            "context=%s version=%s",
            persisted["playbackContextId"],
            persisted["commandControlVersion"],
        )
        return False
    return True


def _handle_strict_v2_context_control(
    current_user_name,
    current_client,
    action,
    payload,
    request_id,
):
    playback_context_id = payload["playbackContextId"]
    context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    _ensure_playback_context_active(context)
    if not _has_role(current_client, "controller"):
        raise PermissionError("Player control requires the controller role")
    _ensure_not_follow_source_context_control(
        current_client,
        playback_context_id,
        action,
    )

    request_sid = request.sid
    if current_client is None:
        raise PermissionError("Register the requester device before control")
    requester_client_id = current_client.get("clientId")
    requester_device_session_id = current_client.get("deviceSessionId")
    authority_client_id = context.get("authorityClientId")
    authority_device_session_id = context.get("authorityDeviceSessionId")
    lifecycle_keys = tuple(
        sorted(
            set(
                key
                for key in (
                    _physical_generation_key(
                        current_user_name,
                        requester_client_id,
                    ),
                    _physical_generation_key(
                        current_user_name,
                        authority_client_id,
                    ),
                )
                if key is not None
            )
        )
    )
    with strictPhysicalGenerationLockSet(lifecycle_keys):
        requester_generation = state.get_current_physical_generation(
            current_user_name,
            requester_client_id,
            requester_device_session_id,
            expected_sid=request_sid,
        )
        if requester_generation is None:
            raise PermissionError("Requester physical generation is unavailable")

        authority_generation = state.get_current_physical_generation(
            current_user_name,
            authority_client_id,
            authority_device_session_id,
        )
        if authority_generation is None:
            raise PlaybackAuthorityOfflineError(
                "Playback context authority is offline"
            )
        _validate_strict_v2_control_generations(
            current_user_name,
            action,
            context,
            requester_generation,
            authority_generation,
        )
        authority_sid = authority_generation["sid"]

        requested_index = None
        position_ms = payload.get("positionMs")
        if action == "queue.playItem":
            requested_index = payload["queueIndex"]
            position_ms = 0
        elif action == "player.next":
            position_ms = 0
        elif action == "player.prev":
            position_ms = 0

        dispatch_barrier = _ordinary_control_dispatch_barrier(
            playback_context_id
        )
        dispatch_barrier.acquire()
        reserved = False
        try:
            reserved = strict_v2_safety.reserve_emit(authority_sid)
            if not reserved:
                raise PlaybackAuthorityOfflineError(
                    "Playback context authority send buffer is unavailable"
                )
            accepted_at_ms = _server_time_ms()
            execution_timeout_ms = _get_control_execution_timeout_ms()
            updated_context = mutateStrictPlaybackContextControl(
                playback_context_id,
                current_user_name,
                current_client.get("clientId"),
                action,
                payload["baseControlVersion"],
                base_queue_revision=payload.get("baseQueueRevision"),
                replacement_queue=payload.get("queueSongIds"),
                position_ms=position_ms,
                current_index=requested_index,
                requesting_client_id=requester_generation["clientId"],
                requesting_device_session_id=requester_generation[
                    "deviceSessionId"
                ],
                requesting_connection_nonce=requester_generation[
                    "connectionNonce"
                ],
                requesting_connection_epoch=requester_generation[
                    "connectionEpoch"
                ],
                authority_client_id=authority_client_id,
                authority_device_session_id=authority_generation[
                    "deviceSessionId"
                ],
                routed_connection_nonce=authority_generation["connectionNonce"],
                routed_connection_epoch=authority_generation["connectionEpoch"],
                accepted_at_ms=accepted_at_ms,
                execution_timeout_ms=execution_timeout_ms,
                effective_at_server_ms=None,
                pre_mutation_validator=lambda current: (
                    _validate_strict_v2_control_generations(
                        current_user_name,
                        action,
                        current,
                        requester_generation,
                        authority_generation,
                    )
                ),
                deterministic_dependency_admission=True,
            )
            if updated_context is None:
                raise LookupError("Playback context not found")
            control_transaction = updated_context.pop("_controlTransaction")
            state.restore_playback_context(playback_context_id, updated_context)

            if not state.matches_current_physical_generation(
                authority_generation["userName"],
                authority_generation["clientId"],
                authority_generation["deviceSessionId"],
                authority_generation["sid"],
                authority_generation["connectionNonce"],
                authority_generation["connectionEpoch"],
            ) or not socketio.server.manager.is_connected(
                authority_generation["sid"],
                namespace="/emo",
            ):
                try:
                    _settle_strict_control_execution_unknown(
                        playback_context_id,
                        control_transaction,
                        updated_context,
                        authority_client_id,
                    )
                except Exception:
                    logger.exception(
                        "Unable to persist authority recheck execution_unknown"
                    )
                raise PlaybackAuthorityOfflineError(
                    "Playback context authority changed before dispatch"
                )

            try:
                _emit_message(
                    _build_message(
                        "command",
                        action,
                        _strict_control_command_payload(control_transaction),
                    ),
                    authority_sid,
                    emit_reserved=True,
                )
            except Exception:
                try:
                    _settle_strict_control_execution_unknown(
                        playback_context_id,
                        control_transaction,
                        updated_context,
                        authority_client_id,
                    )
                except Exception:
                    logger.exception(
                        "Unable to persist emit failure execution_unknown"
                    )
                raise
            if control_transaction.get("dependsOnControlVersion") is None:
                try:
                    execution_eligible_at_ms = _server_time_ms()
                    eligible_transaction, _eligible_changed = (
                        markPlaybackControlTransactionExecutionEligible(
                            playback_context_id,
                            control_transaction["epoch"],
                            control_transaction["commandControlVersion"],
                            execution_eligible_at_ms,
                        )
                    )
                    if (
                        eligible_transaction is None
                        or eligible_transaction.get("executionEligibleAtMs") is None
                        or eligible_transaction.get("watchdogDeadlineAtMs") is None
                    ):
                        raise RuntimeError(
                            "Execution eligibility did not return a complete transaction"
                        )
                    _start_control_watchdog(eligible_transaction)
                except Exception:
                    try:
                        _settle_strict_control_execution_unknown(
                            playback_context_id,
                            control_transaction,
                            updated_context,
                            authority_client_id,
                        )
                    except Exception:
                        logger.exception(
                            "Unable to persist eligibility failure execution_unknown"
                        )
                    raise
            elif (
                control_transaction.get("executionEligibleAtMs") is not None
                or control_transaction.get("watchdogDeadlineAtMs") is not None
            ):
                raise RuntimeError(
                    "Dependent control transaction became eligible before its dependency"
                )
        finally:
            try:
                if reserved:
                    strict_v2_safety.release_emit(authority_sid)
            finally:
                dispatch_barrier.release()
        # Keep the stable requester/authority generation lease through the
        # correlated ACK so replacement cannot disconnect the requester
        # between dispatch completion and response delivery.
        _send_ack(request_id)
    if action == "queue.playItem" and "queueSongIds" not in payload:
        _run_post_commit_push(
            action,
            request_id,
            lambda: _broadcast_context_queue_v2(
                current_user_name,
                playback_context_id,
            ),
        )
    _run_post_commit_push(
        action,
        request_id,
        lambda: _broadcast_playback_context_state_v2(
            current_user_name,
            playback_context_id,
        ),
    )
    return True


def _handle_v2_context_control(current_user_name, current_client, action, payload, request_id):
    strict_v2 = _is_strict_playback_context_v2(current_client)
    if strict_v2:
        return _handle_strict_v2_context_control(
            current_user_name,
            current_client,
            action,
            payload,
            request_id,
        )
    playback_context_id = _resolve_v2_playback_context_id(
        payload,
        strict_v2=strict_v2,
    )
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError(f"{action} requires a non-empty playbackContextId")

    context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    _ensure_not_follow_source_context_control(
        current_client,
        playback_context_id,
        action,
    )

    current_control_version = context.get("controlVersion", 0)
    base_control_version = _get_optional_source_base_control_version(payload)
    if (
        base_control_version is not None
        and base_control_version != current_control_version
    ):
        raise ControlConflictError(
            "Playback control version conflict",
            current_control_version=current_control_version,
        )

    authority_client_id = context.get("authorityClientId")
    authority_client = state.get_client(
        authority_client_id,
        user_name=current_user_name,
    )
    authority_sid = state.get_sid_for_client(
        authority_client_id,
        user_name=current_user_name,
    )
    if authority_client is None or authority_sid is None:
        raise PlaybackAuthorityOfflineError("Playback context authority is offline")
    if authority_client.get("userName") != current_user_name:
        raise PermissionError("Playback context authority belongs to another user")

    command_payload = dict(payload)
    command_payload["playbackContextId"] = playback_context_id
    command_payload["authorityClientId"] = authority_client_id
    command_payload["controlVersion"] = current_control_version + 1
    command_payload.pop("sessionId", None)

    if action == "player.pause":
        position_ms = payload.get("positionMs")
        if position_ms is not None and not _is_non_negative_int(position_ms):
            raise ValueError("player.pause positionMs must be a non-negative integer")
        updated_context = state.apply_playback_context_control(
            playback_context_id,
            current_client.get("clientId"),
            state_name="paused",
            position_ms=position_ms,
            control_version=current_control_version + 1,
        )
    elif action == "player.seek":
        position_ms = payload.get("positionMs")
        if not _is_non_negative_int(position_ms):
            raise ValueError("player.seek positionMs must be a non-negative integer")
        updated_context = state.apply_playback_context_control(
            playback_context_id,
            current_client.get("clientId"),
            state_name=context.get("state") or "paused",
            position_ms=position_ms,
            control_version=current_control_version + 1,
        )
    elif action in ("player.play", "player.next", "player.prev", "queue.playItem"):
        queue_song_ids = list(context.get("queueSongIds") or [])
        current_index = context.get("currentIndex", 0)
        if not _is_int(current_index) or current_index < 0:
            current_index = 0
        requested_index = current_index
        if action == "queue.playItem":
            requested_index = payload.get("queueIndex", payload.get("currentIndex"))
            requested_track_id = payload.get("trackId")
            if requested_index is None:
                if not isinstance(requested_track_id, str) or not requested_track_id:
                    raise ValueError("queue.playItem requires queueIndex or trackId")
                if requested_track_id not in queue_song_ids:
                    raise ValueError("queue.playItem trackId is not in context queue")
                requested_index = queue_song_ids.index(requested_track_id)
        elif action == "player.next":
            requested_index = current_index + 1
        elif action == "player.prev":
            requested_index = max(0, current_index - 1)
        if not _is_int(requested_index) or requested_index < 0:
            raise ValueError(f"{action} queueIndex must be a non-negative integer")
        if requested_index >= len(queue_song_ids):
            raise ValueError(f"{action} queueIndex is out of bounds")
        position_ms = payload.get(
            "positionMs",
            context.get("positionMs", 0) if action == "player.play" else 0,
        )
        if not _is_non_negative_int(position_ms):
            raise ValueError(f"{action} positionMs must be a non-negative integer")
        command_payload["queueIndex"] = requested_index
        command_payload["currentIndex"] = requested_index
        command_payload["trackId"] = queue_song_ids[requested_index]
        command_payload["positionMs"] = position_ms
        updated_context = state.apply_playback_context_control(
            playback_context_id,
            current_client.get("clientId"),
            state_name="playing",
            position_ms=position_ms,
            current_index=requested_index,
            control_version=current_control_version + 1,
        )
    else:
        return False

    if updated_context is None:
        raise LookupError("Playback context not found")
    _supersede_prepares_for_timeline(
        updated_context.get("timelineId") or f"playback:{playback_context_id}"
    )
    _update_playback_context_snapshot(current_user_name, updated_context)
    _broadcast_playback_context_state_v2(current_user_name, playback_context_id)
    outgoing_payload = command_payload
    if _is_strict_playback_context_v2(authority_client):
        source_client_id = current_client.get("clientId")
        if action == "queue.playItem":
            outgoing_payload = {
                "playbackContextId": playback_context_id,
                "queueSongIds": list(updated_context.get("queueSongIds") or []),
                "queueIndex": updated_context.get("currentIndex"),
                "queueRevision": updated_context.get("queueRevision"),
                "controlVersion": updated_context.get("controlVersion"),
                "sourceClientId": source_client_id,
            }
        else:
            outgoing_payload = {
                "playbackContextId": playback_context_id,
                "controlVersion": updated_context.get("controlVersion"),
                "sourceClientId": source_client_id,
            }
            if action in {"player.play", "player.pause", "player.seek"}:
                outgoing_payload["positionMs"] = updated_context.get("positionMs", 0)
    _emit_message(
        _build_message(
            "command",
            action,
            outgoing_payload,
            requestId=request_id,
            sourceClientId=current_client.get("clientId"),
            targetClientId=authority_client_id,
        ),
        authority_sid,
    )
    _send_ack(
        request_id,
        {
            "updated": True,
            "protocolPath": "playback_context_v2",
            "playbackContext": serializePlaybackContextV2(updated_context),
            "authorityClientId": authority_client_id,
        },
    )
    return True


def _handle_server_mediated_control(current_user_name, current_client, message, request_id):
    action = message["action"]
    if action not in (
        "player.play",
        "player.pause",
        "player.seek",
        "player.next",
        "player.prev",
        "queue.playItem",
    ):
        return False

    payload = message.get("payload") or {}
    if action in (
        "player.play",
        "player.pause",
        "player.seek",
        "player.next",
        "player.prev",
        "queue.playItem",
    ) and (
        _is_strict_playback_context_v2(current_client) or _is_context_payload(payload)
    ):
        return _handle_v2_context_control(
            current_user_name,
            current_client,
            action,
            payload,
            request_id,
        )

    target_client_id, target_sid, target_client = _resolve_control_target(current_client, message)
    protocol = _select_playback_protocol(
        [target_client_id],
        user_name=current_user_name,
    )
    if protocol == PROTOCOL_LEGACY:
        return False

    if action == "player.pause":
        session_id = payload.get("sessionId") or target_client.get("sessionId")
        current_control_version = _current_source_control_version(
            session_id,
            target_client_id,
        )
        _validate_source_base_control_version(
            session_id,
            target_client_id,
            payload,
            current_control_version=current_control_version,
        )
        position_ms = payload.get("positionMs")
        playback_state = state.update_playback_control(
            session_id,
            target_client_id,
            state_name="paused",
            position_ms=position_ms,
            updated_by_client_id=current_client.get("clientId"),
            control_version=current_control_version + 1,
        )
        _supersede_prepares_for_timeline(
            playback_state.get("timelineId") or _source_timeline_id(session_id, target_client_id)
        )
        _save_playback_state_snapshot(current_user_name, playback_state)
        _broadcast_playback_state(current_user_name, session_id)
        _emit_message(
            _build_message(
                "command",
                "player.pause",
                payload,
                requestId=request_id,
                sourceClientId=current_client.get("clientId"),
                targetClientId=target_client_id,
            ),
            target_sid,
        )
        _send_ack(
            request_id,
            {
                "updated": True,
                "protocolPath": protocol,
                "playback": playback_state,
            },
        )
        return True

    commit_payload = None
    if action == "player.seek":
        commit_payload = _build_seek_media_change_commit_payload(
            current_user_name,
            current_client,
            target_client_id,
            target_client,
            payload,
        )

    if action == "player.seek" and commit_payload is None:
        session_id = payload.get("sessionId") or target_client.get("sessionId")
        position_ms = payload.get("positionMs")
        if not _is_non_negative_int(position_ms):
            raise ValueError("player.seek positionMs must be a non-negative integer")
        current_playback = state.get_playback_state(session_id, target_client_id) or {}
        current_control_version = _current_source_control_version(
            session_id,
            target_client_id,
        )
        _validate_source_base_control_version(
            session_id,
            target_client_id,
            payload,
            current_control_version=current_control_version,
        )
        state_name = current_playback.get("state") or "paused"
        effective_at_server_ms = (
            _server_time_ms() + 250
            if state_name == "playing"
            else None
        )
        playback_state = state.update_playback_control(
            session_id,
            target_client_id,
            state_name=state_name,
            track_id=current_playback.get("trackId"),
            position_ms=position_ms,
            queue_song_ids=current_playback.get("queueSongIds"),
            current_index=current_playback.get("currentIndex"),
            updated_by_client_id=current_client.get("clientId"),
            effective_at_server_ms=effective_at_server_ms,
            control_version=current_control_version + 1,
        )
        _supersede_prepares_for_timeline(
            playback_state.get("timelineId") or _source_timeline_id(session_id, target_client_id)
        )
        _save_playback_state_snapshot(current_user_name, playback_state)
        _broadcast_playback_state(current_user_name, session_id)
        command_payload = dict(payload)
        if effective_at_server_ms is not None:
            command_payload["effectiveAtServerMs"] = effective_at_server_ms
            command_payload["controlVersion"] = playback_state["controlVersion"]
        _emit_message(
            _build_message(
                "command",
                "player.seek",
                command_payload,
                requestId=request_id,
                sourceClientId=current_client.get("clientId"),
                targetClientId=target_client_id,
            ),
            target_sid,
        )
        _send_ack(
            request_id,
            {
                "updated": True,
                "protocolPath": PROTOCOL_SINGLE_FUTURE,
                "playback": playback_state,
            },
        )
        return True

    if commit_payload is None:
        commit_payload = _build_source_control_commit_payload(
            current_user_name,
            current_client,
            target_client_id,
            target_client,
            action,
            payload,
        )
    if commit_payload is None:
        return False

    if protocol == PROTOCOL_TWO_PHASE:
        _create_source_prepare(
            current_user_name,
            current_client,
            target_client_id,
            request_id,
            commit_payload,
        )
        return True

    effective_at_server_ms = _effective_at_server_ms(PROTOCOL_SINGLE_FUTURE)
    playback_state = state.update_playback_control(
        commit_payload["sessionId"],
        target_client_id,
        state_name="playing",
        track_id=commit_payload.get("trackId"),
        position_ms=commit_payload.get("positionMs", 0),
        queue_song_ids=commit_payload.get("queueSongIds"),
        current_index=commit_payload.get("currentIndex"),
        updated_by_client_id=current_client.get("clientId"),
        effective_at_server_ms=effective_at_server_ms,
        control_version=commit_payload.get("controlVersion"),
    )
    _supersede_prepares_for_timeline(
        playback_state.get("timelineId")
        or _source_timeline_id(commit_payload["sessionId"], target_client_id)
    )
    _save_playback_state_snapshot(current_user_name, playback_state)
    _broadcast_playback_state(current_user_name, commit_payload["sessionId"])
    _send_target_player_play(
        target_client_id,
        current_client.get("clientId"),
        request_id,
        commit_payload["sessionId"],
        effective_at_server_ms,
        playback_state["controlVersion"],
        user_name=current_user_name,
    )
    _send_ack(
        request_id,
        {
            "updated": True,
            "protocolPath": protocol,
            "playback": playback_state,
        },
    )
    return True


def _handle_strict_broadcast_start(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    playback_context_id = payload["playbackContextId"]
    initial_context = _get_strict_broadcast_context(
        current_user_name,
        playback_context_id,
    )
    client_id = current_client.get("clientId")
    if client_id != initial_context.get("authorityClientId") and not _has_role(
        current_client,
        "controller",
    ):
        raise PermissionError(
            "Broadcast start requires Context authority or controller"
        )
    requested_participants = payload.get("participants")
    candidate_client_ids = tuple(
        sorted(
            set(
                requested_participants
                if requested_participants is not None
                else (
                    client.get("clientId")
                    for client in _list_clients(user_name=current_user_name)
                    if client.get("clientId")
                )
            )
        )
    )
    with _strict_broadcast_start_generation_scope(
        current_user_name,
        playback_context_id,
        client_id,
        candidate_client_ids,
    ) as context:
        if context is None:
            raise LookupError("Playback context not found")
        _ensure_playback_context_for_user(context, current_user_name)
        _ensure_playback_context_active(context)
        locked_client = state.get_client_for_sid(request.sid)
        if (
            locked_client is None
            or locked_client.get("clientId") != client_id
            or locked_client.get("deviceSessionId")
            != current_client.get("deviceSessionId")
        ):
            raise PermissionError(
                "Broadcast requester physical generation changed"
            )
        if client_id != context.get("authorityClientId") and not _has_role(
            locked_client,
            "controller",
        ):
            raise PermissionError(
                "Broadcast start requires Context authority or controller"
            )
        requester_generation = state.get_current_physical_generation(
            current_user_name,
            client_id,
            locked_client.get("deviceSessionId"),
            expected_sid=request.sid,
        )
        if requester_generation is None:
            raise PermissionError(
                "Broadcast requester physical generation changed"
            )
        persisted, start_ack = _handle_strict_broadcast_start_locked(
            current_user_name,
            locked_client,
            payload,
            request_id,
            context,
            candidate_client_ids,
            requester_generation,
        )
    _send_ack(request_id, start_ack)
    return persisted


def _handle_strict_broadcast_start_locked(
    current_user_name,
    current_client,
    payload,
    request_id,
    context,
    candidate_client_ids,
    requester_generation,
):
    playback_context_id = payload["playbackContextId"]
    client_id = current_client["clientId"]
    start_fingerprint = request_fingerprint(
        "command",
        "broadcast.start",
        payload,
    )
    existing_intent = getBroadcastIntentOutcome(
        current_user_name,
        playback_context_id,
        client_id,
        payload["intentId"],
    )
    if existing_intent is not None:
        if existing_intent["requestFingerprint"] != start_fingerprint:
            raise BroadcastConflictError(
                "Broadcast intentId was reused with different content"
            )
        return (
            getPersistentBroadcastState(existing_intent["broadcastId"]),
            existing_intent["startAck"],
        )
    _require_broadcast_pair_action_allowed(
        current_user_name,
        requester_generation["clientId"],
        requester_generation["deviceSessionId"],
    )
    _require_broadcast_fence_action_allowed(
        current_user_name,
        getBroadcastFenceForContext(
            current_user_name,
            playback_context_id,
        ),
    )
    authority, authority_generation = (
        _get_exact_online_strict_broadcast_authority(
            current_user_name,
            context,
        )
    )
    try:
        requireEffectiveAtPlayer(
            state,
            current_user_name,
            authority["clientId"],
        )
    except EffectiveAtEligibilityError as exc:
        if exc.reason == "capability_required":
            raise CapabilityRequiredError(str(exc)) from exc
        raise BroadcastConflictError(str(exc)) from exc
    source_device_state = getDevicePlaybackState(
        playback_context_id,
        authority["clientId"],
    )
    server_time_ms = _server_time_ms()
    try:
        source_anchor = validateBroadcastSourceState(
            context,
            source_device_state,
            now_ms=server_time_ms,
            has_unsettled_controls=bool(
                listPendingPlaybackControlTransactions(
                    playback_context_id,
                    context["epoch"],
                )
            ),
        )
    except EffectiveAtEligibilityError as exc:
        raise BroadcastConflictError(str(exc)) from exc
    (
        participant_records,
        skipped_client_ids,
        participant_generations,
    ) = (
        _resolve_strict_broadcast_start_participants(
            current_user_name,
            context,
            payload,
            candidate_client_ids,
        )
    )
    participant_ids = sorted(
        item["clientId"] for item in participant_records
    )
    effective_at_server_ms = server_time_ms + 250
    duration_ms = getTrackDurationMs(source_anchor["trackId"])
    position_ms = projectBroadcastPositionMs(
        source_anchor["positionMs"],
        source_anchor["positionSampledAtServerMs"],
        effective_at_server_ms,
        source_anchor["playbackRate"],
        duration_ms=duration_ms,
    )
    broadcast_id = _new_broadcast_id()
    snapshot = {
        "playbackContextId": playback_context_id,
        "broadcastId": broadcast_id,
        "intentId": payload["intentId"],
        "ownerClientId": client_id,
        "authorityClientId": context["authorityClientId"],
        "authorityDeviceSessionId": context[
            "authorityDeviceSessionId"
        ],
        "lifecycleState": "active",
        "broadcastRevision": 1,
        "queueSongIds": source_anchor["queueSongIds"],
        "currentIndex": source_anchor["currentIndex"],
        "trackId": source_anchor["trackId"],
        "positionMs": position_ms,
        "state": "playing",
        "playbackRate": source_anchor["playbackRate"],
        "sourceVersion": source_anchor["sourceVersion"],
        "sourceQueueRevision": source_anchor["sourceQueueRevision"],
        "sourceControlVersion": source_anchor["sourceControlVersion"],
        "sourceEpoch": source_anchor["sourceEpoch"],
        "serverUpdatedAtMs": effective_at_server_ms,
        "participants": participant_ids,
    }
    deliveries = []
    for participant in participant_records:
        participant_generation = participant_generations[
            (participant["clientId"], participant["deviceSessionId"])
        ]
        delivery_id = "delivery:%s" % uuid.uuid4()
        execution_payload = dict(snapshot)
        execution_payload.update(
            {
                "deliveryId": delivery_id,
                "effectiveAtServerMs": effective_at_server_ms,
                "serverTimeMs": server_time_ms,
            }
        )
        deliveries.append(
            {
                "deliveryId": delivery_id,
                "clientId": participant["clientId"],
                "deviceSessionId": participant["deviceSessionId"],
                "action": "start",
                "effectiveAtServerMs": effective_at_server_ms,
                "serverTimeMs": server_time_ms,
                "deliveryPositionMs": position_ms,
                "feedbackDeadlineAtServerMs": (
                    effective_at_server_ms + 8000
                ),
                "payload": execution_payload,
                "connectionNonce": participant_generation[
                    "connectionNonce"
                ],
                "createdAtMs": server_time_ms,
            }
        )
    start_ack = {
        "started": True,
        "intentId": payload["intentId"],
        "broadcastId": broadcast_id,
        "participants": participant_ids,
        "skippedClientIds": skipped_client_ids,
    }
    try:
        created = createBroadcastState(
            dict(snapshot, userName=current_user_name),
            participant_records,
            start_fingerprint,
            start_ack,
            skipped_client_ids=skipped_client_ids,
            initial_deliveries=deliveries,
            source_device_state=source_device_state,
            skip_unavailable_participants=True,
        )
    except BroadcastIntentConflictError as exc:
        raise BroadcastConflictError(str(exc)) from exc
    except BroadcastLimitError as exc:
        raise BroadcastRateLimitedError(str(exc)) from exc
    except BroadcastResourceConflictError as exc:
        raise BroadcastConflictError(str(exc)) from exc
    if not created["created"]:
        replay_ack = created["intentOutcome"]["startAck"]
        return created["broadcast"], replay_ack
    start_ack = created["intentOutcome"]["startAck"]
    persisted = getPersistentBroadcastState(broadcast_id)
    if persisted is None:
        raise RuntimeError("Committed Broadcast could not be reloaded")
    _run_post_commit_push(
        "broadcast.start",
        request_id,
        lambda: _emit_r18_broadcast_start(
            persisted,
            authority_generation,
            participant_generations,
            requester_generation,
        ),
    )
    return persisted, start_ack


def _emit_r18_broadcast_start(
    persisted,
    authority_generation,
    participant_generations,
    owner_generation,
):
    snapshot = persisted["snapshot"]
    user_name = persisted["userName"]

    def exact_sid(generation, client_id, device_session_id):
        if (
            not isinstance(generation, dict)
            or generation.get("userName") != user_name
            or generation.get("clientId") != client_id
            or generation.get("deviceSessionId") != device_session_id
            or not state.matches_current_physical_generation(
                generation["userName"],
                generation["clientId"],
                generation["deviceSessionId"],
                generation["sid"],
                generation["connectionNonce"],
                generation["connectionEpoch"],
            )
            or not socketio.server.manager.is_connected(
                generation["sid"],
                namespace="/emo",
            )
        ):
            return None
        return generation["sid"]

    authority_sid = exact_sid(
        authority_generation,
        snapshot["authorityClientId"],
        snapshot["authorityDeviceSessionId"],
    )
    emitted_sids = set()
    if authority_sid is not None:
        _emit_message(
            _build_message("event", "broadcast.start", snapshot),
            authority_sid,
        )
        emitted_sids.add(authority_sid)
    current_deliveries = {
        (item["clientId"], item["deviceSessionId"]): item
        for item in persisted.get("deliveries", ())
        if item.get("isCurrent")
        and item.get("broadcastRevision") == snapshot["broadcastRevision"]
    }
    for participant in persisted.get("participantStates", ()):
        pair = (participant["clientId"], participant["deviceSessionId"])
        delivery = current_deliveries.get(pair)
        sid = exact_sid(participant_generations.get(pair), pair[0], pair[1])
        if delivery is None or sid is None:
            continue
        _emit_message(
            _build_message("event", "broadcast.start", delivery["payload"]),
            sid,
        )
        emitted_sids.add(sid)
    owner_sid = exact_sid(
        owner_generation,
        snapshot["ownerClientId"],
        owner_generation.get("deviceSessionId"),
    )
    if owner_sid is not None and owner_sid not in emitted_sids:
        _emit_message(
            _build_message("event", "broadcast.start", snapshot),
            owner_sid,
        )


def _build_r18_broadcast_snapshot(
    persisted: Dict[str, object],
    playback_context: Dict[str, object],
    position_ms: int,
    state_name: str,
    playback_rate: float,
    effective_at_server_ms: int,
) -> Dict[str, object]:
    previous = persisted["snapshot"]
    queue_song_ids = list(playback_context["queueSongIds"])
    if not queue_song_ids:
        raise BroadcastConflictError(
            "Active Broadcast cannot project an empty source queue"
        )
    current_index = playback_context["currentIndex"]
    snapshot = dict(previous)
    snapshot.update(
        {
            "lifecycleState": "active",
            "broadcastRevision": previous["broadcastRevision"] + 1,
            "queueSongIds": queue_song_ids,
            "currentIndex": current_index,
            "trackId": queue_song_ids[current_index],
            "positionMs": position_ms,
            "state": state_name,
            "playbackRate": playback_rate,
            "sourceVersion": playback_context["version"],
            "sourceQueueRevision": playback_context["queueRevision"],
            "sourceControlVersion": playback_context["controlVersion"],
            "sourceEpoch": playback_context["epoch"],
            "serverUpdatedAtMs": effective_at_server_ms,
        }
    )
    return snapshot


def _build_r18_broadcast_deliveries(
    persisted: Dict[str, object],
    snapshot: Dict[str, object],
    action: str,
    server_time_ms: int,
    effective_at_server_ms: int,
) -> List[Dict[str, object]]:
    deliveries = []
    for participant in persisted.get("participantStates", ()):
        delivery_id = "delivery:%s" % uuid.uuid4()
        payload = dict(snapshot)
        payload.update(
            {
                "deliveryId": delivery_id,
                "effectiveAtServerMs": effective_at_server_ms,
                "serverTimeMs": server_time_ms,
            }
        )
        client_id = participant["clientId"]
        clock = state.get_clock_gate_for_client(
            persisted["userName"],
            client_id,
        ) or {}
        deliveries.append(
            {
                "deliveryId": delivery_id,
                "clientId": client_id,
                "deviceSessionId": participant["deviceSessionId"],
                "action": action[len("broadcast."):],
                "effectiveAtServerMs": effective_at_server_ms,
                "serverTimeMs": server_time_ms,
                "deliveryPositionMs": snapshot["positionMs"],
                "feedbackDeadlineAtServerMs": (
                    effective_at_server_ms + 8000
                ),
                "payload": payload,
                "connectionNonce": clock.get("connectionNonce"),
                "createdAtMs": server_time_ms,
            }
        )
    return deliveries


def _build_r18_terminal_deliveries(
    persisted: Dict[str, object],
    snapshot: Dict[str, object],
    server_time_ms: int,
) -> List[Dict[str, object]]:
    deliveries = []
    for participant in persisted.get("participantStates", ()):
        delivery_id = "delivery:%s" % uuid.uuid4()
        payload = dict(snapshot)
        payload["deliveryId"] = delivery_id
        deliveries.append(
            {
                "deliveryId": delivery_id,
                "clientId": participant["clientId"],
                "deviceSessionId": participant["deviceSessionId"],
                "action": "stop",
                "deliveryPositionMs": snapshot["positionMs"],
                "feedbackDeadlineAtServerMs": server_time_ms + 8000,
                "payload": payload,
                "connectionNonce": None,
                "createdAtMs": server_time_ms,
            }
        )
    return deliveries


def _commit_r18_broadcast_projection(
    persisted: Dict[str, object],
    playback_context: Dict[str, object],
    action: str,
    position_ms: int,
    state_name: str,
    playback_rate: float,
    server_time_ms: int,
    effective_at_server_ms: int,
) -> Dict[str, object]:
    snapshot = _build_r18_broadcast_snapshot(
        persisted,
        playback_context,
        position_ms,
        state_name,
        playback_rate,
        effective_at_server_ms,
    )
    deliveries = _build_r18_broadcast_deliveries(
        persisted,
        snapshot,
        action,
        server_time_ms,
        effective_at_server_ms,
    )
    committed = commitBroadcastRevisionInTransaction(
        persisted["broadcastId"],
        persisted["snapshot"]["broadcastRevision"],
        snapshot,
        action[len("broadcast."):],
        deliveries=deliveries,
        created_at_ms=server_time_ms,
    )
    return {
        "broadcast": committed,
        "snapshot": snapshot,
        "deliveries": deliveries,
        "action": action,
        "serverTimeMs": server_time_ms,
        "effectiveAtServerMs": effective_at_server_ms,
    }


def _commit_r18_broadcast_terminal(
    persisted: Dict[str, object],
    server_time_ms: int,
) -> Dict[str, object]:
    previous = persisted["snapshot"]
    snapshot = buildTerminalBroadcastSnapshot(
        previous,
        server_time_ms,
    )
    deliveries = _build_r18_terminal_deliveries(
        persisted,
        snapshot,
        server_time_ms,
    )
    terminal = terminalBroadcastStateInTransaction(
        persisted["broadcastId"],
        snapshot,
        {},
        terminal_deliveries=deliveries,
        expected_broadcast_revision=previous["broadcastRevision"],
        terminal_at_ms=server_time_ms,
    )
    return {
        "broadcast": terminal["broadcast"],
        "snapshot": snapshot,
        "deliveries": deliveries,
        "action": "broadcast.stop",
        "serverTimeMs": server_time_ms,
        "includeSource": True,
    }


def _r18_remote_update_matches_distributed_target(
    payload: Dict[str, object],
    playback_context: Dict[str, object],
) -> Tuple[bool, Optional[str]]:
    command_version = payload.get("commandControlVersion")
    if not isinstance(command_version, int):
        return False, None
    transaction = EmoPlaybackControlTransaction.get_or_none(
        (
            EmoPlaybackControlTransaction.playback_context_id
            == playback_context["playbackContextId"]
        )
        & (
            EmoPlaybackControlTransaction.command_control_version
            == command_version
        )
        & (EmoPlaybackControlTransaction.epoch == playback_context["epoch"])
    )
    if transaction is None:
        return False, None
    accepted = json.loads(transaction.accepted_target_json)
    if "effectiveAtServerMs" not in accepted:
        return False, transaction.action
    matches = all(
        payload.get(field_name) == accepted.get(field_name)
        for field_name in ("state", "trackId", "positionMs")
        if field_name in accepted
    )
    if "queueIndex" in accepted:
        matches = matches and (
            playback_context["currentIndex"] == accepted["queueIndex"]
        )
    return matches, transaction.action


def _commit_r18_source_playback_update(
    persisted: Dict[str, object],
    result: Dict[str, object],
    _previous_context: Dict[str, object],
    _previous_device_state: Optional[Dict[str, object]],
    payload: Dict[str, object],
    server_time_ms: int,
    track_duration_ms: Optional[int],
) -> Optional[Dict[str, object]]:
    playback_context = result["playbackContext"]
    canonical = result["canonicalUpdate"]
    previous_snapshot = persisted["snapshot"]
    if (
        previous_snapshot["lifecycleState"] == "active"
        and canonical["origin"] == "passive"
        and (
            canonical["appliedControlVersion"] < playback_context["controlVersion"]
            or (
                canonical["state"] != "idle"
                and canonical.get("trackId") != playback_context["trackId"]
            )
        )
    ):
        # Keep the actual device observation without undoing a newer distributed target.
        return None
    if previous_snapshot["lifecycleState"] == "waitingForSource":
        if _server_time_ms() >= persisted["authorityDisconnectDeadlineMs"]:
            raise BroadcastConflictError("Source reconnect deadline expired")
        if (
            canonical["state"] != "idle"
            and canonical.get("trackId") != playback_context["trackId"]
        ):
            raise BroadcastConflictError(
                "Source playback does not match the current queue occurrence"
            )
        _require_fresh_broadcast_position(
            canonical["positionSampledAtServerMs"], server_time_ms, "Source resume"
        )
    if canonical["state"] == "idle":
        return _commit_r18_broadcast_terminal(persisted, server_time_ms)

    if previous_snapshot["lifecycleState"] == "waitingForSource":
        if any(
            playback_context[field_name]
            != previous_snapshot[snapshot_field]
            for field_name, snapshot_field in (
                ("epoch", "sourceEpoch"),
                ("version", "sourceVersion"),
                ("queueRevision", "sourceQueueRevision"),
                ("controlVersion", "sourceControlVersion"),
            )
        ):
            raise BroadcastConflictError(
                "Source Context cursors changed while waiting"
            )
        if (
            canonical.get("appliedControlVersion", 0)
            < playback_context["controlVersion"]
        ):
            raise BroadcastConflictError(
                "Source control reconciliation is not settled"
            )
        effective_at_server_ms = server_time_ms + 250
        actual_state = canonical["state"]
        position_ms = canonical["positionMs"]
        if actual_state == "playing":
            sampled_at_ms = canonical["positionSampledAtServerMs"]
            position_ms = projectBroadcastPositionMs(
                position_ms,
                sampled_at_ms,
                effective_at_server_ms,
                canonical["playbackRate"],
                duration_ms=track_duration_ms,
            )
        resumed = _commit_r18_broadcast_projection(
            persisted,
            playback_context,
            "broadcast.resume",
            position_ms,
            actual_state,
            canonical["playbackRate"],
            server_time_ms,
            effective_at_server_ms,
        )
        resumed["includeSource"] = True
        return resumed

    queue_changed = (
        playback_context["queueSongIds"] != previous_snapshot["queueSongIds"]
        or playback_context["currentIndex"]
        != previous_snapshot["currentIndex"]
        or playback_context["trackId"] != previous_snapshot["trackId"]
    )
    previous_state = previous_snapshot["state"]
    actual_state = canonical["state"]
    origin = canonical["origin"]
    remote_action = None
    if origin == "remoteCommand" and payload.get("executionStatus") == "committed":
        matches, remote_action = _r18_remote_update_matches_distributed_target(
            payload,
            playback_context,
        )
        if matches and not queue_changed:
            return None

    if queue_changed:
        action = "broadcast.queue.sync"
    elif previous_state in {"paused", "stopped"} and actual_state == "playing":
        action = "broadcast.play"
    elif previous_state == "playing" and actual_state in {"paused", "stopped"}:
        action = "broadcast.pause"
    elif origin == "localUser":
        action = "broadcast.seek"
    elif origin == "remoteCommand" and remote_action == "player.seek":
        action = "broadcast.seek"
    elif (
        canonical["playbackRate"] != previous_snapshot["playbackRate"]
        or actual_state != previous_state
        or origin == "remoteCommand"
    ):
        action = "broadcast.state.sync"
    elif origin == "passive" and actual_state == "playing":
        action = "broadcast.progress"
    else:
        return None

    if action == "broadcast.progress":
        last_progress_ms = getLastBroadcastProgressAtMsInTransaction(
            persisted["broadcastId"]
        )
        if server_time_ms - last_progress_ms < 1000:
            return None

    effective_at_server_ms = server_time_ms + 250
    playback_rate = canonical["playbackRate"]
    position_ms = canonical["positionMs"]
    if actual_state == "playing":
        sampled_at_ms = canonical["positionSampledAtServerMs"]
        if (
            sampled_at_ms > server_time_ms + 50
            or server_time_ms - sampled_at_ms > 2000
        ):
            raise BroadcastConflictError(
                "Source playback position sample is not fresh"
            )
        position_ms = projectBroadcastPositionMs(
            canonical["positionMs"],
            sampled_at_ms,
            effective_at_server_ms,
            playback_rate,
            duration_ms=track_duration_ms,
        )
    return _commit_r18_broadcast_projection(
        persisted,
        playback_context,
        action,
        position_ms,
        actual_state,
        playback_rate,
        server_time_ms,
        effective_at_server_ms,
    )


def _emit_r18_broadcast_projection(mutation: Dict[str, object]) -> None:
    if not mutation:
        return
    committed = mutation["broadcast"]
    snapshot = mutation["snapshot"]
    user_name = committed["userName"]
    action = mutation["action"]
    emitted_sids = set()
    participant_pairs = set()
    if mutation.get("includeSource"):
        source_client_id = snapshot["authorityClientId"]
        source = state.get_client(source_client_id, user_name=user_name)
        source_sid = state.get_sid_for_client(
            source_client_id,
            user_name=user_name,
        )
        if (
            source is not None
            and source.get("deviceSessionId")
            == snapshot["authorityDeviceSessionId"]
            and source_sid is not None
        ):
            try:
                _emit_message(
                    _build_message("event", action, snapshot),
                    source_sid,
                )
                emitted_sids.add(source_sid)
            except Exception:
                logger.exception(
                    "Failed to emit Broadcast source lifecycle broadcast=%s revision=%s sid=%s",
                    snapshot["broadcastId"],
                    snapshot["broadcastRevision"],
                    source_sid,
                )
    for delivery in mutation["deliveries"]:
        pair = (delivery["clientId"], delivery["deviceSessionId"])
        participant_pairs.add(pair)
        client = state.get_client(pair[0], user_name=user_name)
        sid = state.get_sid_for_client(pair[0], user_name=user_name)
        if (
            client is None
            or client.get("deviceSessionId") != pair[1]
            or sid is None
        ):
            continue
        try:
            _emit_message(
                _build_message("event", action, delivery["payload"]),
                sid,
            )
        except Exception:
            logger.exception(
                "Failed to emit Broadcast projection broadcast=%s revision=%s sid=%s",
                snapshot["broadcastId"],
                snapshot["broadcastRevision"],
                sid,
            )
            if action == "broadcast.stop":
                _disconnect_strict_recipient(sid)
        else:
            emitted_sids.add(sid)
    owner_client_id = snapshot["ownerClientId"]
    owner = state.get_client(owner_client_id, user_name=user_name)
    owner_sid = state.get_sid_for_client(owner_client_id, user_name=user_name)
    owner_pair = (
        owner_client_id,
        None if owner is None else owner.get("deviceSessionId"),
    )
    source_pair = (
        snapshot["authorityClientId"],
        snapshot["authorityDeviceSessionId"],
    )
    if (
        owner is not None
        and owner_sid is not None
        and owner_sid not in emitted_sids
        and owner_pair != source_pair
        and owner_pair not in participant_pairs
        and _has_role(owner, "controller")
    ):
        observer_payload = dict(snapshot)
        if "effectiveAtServerMs" in mutation:
            observer_payload.update(
                {
                    "effectiveAtServerMs": mutation[
                        "effectiveAtServerMs"
                    ],
                    "serverTimeMs": mutation["serverTimeMs"],
                }
            )
        try:
            _emit_message(
                _build_message("event", action, observer_payload),
                owner_sid,
            )
        except Exception:
            logger.exception(
                "Failed to emit Broadcast observer projection broadcast=%s revision=%s sid=%s",
                snapshot["broadcastId"],
                snapshot["broadcastRevision"],
                owner_sid,
            )


def _require_strict_broadcast_status_access(current_client, broadcast):
    client_id = current_client.get("clientId")
    if client_id not in {
        broadcast.get("ownerClientId"),
        broadcast.get("authorityClientId"),
        *(broadcast.get("participants") or []),
    }:
        raise PermissionError("Broadcast status access is not allowed")


def _require_strict_broadcast_control(
    current_user_name,
    current_client,
    broadcast,
    require_authority_online=True,
):
    context = _get_strict_broadcast_context(
        current_user_name,
        broadcast.get("playbackContextId"),
    )
    client_id = current_client.get("clientId")
    is_owner = client_id == broadcast.get("ownerClientId")
    is_source = (
        client_id == broadcast.get("authorityClientId")
        and current_client.get("deviceSessionId")
        == broadcast.get("authorityDeviceSessionId")
    )
    if not is_owner and not is_source:
        raise PermissionError("Broadcast control is not allowed")
    if require_authority_online:
        _get_online_strict_broadcast_authority(
            current_user_name,
            context,
        )
    return context


def _handle_strict_broadcast_status(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    persisted = getPersistentBroadcastState(payload["broadcastId"])
    if persisted is None:
        recoveries = listTerminalRecoveries(
            current_user_name,
            current_client.get("clientId"),
            current_client.get("deviceSessionId"),
        )
        recovery = next(
            (
                item
                for item in recoveries
                if item["broadcastId"] == payload["broadcastId"]
                and item["playbackContextId"]
                == payload["playbackContextId"]
            ),
            None,
        )
        if recovery is None:
            raise LookupError("Broadcast not found")
        _send_ack(
            request_id,
            {
                "serverTimeMs": _server_time_ms(),
                "recovery": {
                    "playbackContextId": recovery["playbackContextId"],
                    "broadcastId": recovery["broadcastId"],
                    "deviceSessionId": recovery["deviceSessionId"],
                    "terminalBroadcastRevision": recovery[
                        "terminalBroadcastRevision"
                    ],
                    "deliveryId": recovery["currentDeliveryId"],
                    "suspendedPlaybackContextId": recovery[
                        "suspendedPlaybackContextId"
                    ],
                    "suspendedEpoch": recovery["suspendedEpoch"],
                    "suspendedVersion": recovery["suspendedVersion"],
                    "suspendedQueueRevision": recovery[
                        "suspendedQueueRevision"
                    ],
                    "suspendedControlVersion": recovery[
                        "suspendedControlVersion"
                    ],
                    "suspendedAppliedControlVersion": recovery[
                        "suspendedAppliedControlVersion"
                    ],
                    "lastAppliedBroadcastRevision": recovery[
                        "lastAppliedBroadcastRevision"
                    ] or 0,
                    "queueIndex": recovery["terminalQueueIndex"],
                    "trackId": recovery["terminalTrackId"],
                    "state": "stopped",
                    "positionMs": recovery["terminalPositionMs"],
                    "playbackRate": recovery["terminalPlaybackRate"],
                    "terminalAtServerMs": recovery[
                        "terminalAtServerMs"
                    ],
                },
            },
        )
        return {"recovery": recovery}
    snapshot = persisted["snapshot"]
    if (
        persisted["userName"] != current_user_name
        or snapshot["playbackContextId"] != payload["playbackContextId"]
    ):
        raise PermissionError("Broadcast status access is not allowed")
    _require_strict_broadcast_status_access(current_client, snapshot)
    participant_states = []
    for participant in persisted.get("participantStates", ()):
        client = state.get_client(
            participant["clientId"],
            user_name=current_user_name,
        )
        status = {
            "broadcastId": participant["broadcastId"],
            "clientId": participant["clientId"],
            "deviceSessionId": participant["deviceSessionId"],
            "targetBroadcastRevision": participant[
                "targetBroadcastRevision"
            ],
            "targetDeliveryId": participant["targetDeliveryId"],
            "deadlineBroadcastRevision": participant[
                "deadlineBroadcastRevision"
            ],
            "syncStatus": participant["syncStatus"],
            "feedbackDeadlineAtServerMs": participant[
                "feedbackDeadlineAtServerMs"
            ],
            "online": bool(
                client is not None
                and client.get("deviceSessionId")
                == participant["deviceSessionId"]
                and _strict_broadcast_client_online(
                    current_user_name,
                    participant["clientId"],
                )
            ),
        }
        applied_revision = participant.get("appliedBroadcastRevision")
        if applied_revision is not None:
            status.update(
                {
                    "appliedBroadcastRevision": applied_revision,
                    "queueIndex": participant["appliedQueueIndex"],
                    "trackId": participant["appliedTrackId"],
                    "state": participant["appliedState"],
                    "positionMs": participant["appliedPositionMs"],
                    "playbackRate": participant[
                        "appliedPlaybackRate"
                    ],
                    "appliedAtServerMs": participant[
                        "appliedAtServerMs"
                    ],
                }
            )
        if participant.get("lastFeedbackClientSeq") is not None:
            status.update(
                {
                    "lastFeedbackClientSeq": participant[
                        "lastFeedbackClientSeq"
                    ],
                    "lastFeedbackAtServerMs": participant[
                        "lastFeedbackAtMs"
                    ],
                }
            )
        if participant["syncStatus"] == "failed":
            status.update(
                {
                    "failedBroadcastRevision": participant[
                        "failedBroadcastRevision"
                    ],
                    "errorCode": participant["failedErrorCode"],
                }
            )
            if participant.get("failedErrorMessage") is not None:
                status["errorMessage"] = participant[
                    "failedErrorMessage"
                ]
        elif participant["syncStatus"] == "timedOut":
            status.update(
                {
                    "timedOutBroadcastRevision": participant[
                        "timedOutBroadcastRevision"
                    ],
                    "errorCode": "feedback_timeout",
                }
            )
        if participant.get("restoreCompleted"):
            status["restoreCompleted"] = True
        participant_states.append(status)
    _send_ack(
        request_id,
        {
            "serverTimeMs": _server_time_ms(),
            "broadcast": snapshot,
            "participantStates": participant_states,
        },
    )
    return persisted


def _handle_strict_broadcast_feedback(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None or not _has_role(current_client, "player"):
        raise PermissionError(
            "broadcast.feedback requires an ordinary participant player"
        )
    if payload["deviceSessionId"] != current_client.get("deviceSessionId"):
        raise PermissionError("broadcast.feedback deviceSessionId mismatch")
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    connection_epoch = session_info.get("connectionEpoch", 1)
    if not isinstance(connection_nonce, str) or not connection_nonce:
        raise PermissionError("Registered connection provenance is missing")
    persisted = getPersistentBroadcastState(payload["broadcastId"], include_ledger=False)
    if persisted is not None and (
        persisted["userName"] != current_user_name
        or persisted["playbackContextId"] != payload["playbackContextId"]
    ):
        raise PermissionError("Broadcast feedback access is not allowed")
    track_duration_ms = getTrackDurationMs(payload.get("trackId"))
    fingerprint = request_fingerprint(
        "event",
        "broadcast.feedback",
        payload,
    )

    def settle_feedback(verified_tail_duration_ms=None):
        return settleBroadcastFeedback(
            current_user_name,
            payload["playbackContextId"],
            payload["broadcastId"],
            current_client["clientId"],
            payload["deviceSessionId"],
            connection_nonce,
            connection_epoch,
            payload,
            fingerprint,
            _server_time_ms(),
            track_duration_ms=track_duration_ms,
            verified_tail_duration_ms=verified_tail_duration_ms,
        )

    try:
        try:
            result = settle_feedback()
        except BroadcastFeedbackTailDurationRequired:
            # The store has released the transaction and mutation lock. Recheck
            # the delivery in case the broadcast changed during the file read.
            result = settle_feedback(
                getVerifiedTrackTailDurationMs(payload["trackId"], track_duration_ms)
            )
    except BroadcastNotFoundError as exc:
        raise LookupError("Broadcast not found") from exc
    except (
        BroadcastResourceConflictError,
        BroadcastRevisionConflictError,
    ) as exc:
        raise BroadcastConflictError(str(exc)) from exc
    confirmation = _build_message(
        "event",
        result["action"],
        result["canonicalResult"],
    )
    confirmations = [confirmation]
    follow_up = result.get("followUpDelivery")
    if follow_up is not None:
        confirmations.append(
            _build_message(
                "event",
                "broadcast.%s" % follow_up["action"],
                follow_up["payload"],
            )
        )
    _store_event_confirmations(confirmations)

    def emit_confirmations():
        for message in confirmations:
            _emit_message(
                message,
                request.sid,
                record_settlement=False,
            )

    _run_post_commit_push(
        "broadcast.feedback",
        request_id,
        emit_confirmations,
    )
    return {
        "broadcastId": payload["broadcastId"],
        "feedbackCreated": result["created"],
    }


def _handle_strict_broadcast_stop(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    with broadcastMutationLock(payload["broadcastId"]):
        return _handle_strict_broadcast_stop_locked(
            current_user_name,
            current_client,
            payload,
            request_id,
        )


def _handle_strict_broadcast_stop_locked(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    persisted = getPersistentBroadcastState(payload["broadcastId"])
    if persisted is None:
        outcome = getBroadcastStopOutcome(
            current_user_name,
            payload["playbackContextId"],
            payload["broadcastId"],
        )
        if outcome is None:
            raise LookupError("Broadcast not found")
        client_id = current_client.get("clientId")
        is_owner = client_id == outcome["ownerClientId"]
        is_source = (
            client_id == outcome["authorityClientId"]
            and current_client.get("deviceSessionId")
            == outcome["authorityDeviceSessionId"]
        )
        if not is_owner and not is_source:
            raise PermissionError("Broadcast stop access is not allowed")
        _send_ack(request_id, outcome["stopAck"])
        return {
            "broadcastId": outcome["broadcastId"],
            "lifecycleState": "stopped",
            "broadcastRevision": outcome["terminalBroadcastRevision"],
        }
    broadcast = persisted["snapshot"]
    if (
        persisted["userName"] != current_user_name
        or persisted["playbackContextId"] != payload["playbackContextId"]
    ):
        raise PermissionError("Broadcast stop access is not allowed")
    _require_strict_broadcast_control(
        current_user_name,
        current_client,
        broadcast,
        require_authority_online=False,
    )
    server_time_ms = _server_time_ms()
    terminal_snapshot = dict(broadcast)
    if broadcast["lifecycleState"] != "stopped":
        terminal_snapshot = buildTerminalBroadcastSnapshot(
            broadcast,
            server_time_ms,
        )
    deliveries = _build_r18_terminal_deliveries(
        persisted,
        terminal_snapshot,
        server_time_ms,
    ) if broadcast["lifecycleState"] != "stopped" else []
    terminal = terminalBroadcastState(
        broadcast["broadcastId"],
        terminal_snapshot,
        {},
        terminal_deliveries=deliveries,
        expected_broadcast_revision=(
            broadcast["broadcastRevision"]
            if broadcast["lifecycleState"] != "stopped"
            else None
        ),
        terminal_at_ms=server_time_ms,
    )
    _send_ack(request_id, terminal["stopAck"])
    if not terminal["created"]:
        return getPersistentBroadcastState(broadcast["broadcastId"])
    mutation = {
        "broadcast": terminal["broadcast"],
        "snapshot": terminal_snapshot,
        "deliveries": deliveries,
        "action": "broadcast.stop",
        "serverTimeMs": server_time_ms,
        "includeSource": True,
    }
    _run_post_commit_push(
        "broadcast.stop",
        request_id,
        lambda: _emit_r18_broadcast_projection(mutation),
    )
    return terminal["broadcast"]


def _project_r18_control_position(
    snapshot: Dict[str, object],
    playback_context: Dict[str, object],
    source_device_state: Optional[Dict[str, object]],
    effective_at_server_ms: int,
    now_ms: int,
) -> Tuple[int, float]:
    if snapshot["state"] != "playing":
        return snapshot["positionMs"], snapshot["playbackRate"]
    if source_device_state is None or source_device_state.get("state") != "playing":
        raise BroadcastConflictError(
            "Playing Broadcast control requires current source playback state"
        )
    for field_name in ("serverUpdatedAtMs", "positionSampledAtServerMs"):
        timestamp_ms = source_device_state.get(field_name)
        if (
            not isinstance(timestamp_ms, int)
            or timestamp_ms > now_ms + 50
            or now_ms - timestamp_ms > 2000
        ):
            raise BroadcastConflictError(
                "Playing Broadcast control requires a fresh source anchor"
            )
    if (
        source_device_state.get("contextEpoch") != playback_context["epoch"]
        or source_device_state.get("trackId") != playback_context["trackId"]
    ):
        raise BroadcastConflictError(
            "Source playback anchor does not match the current Context"
        )
    playback_rate = source_device_state.get("playbackRate")
    if (
        not isinstance(playback_rate, (int, float))
        or isinstance(playback_rate, bool)
        or playback_rate < 0.5
        or playback_rate > 2.0
    ):
        raise BroadcastConflictError("Source playbackRate is invalid")
    position_ms = projectBroadcastPositionMs(
        source_device_state["positionMs"],
        source_device_state["positionSampledAtServerMs"],
        effective_at_server_ms,
        playback_rate,
        duration_ms=getTrackDurationMs(playback_context["trackId"]),
    )
    return position_ms, playback_rate


def _validate_r18_broadcast_control_generations(
    user_name,
    action,
    current_context,
    broadcast_snapshot,
    requester_generation,
    authority_generation,
):
    if (
        current_context.get("authorityClientId")
        != authority_generation["clientId"]
        or current_context.get("authorityDeviceSessionId")
        != authority_generation["deviceSessionId"]
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority changed before dispatch"
        )
    if not state.matches_current_physical_generation(
        requester_generation["userName"],
        requester_generation["clientId"],
        requester_generation["deviceSessionId"],
        requester_generation["sid"],
        requester_generation["connectionNonce"],
        requester_generation["connectionEpoch"],
    ):
        raise PermissionError("Broadcast requester physical generation changed")
    if not state.matches_current_physical_generation(
        authority_generation["userName"],
        authority_generation["clientId"],
        authority_generation["deviceSessionId"],
        authority_generation["sid"],
        authority_generation["connectionNonce"],
        authority_generation["connectionEpoch"],
    ) or not socketio.server.manager.is_connected(
        authority_generation["sid"],
        namespace="/emo",
    ):
        raise PlaybackAuthorityOfflineError(
            "Broadcast authority physical generation changed"
        )
    requester = state.get_client(
        requester_generation["clientId"],
        user_name=user_name,
    )
    authority = state.get_client(
        authority_generation["clientId"],
        user_name=user_name,
    )
    requester_is_owner = (
        requester_generation["clientId"]
        == broadcast_snapshot.get("ownerClientId")
        and requester is not None
        and _has_role(requester, "controller")
    )
    requester_is_source = (
        requester_generation["clientId"]
        == broadcast_snapshot.get("authorityClientId")
        and requester_generation["deviceSessionId"]
        == broadcast_snapshot.get("authorityDeviceSessionId")
        and requester is not None
        and _has_role(requester, "player")
    )
    if not requester_is_owner and not requester_is_source:
        raise PermissionError("Broadcast control is not allowed")
    if authority is None or not _strict_broadcast_participant_eligible(authority):
        raise CapabilityRequiredError(
            "Playback context authority lacks Broadcast playback capabilities"
        )
    required_capability = _strict_v2_control_capability(action)
    if not _client_supports(authority, required_capability):
        raise CapabilityRequiredError(
            "Playback context authority lacks %s" % required_capability
        )


def _get_active_broadcast_control_state(
    current_user_name: str,
    payload: Dict[str, object],
) -> Dict[str, object]:
    persisted = getPersistentBroadcastState(payload["broadcastId"], include_ledger=False)
    if persisted is None:
        raise LookupError("Broadcast not found")
    if (
        persisted["userName"] != current_user_name
        or persisted["playbackContextId"] != payload["playbackContextId"]
    ):
        raise PermissionError("Broadcast control is not allowed")
    if persisted["lifecycleState"] != "active":
        raise BroadcastConflictError("Broadcast is not active")
    return persisted


def _handle_r18_broadcast_control(
    current_user_name: str,
    current_client: Dict[str, object],
    payload: Dict[str, object],
    request_id: str,
    source_action: str,
    broadcast_action: str,
) -> Dict[str, object]:
    snapshot = _get_active_broadcast_control_state(current_user_name, payload)["snapshot"]
    playback_context = _require_strict_broadcast_control(
        current_user_name,
        current_client,
        snapshot,
    )
    authority = _get_online_strict_broadcast_authority(
        current_user_name,
        playback_context,
    )
    try:
        requireEffectiveAtPlayer(
            state,
            current_user_name,
            authority["clientId"],
        )
    except EffectiveAtEligibilityError as exc:
        raise BroadcastConflictError(str(exc)) from exc
    lifecycle_keys = tuple(
        sorted(
            set(
                key
                for key in (
                    _physical_generation_key(
                        current_user_name,
                        current_client.get("clientId"),
                    ),
                    _physical_generation_key(
                        current_user_name,
                        authority["clientId"],
                    ),
                )
                if key is not None
            )
        )
    )
    broadcast_mutation = None
    with strictPhysicalGenerationLockSet(lifecycle_keys):
        requester_generation = state.get_current_physical_generation(
            current_user_name,
            current_client.get("clientId"),
            current_client.get("deviceSessionId"),
            expected_sid=request.sid,
        )
        authority_generation = state.get_current_physical_generation(
            current_user_name,
            authority["clientId"],
            authority["deviceSessionId"],
        )
        if requester_generation is None:
            raise PermissionError(
                "Broadcast requester physical generation is unavailable"
            )
        if authority_generation is None:
            raise PlaybackAuthorityOfflineError(
                "Playback context authority connection is unavailable"
            )
        _validate_r18_broadcast_control_generations(
            current_user_name,
            source_action,
            playback_context,
            snapshot,
            requester_generation,
            authority_generation,
        )
        authority_sid = authority_generation["sid"]
        dispatch_barrier = _ordinary_control_dispatch_barrier(
            snapshot["playbackContextId"]
        )
        dispatch_barrier.acquire()
        reserved = False
        try:
            reserved = strict_v2_safety.reserve_emit(authority_sid)
            if not reserved:
                raise PlaybackAuthorityOfflineError(
                    "Playback context authority send buffer is unavailable"
                )
            execution_timeout_ms = _get_control_execution_timeout_ms()

            def projection_hook(_record, result, _previous):
                return _commit_r18_broadcast_projection(
                    persisted,
                    result,
                    broadcast_action,
                    result["positionMs"],
                    result["state"],
                    playback_rate,
                    server_time_ms,
                    effective_at_server_ms,
                )

            try:
                with broadcastMutationLock(payload["broadcastId"]):
                    # A source progress update can advance the Broadcast revision
                    # without changing the controller's baseControlVersion.
                    persisted = _get_active_broadcast_control_state(current_user_name, payload)
                    snapshot = persisted["snapshot"]
                    current_context = getPlaybackContextStateForUser(
                        snapshot["playbackContextId"], current_user_name,
                    )
                    if current_context is None:
                        raise LookupError("Playback context not found")
                    source_device_state = getDevicePlaybackState(
                        snapshot["playbackContextId"], authority["clientId"],
                    )
                    server_time_ms = _server_time_ms()
                    effective_at_server_ms = server_time_ms + 250
                    position_ms, playback_rate = _project_r18_control_position(
                        snapshot, current_context, source_device_state,
                        effective_at_server_ms, server_time_ms,
                    )
                    requested_index = None
                    if source_action == "player.seek":
                        position_ms = payload["positionMs"]
                    elif source_action == "queue.playItem":
                        requested_index = payload["queueIndex"]
                        position_ms = 0
                    updated_context = mutateStrictPlaybackContextControl(
                        snapshot["playbackContextId"],
                        current_user_name,
                        requester_generation["clientId"],
                        source_action,
                        payload["baseControlVersion"],
                        base_queue_revision=payload.get("baseQueueRevision"),
                        position_ms=position_ms,
                        current_index=requested_index,
                        requesting_client_id=requester_generation["clientId"],
                        requesting_device_session_id=requester_generation[
                            "deviceSessionId"
                        ],
                        requesting_connection_nonce=requester_generation[
                            "connectionNonce"
                        ],
                        requesting_connection_epoch=requester_generation[
                            "connectionEpoch"
                        ],
                        authority_client_id=authority_generation["clientId"],
                        authority_device_session_id=authority_generation[
                            "deviceSessionId"
                        ],
                        routed_connection_nonce=authority_generation[
                            "connectionNonce"
                        ],
                        routed_connection_epoch=authority_generation[
                            "connectionEpoch"
                        ],
                        accepted_at_ms=server_time_ms,
                        execution_timeout_ms=execution_timeout_ms,
                        effective_at_server_ms=effective_at_server_ms,
                        accepted_target_extra={
                            "effectiveAtServerMs": effective_at_server_ms,
                            "serverTimeMs": server_time_ms,
                        },
                        pre_mutation_validator=lambda current: (
                            _validate_r18_broadcast_control_generations(
                                current_user_name,
                                source_action,
                                current,
                                snapshot,
                                requester_generation,
                                authority_generation,
                            )
                        ),
                        post_mutation_hook=projection_hook,
                        deterministic_dependency_admission=True,
                    )
            except (
                BroadcastNotFoundError,
                BroadcastResourceConflictError,
                BroadcastRevisionConflictError,
            ) as exc:
                raise BroadcastConflictError(str(exc)) from exc
            if updated_context is None:
                raise LookupError("Playback context not found")
            control_transaction = updated_context.pop("_controlTransaction")
            broadcast_mutation = updated_context.pop("_broadcastMutation")
            state.restore_playback_context(
                snapshot["playbackContextId"],
                updated_context,
            )
            try:
                _validate_r18_broadcast_control_generations(
                    current_user_name,
                    source_action,
                    updated_context,
                    snapshot,
                    requester_generation,
                    authority_generation,
                )
                _emit_message(
                    _build_message(
                        "command",
                        source_action,
                        _strict_control_command_payload(control_transaction),
                    ),
                    authority_sid,
                    emit_reserved=True,
                )
            except Exception:
                try:
                    _settle_strict_control_execution_unknown(
                        snapshot["playbackContextId"],
                        control_transaction,
                        updated_context,
                        authority_generation["clientId"],
                    )
                except Exception:
                    logger.exception(
                        "Unable to persist Broadcast source dispatch failure"
                    )
                raise
            if control_transaction.get("dependsOnControlVersion") is None:
                try:
                    eligible_at_ms = max(
                        _server_time_ms(),
                        effective_at_server_ms,
                    )
                    eligible_transaction, _changed = (
                        markPlaybackControlTransactionExecutionEligible(
                            snapshot["playbackContextId"],
                            control_transaction["epoch"],
                            control_transaction["commandControlVersion"],
                            eligible_at_ms,
                        )
                    )
                    if (
                        eligible_transaction is None
                        or eligible_transaction.get("executionEligibleAtMs")
                        is None
                        or eligible_transaction.get("watchdogDeadlineAtMs")
                        is None
                    ):
                        raise RuntimeError(
                            "Broadcast source eligibility is incomplete"
                        )
                    _start_control_watchdog(eligible_transaction)
                except Exception:
                    try:
                        _settle_strict_control_execution_unknown(
                            snapshot["playbackContextId"],
                            control_transaction,
                            updated_context,
                            authority_generation["clientId"],
                        )
                    except Exception:
                        logger.exception(
                            "Unable to persist Broadcast source eligibility failure"
                        )
                    raise
            elif (
                control_transaction.get("executionEligibleAtMs") is not None
                or control_transaction.get("watchdogDeadlineAtMs") is not None
            ):
                raise RuntimeError(
                    "Dependent Broadcast source control became eligible early"
                )
            _emit_r18_broadcast_projection(broadcast_mutation)
        finally:
            try:
                if reserved:
                    strict_v2_safety.release_emit(authority_sid)
            finally:
                dispatch_barrier.release()
    _send_ack(request_id)
    if source_action == "queue.playItem":
        _run_post_commit_push(
            source_action,
            request_id,
            lambda: _broadcast_context_queue_v2(
                current_user_name,
                snapshot["playbackContextId"],
            ),
        )
    _run_post_commit_push(
        source_action,
        request_id,
        lambda: _broadcast_playback_context_state_v2(
            current_user_name,
            snapshot["playbackContextId"],
        ),
    )
    return broadcast_mutation


def _handle_strict_broadcast_play(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    return _handle_r18_broadcast_control(
        current_user_name,
        current_client,
        payload,
        request_id,
        "player.play",
        "broadcast.play",
    )


def _handle_strict_broadcast_pause(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    return _handle_r18_broadcast_control(
        current_user_name,
        current_client,
        payload,
        request_id,
        "player.pause",
        "broadcast.pause",
    )


def _handle_strict_broadcast_seek(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    return _handle_r18_broadcast_control(
        current_user_name,
        current_client,
        payload,
        request_id,
        "player.seek",
        "broadcast.seek",
    )


def _handle_strict_broadcast_play_item(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    return _handle_r18_broadcast_control(
        current_user_name,
        current_client,
        payload,
        request_id,
        "queue.playItem",
        "broadcast.playItem",
    )


def _handle_broadcast_start(current_user_name, current_client, payload, request_id):
    if current_client is None:
        raise PermissionError("Register the device before starting broadcast")

    playback_context_id = _get_broadcast_playback_context_id(
        payload,
        strict_v2=False,
    )
    _ensure_broadcast_playback_context_available(
        current_user_name,
        playback_context_id,
    )

    queue_song_ids = payload.get("queueSongIds")
    current_index = payload.get("currentIndex", 0)
    position_ms = payload.get("positionMs", 0)
    auto_play = payload.get("autoPlay", False)
    if not isinstance(auto_play, bool):
        raise ValueError("autoPlay must be a boolean")

    _validate_broadcast_queue(queue_song_ids, current_index, position_ms)
    queue_song_ids = list(queue_song_ids)
    if not queue_song_ids:
        auto_play = False
        state_name = "stopped"
        current_index = 0
        position_ms = 0
    else:
        state_name = "playing" if auto_play else "stopped"

    control_policy = _validate_control_policy(payload.get("controlPolicy"))
    participant_ids, skipped_client_ids = _resolve_broadcast_start_participants(
        current_user_name,
        current_client,
        payload,
    )
    protocol = (
        _select_playback_protocol(participant_ids, user_name=current_user_name)
        if state_name == "playing"
        else PROTOCOL_LEGACY
    )
    if protocol == PROTOCOL_TWO_PHASE:
        broadcast_id = _new_broadcast_id()
        track_id = queue_song_ids[current_index] if queue_song_ids else None
        prepare_payload = {
            "broadcastId": broadcast_id,
            "timelineId": f"broadcast:{broadcast_id}",
            "userName": current_user_name,
            "ownerClientId": current_client.get("clientId"),
            "sourceClientId": current_client.get("clientId"),
            "participants": list(participant_ids),
            "skippedClientIds": list(skipped_client_ids),
            "queueSongIds": list(queue_song_ids),
            "currentIndex": current_index,
            "trackId": track_id,
            "positionMs": position_ms,
            "stateName": state_name,
            "controlPolicy": control_policy,
            "updatedByClientId": current_client.get("clientId"),
            "autoPlay": auto_play,
            "controlVersion": 1,
        }
        if playback_context_id is not None:
            prepare_payload["playbackContextId"] = playback_context_id
        return _create_broadcast_prepare(
            "broadcast.start",
            current_user_name,
            current_client,
            participant_ids,
            request_id,
            request.sid,
            prepare_payload,
        )

    effective_at_server_ms = (
        _effective_at_server_ms(PROTOCOL_SINGLE_FUTURE)
        if protocol == PROTOCOL_SINGLE_FUTURE and state_name == "playing"
        else None
    )
    broadcast = state.create_broadcast(
        _new_broadcast_id(),
        current_user_name,
        current_client.get("clientId"),
        participant_ids,
        queue_song_ids,
        current_index if queue_song_ids else None,
        position_ms,
        state_name,
        control_policy,
        current_client.get("clientId"),
        effective_at_server_ms=effective_at_server_ms,
        playback_context_id=playback_context_id,
    )
    _sync_broadcast_playback_context(broadcast)

    for participant_id in participant_ids:
        participant = state.get_client(
            participant_id,
            user_name=current_user_name,
        )
        if participant is None:
            continue
        state.update_broadcast_participant_state(
            broadcast["broadcastId"],
            participant_id,
            participant.get("sessionId"),
            {
                "state": state_name,
                "trackId": broadcast.get("trackId"),
                "positionMs": position_ms,
            },
            online=True,
        )

    _send_ack(
        request_id,
        {
            "started": True,
            "broadcastId": broadcast["broadcastId"],
            "participants": list(broadcast.get("participants") or []),
            "skippedClientIds": skipped_client_ids,
            "broadcast": broadcast,
            "protocolPath": protocol,
        },
    )
    _broadcast_to_participants(
        broadcast,
        "broadcast.start",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
        extra_payload={"autoPlay": auto_play, "serverStartAt": None, "protocolPath": protocol},
    )
    return broadcast


def _handle_broadcast_status(current_user_name, current_client, payload, request_id):
    if current_client is None:
        raise PermissionError("Register the device before requesting broadcast status")
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _send_ack(request_id, _build_broadcast_status_payload(broadcast))
    _broadcast_status_to_requester(broadcast)
    return broadcast


def _handle_broadcast_queue_sync(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    base_version = _get_broadcast_base_control_version(payload)

    queue_song_ids = payload.get("queueSongIds")
    current_index = payload.get("currentIndex", 0)
    position_ms = payload.get("positionMs", 0)
    _validate_broadcast_queue(queue_song_ids, current_index, position_ms)

    state_name = "stopped" if not queue_song_ids else broadcast.get("state") or "stopped"
    updated = _update_active_broadcast_state(
        broadcast["broadcastId"],
        current_client.get("clientId"),
        queue_song_ids=queue_song_ids,
        current_index=current_index,
        position_ms=position_ms,
        state_name=state_name,
        expected_version=base_version,
        increment_queue_revision=True,
    )
    _send_ack(request_id, {"updated": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.queue.sync",
        "state",
        current_client.get("clientId"),
        request_id=request_id,
    )
    return updated


def _handle_broadcast_play_item(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    base_version = _get_broadcast_base_control_version(payload)

    queue_index = payload.get("queueIndex")
    if not _is_int(queue_index) or queue_index < 0:
        raise ValueError("queueIndex must be a non-negative integer")
    queue_song_ids = broadcast.get("queueSongIds") or []
    if queue_index >= len(queue_song_ids):
        raise ValueError("queueIndex is out of bounds")

    position_ms = payload.get("positionMs", 0)
    if not _is_non_negative_int(position_ms):
        raise ValueError("positionMs must be a non-negative integer")
    _ensure_broadcast_base_control_version_current(broadcast, base_version)

    protocol = _select_playback_protocol(
        broadcast.get("participants") or [],
        user_name=current_user_name,
    )
    if protocol == PROTOCOL_TWO_PHASE:
        prepare_payload = {
            "broadcastId": broadcast["broadcastId"],
            "timelineId": broadcast.get("timelineId") or f"broadcast:{broadcast['broadcastId']}",
            "ownerClientId": broadcast.get("ownerClientId"),
            "sourceClientId": current_client.get("clientId"),
            "participants": list(broadcast.get("participants") or []),
            "queueSongIds": list(queue_song_ids),
            "currentIndex": queue_index,
            "trackId": queue_song_ids[queue_index],
            "positionMs": position_ms,
            "updatedByClientId": current_client.get("clientId"),
            "queueIndex": queue_index,
            "expectedVersion": base_version,
            "controlVersion": broadcast.get("controlVersion", broadcast.get("version", 0)) + 1,
        }
        if broadcast.get("playbackContextId") is not None:
            prepare_payload["playbackContextId"] = broadcast.get("playbackContextId")
        return _create_broadcast_prepare(
            "broadcast.playItem",
            current_user_name,
            current_client,
            broadcast.get("participants") or [],
            request_id,
            request.sid,
            prepare_payload,
        )

    effective_at_server_ms = (
        _effective_at_server_ms(PROTOCOL_SINGLE_FUTURE)
        if protocol == PROTOCOL_SINGLE_FUTURE
        else None
    )
    updated = _update_active_broadcast_state(
        broadcast["broadcastId"],
        current_client.get("clientId"),
        current_index=queue_index,
        position_ms=position_ms,
        state_name="playing",
        expected_version=base_version,
        effective_at_server_ms=effective_at_server_ms,
    )
    _send_ack(request_id, {"updated": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.playItem",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
        extra_payload={"queueIndex": queue_index, "protocolPath": protocol},
    )
    return updated


def _handle_broadcast_play(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    queue_song_ids = broadcast.get("queueSongIds") or []
    current_index = broadcast.get("currentIndex", 0)
    if not queue_song_ids:
        raise ValueError("broadcast.play requires a non-empty queue")
    if not _is_int(current_index) or current_index < 0 or current_index >= len(queue_song_ids):
        raise ValueError("broadcast.play requires a valid currentIndex")

    expected_version = _get_optional_broadcast_base_control_version(payload)
    _ensure_broadcast_base_control_version_current(broadcast, expected_version)
    protocol = _select_playback_protocol(
        broadcast.get("participants") or [],
        user_name=current_user_name,
    )
    if protocol == PROTOCOL_TWO_PHASE:
        prepare_payload = {
            "broadcastId": broadcast["broadcastId"],
            "timelineId": broadcast.get("timelineId") or f"broadcast:{broadcast['broadcastId']}",
            "ownerClientId": broadcast.get("ownerClientId"),
            "sourceClientId": current_client.get("clientId"),
            "participants": list(broadcast.get("participants") or []),
            "queueSongIds": list(queue_song_ids),
            "currentIndex": current_index,
            "trackId": queue_song_ids[current_index],
            "positionMs": broadcast.get("positionMs", 0),
            "updatedByClientId": current_client.get("clientId"),
            "expectedVersion": expected_version,
            "controlVersion": broadcast.get("controlVersion", broadcast.get("version", 0)) + 1,
        }
        if broadcast.get("playbackContextId") is not None:
            prepare_payload["playbackContextId"] = broadcast.get("playbackContextId")
        return _create_broadcast_prepare(
            "broadcast.play",
            current_user_name,
            current_client,
            broadcast.get("participants") or [],
            request_id,
            request.sid,
            prepare_payload,
        )

    effective_at_server_ms = (
        _effective_at_server_ms(PROTOCOL_SINGLE_FUTURE)
        if protocol == PROTOCOL_SINGLE_FUTURE
        else None
    )
    updated = _update_active_broadcast_state(
        broadcast["broadcastId"],
        current_client.get("clientId"),
        state_name="playing",
        expected_version=expected_version,
        effective_at_server_ms=effective_at_server_ms,
    )
    _send_ack(request_id, {"updated": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.play",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
        extra_payload={"protocolPath": protocol},
    )
    return updated


def _handle_broadcast_pause(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    position_ms = payload.get("positionMs")
    if position_ms is None:
        position_ms = _estimate_broadcast_position_ms(broadcast)
    if not _is_non_negative_int(position_ms):
        raise ValueError("positionMs must be a non-negative integer")

    updated = _update_active_broadcast_state(
        broadcast["broadcastId"],
        current_client.get("clientId"),
        position_ms=position_ms,
        state_name="paused",
        expected_version=_get_optional_broadcast_base_control_version(payload),
    )
    _send_ack(request_id, {"updated": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.pause",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
    )
    return updated


def _handle_broadcast_seek(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    position_ms = payload.get("positionMs")
    if not _is_non_negative_int(position_ms):
        raise ValueError("positionMs must be a non-negative integer")

    updated = _update_active_broadcast_state(
        broadcast["broadcastId"],
        current_client.get("clientId"),
        position_ms=position_ms,
        expected_version=_get_optional_broadcast_base_control_version(payload),
    )
    _send_ack(request_id, {"updated": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.seek",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
    )
    return updated


def _handle_broadcast_stop(current_user_name, current_client, payload, request_id):
    broadcast = _get_broadcast_from_payload(current_user_name, payload)
    _require_broadcast_control(current_client, broadcast)
    try:
        updated = state.stop_broadcast(
            broadcast["broadcastId"],
            current_client.get("clientId"),
            expected_version=_get_optional_broadcast_base_control_version(payload),
        )
    except BroadcastInactiveError as exc:
        raise ValueError(str(exc))
    except BroadcastVersionMismatchError as exc:
        raise BroadcastConflictError(
            "Broadcast control version conflict",
            current_version=exc.current_version,
            current_control_version=exc.current_control_version,
        )
    if updated is None:
        raise LookupError("Broadcast not found")
    _supersede_prepares_for_timeline(
        updated.get("timelineId") or f"broadcast:{broadcast['broadcastId']}"
    )
    _sync_broadcast_playback_context(updated)
    _send_ack(request_id, {"stopped": True, "broadcast": updated})
    _broadcast_to_participants(
        updated,
        "broadcast.stop",
        "command",
        current_client.get("clientId"),
        request_id=request_id,
    )
    return updated


def _strict_terminal_drain_allowed(
    user_name,
    current_client,
    action,
    payload,
):
    if action not in {"broadcast.status", "broadcast.feedback"}:
        return False
    persisted = getPersistentBroadcastState(payload.get("broadcastId"), include_ledger=False)
    if persisted is not None:
        snapshot = persisted["snapshot"]
        if (
            persisted["userName"] != user_name
            or persisted["playbackContextId"]
            != payload.get("playbackContextId")
            or snapshot["lifecycleState"] != "stopped"
        ):
            return False
        client_id = current_client.get("clientId")
        if action == "broadcast.status":
            return client_id in {
                snapshot["ownerClientId"],
                snapshot["authorityClientId"],
                *snapshot["participants"],
            }
        return any(
            participant["clientId"] == client_id
            and participant["deviceSessionId"]
            == current_client.get("deviceSessionId")
            and participant["restorePending"]
            for participant in persisted.get("participantStates", ())
        )
    return any(
        recovery["broadcastId"] == payload.get("broadcastId")
        and recovery["playbackContextId"]
        == payload.get("playbackContextId")
        for recovery in listTerminalRecoveries(
            user_name,
            current_client.get("clientId"),
            current_client.get("deviceSessionId"),
        )
    )


def _handle_broadcast_action(current_user_name, current_client, action, payload, request_id):
    strict_v2 = _is_strict_playback_context_v2(current_client)
    if action == "broadcast.feedback" and not strict_v2:
        raise CapabilityRequiredError(
            "broadcast.feedback requires strict-v2 Broadcast"
        )
    if strict_v2:
        if (
            not _client_supports(current_client, CAPABILITY_SUPPORTS_BROADCAST)
            and not _strict_terminal_drain_allowed(
                current_user_name,
                current_client,
                action,
                payload,
            )
        ):
            raise CapabilityRequiredError("strict-v2 client does not support Broadcast")
        _reject_session_id_for_strict_v2(payload, strict_v2=True)
        if action != "broadcast.start" and not payload.get("playbackContextId"):
            raise ValueError(f"{action} requires a non-empty playbackContextId")
        strict_handlers = {
            "broadcast.start": _handle_strict_broadcast_start,
            "broadcast.status": _handle_strict_broadcast_status,
            "broadcast.feedback": _handle_strict_broadcast_feedback,
            "broadcast.playItem": _handle_strict_broadcast_play_item,
            "broadcast.play": _handle_strict_broadcast_play,
            "broadcast.pause": _handle_strict_broadcast_pause,
            "broadcast.seek": _handle_strict_broadcast_seek,
            "broadcast.stop": _handle_strict_broadcast_stop,
        }
        handler = strict_handlers.get(action)
        if handler is None:
            return None
        return handler(
            current_user_name,
            current_client,
            payload,
            request_id,
        )
    if action == "broadcast.start":
        return _handle_broadcast_start(current_user_name, current_client, payload, request_id)
    if action == "broadcast.status":
        return _handle_broadcast_status(current_user_name, current_client, payload, request_id)
    if action == "broadcast.queue.sync":
        return _handle_broadcast_queue_sync(current_user_name, current_client, payload, request_id)
    if action == "broadcast.playItem":
        return _handle_broadcast_play_item(current_user_name, current_client, payload, request_id)
    if action == "broadcast.play":
        return _handle_broadcast_play(current_user_name, current_client, payload, request_id)
    if action == "broadcast.pause":
        return _handle_broadcast_pause(current_user_name, current_client, payload, request_id)
    if action == "broadcast.seek":
        return _handle_broadcast_seek(current_user_name, current_client, payload, request_id)
    if action == "broadcast.stop":
        return _handle_broadcast_stop(current_user_name, current_client, payload, request_id)
    return None


def _validate_queue_play_item(target_client_id, payload):
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("queue.playItem requires a non-empty sessionId")

    queue_index = payload.get("queueIndex")
    if not isinstance(queue_index, int):
        raise ValueError("queue.playItem requires queueIndex as an integer")
    if queue_index < 0:
        raise ValueError("queue.playItem requires queueIndex >= 0")

    client_id = payload.get("clientId")
    if client_id is not None:
        if not isinstance(client_id, str) or not client_id:
            raise ValueError("queue.playItem clientId must be a non-empty string")
        if client_id != target_client_id:
            raise ValueError("queue.playItem clientId must match targetClientId")


def _validate_player_request_state(payload):
    session_id = payload.get("sessionId")
    if session_id is not None and (not isinstance(session_id, str) or not session_id):
        raise ValueError("player.requestState sessionId must be a non-empty string")

    for field_name in (
        "includePlayback",
        "includeSessionQueue",
        "includeLocalQueue",
        "includeReadyState",
    ):
        field_value = payload.get(field_name)
        if field_value is not None and not isinstance(field_value, bool):
            raise ValueError(f"player.requestState {field_name} must be a boolean")


def _follow_start_replay_or_conflict(
    current_user_name,
    follower_client_id,
    follower_device_session_id,
    source_playback_context_id,
    start_fingerprint,
):
    existing = getFollowSafetyLeaseForFollower(
        current_user_name,
        follower_client_id,
        follower_device_session_id,
    )
    if existing is None:
        return None
    if (
        existing["sourcePlaybackContextId"] == source_playback_context_id
        and existing["startRequestFingerprint"] == start_fingerprint
    ):
        return existing
    raise FollowConflictError(
        "Follower already has another Follow safety lease",
        existing["suspendedPlaybackContextId"],
    )


def _follow_replay_relationship(lease):
    return {
        "followerClientId": lease["followerClientId"],
        "followerSessionId": lease["followerDeviceSessionId"],
        "sourceClientId": lease["sourceAuthorityClientId"],
        "sourceSessionId": None,
        "sourcePlaybackContextId": lease["sourcePlaybackContextId"],
        "userName": lease["userName"],
        "active": lease["phase"] == "active",
    }


def _restore_follow_live_state(lease, sid):
    relationship = state.start_follow_relationship(
        lease["followerClientId"],
        lease["followerDeviceSessionId"],
        lease["sourceAuthorityClientId"],
        None,
        lease["userName"],
        source_playback_context_id=lease["sourcePlaybackContextId"],
    )
    state.subscribe_playback_context(
        sid,
        lease["sourcePlaybackContextId"],
    )
    return relationship


def _resume_follow_replay(
    current_user_name,
    follower_client_id,
    follower_device_session_id,
    source_playback_context_id,
    start_fingerprint,
    sid,
    replay,
):
    lifecycle_keys = tuple(
        sorted(
            {
                (current_user_name, follower_client_id),
                (
                    current_user_name,
                    replay["sourceAuthorityClientId"],
                ),
            }
        )
    )
    context_ids = (
        replay["sourcePlaybackContextId"],
        replay["suspendedPlaybackContextId"],
    )
    with strictPhysicalGenerationLockSet(lifecycle_keys):
        with _ordinary_control_dispatch_barrier_set(context_ids):
            current_replay = _follow_start_replay_or_conflict(
                current_user_name,
                follower_client_id,
                follower_device_session_id,
                source_playback_context_id,
                start_fingerprint,
            )
            if current_replay is None:
                return None, None
            follower_generation = state.get_current_physical_generation(
                current_user_name,
                follower_client_id,
                follower_device_session_id,
                expected_sid=sid,
            )
            if follower_generation is None:
                raise PermissionError(
                    "Follower physical generation is unavailable"
                )

            def validate_generation(_lease):
                _require_follow_generation_player(
                    current_user_name,
                    follower_generation,
                    (
                        CAPABILITY_PLAYBACK_CONTEXT_V2,
                        CAPABILITY_EFFECTIVE_AT,
                        CAPABILITY_CAN_PLAY,
                        CAPABILITY_CAN_PAUSE,
                        CAPABILITY_CAN_SEEK,
                        CAPABILITY_SUPPORTS_FOLLOW,
                    ),
                    current_replay["suspendedPlaybackContextId"],
                )

            try:
                lease = resumeFollowSafetyLease(
                    current_user_name,
                    follower_client_id,
                    follower_device_session_id,
                    follower_generation["connectionNonce"],
                    follower_generation["connectionEpoch"],
                    source_playback_context_id,
                    start_fingerprint,
                    _server_time_ms(),
                    pre_mutation_validator=validate_generation,
                )
            except FollowSafetyLeaseConflictError as exc:
                raise FollowConflictError(
                    str(exc),
                    exc.playback_context_id
                    or current_replay["suspendedPlaybackContextId"],
                ) from exc
            if lease is None:
                return None, None
            relationship = _restore_follow_live_state(lease, sid)
            return lease, relationship


def _follow_connection_generation(client_info, session_info):
    if client_info is None or session_info is None:
        return None
    values = {
        "userName": client_info.get("userName"),
        "clientId": client_info.get("clientId"),
        "deviceSessionId": client_info.get("deviceSessionId"),
        "connectionNonce": session_info.get("connectionNonce"),
        "connectionEpoch": session_info.get("connectionEpoch"),
    }
    if not all(
        isinstance(values[field_name], str) and values[field_name]
        for field_name in (
            "userName",
            "clientId",
            "deviceSessionId",
            "connectionNonce",
        )
    ) or type(values["connectionEpoch"]) is not int or values[
        "connectionEpoch"
    ] != 1:
        return None
    return values


def _profile_connection_lifecycle_keys(client_info, session_info):
    generation = _follow_connection_generation(client_info, session_info)
    if generation is None:
        return ()
    keys = {
        _physical_generation_key(
            generation["userName"],
            generation["clientId"],
        )
    }
    for handoff in _active_handoffs_for_generation(generation):
        keys.update(_handoff_lifecycle_keys(handoff))
    return tuple(sorted(key for key in keys if key is not None))


def _mark_follow_connection_unavailable(client_info, session_info):
    generation = _follow_connection_generation(client_info, session_info)
    if generation is None:
        return []
    leases = listFollowSafetyLeasesForPhysicalGeneration(
        generation["userName"],
        generation["clientId"],
        generation["deviceSessionId"],
        generation["connectionNonce"],
        generation["connectionEpoch"],
    )
    if not leases:
        return []
    context_ids = tuple(
        sorted(
            {
                context_id
                for lease in leases
                for context_id in (
                    lease["sourcePlaybackContextId"],
                    lease["suspendedPlaybackContextId"],
                )
            }
        )
    )
    with _ordinary_control_dispatch_barrier_set(context_ids):
        updated = markFollowConnectionUnavailable(
            generation["userName"],
            generation["clientId"],
            generation["deviceSessionId"],
            generation["connectionNonce"],
            generation["connectionEpoch"],
            _server_time_ms(),
        )
    if any(
        lease["followerClientId"] == generation["clientId"]
        and lease["followerDeviceSessionId"]
        == generation["deviceSessionId"]
        for lease in leases
    ):
        state.deactivate_follow_relationships_for_follower(
            generation["clientId"]
        )
    return updated


def _mark_profile_connection_unavailable(client_info, session_info):
    generation = _follow_connection_generation(client_info, session_info)
    follow_transitions = _mark_follow_connection_unavailable(
        client_info,
        session_info,
    )
    handoff_transitions = (
        [] if generation is None else _settle_handoffs_for_generation(generation)
    )
    return follow_transitions, handoff_transitions


def _prune_stale_profile_clients(stale_after_seconds):
    handoff_transitions = []

    def transition_profiles(client_info, session_info):
        _follow, handoffs = _mark_profile_connection_unavailable(
            client_info,
            session_info,
        )
        handoff_transitions.extend(handoffs)

    removed = state.prune_stale_clients(
        stale_after_seconds,
        pre_remove_callback=transition_profiles,
        lifecycle_key_resolver=_profile_connection_lifecycle_keys,
    )
    _emit_handoff_terminal_outcomes(
        handoff_transitions,
        "playback.handoff.cancel",
    )
    return removed


def _sweep_follow_safety_leases(
    now_ms: Optional[int] = None,
) -> List[Dict[str, object]]:
    transitions = sweepFollowSafetyLeaseDeadlines(
        _server_time_ms() if now_ms is None else now_ms
    )
    for transition in transitions:
        if transition["reason"] not in (
            "followerReconnectExpired",
            "sourceClosed",
            "sourceRecoveryExpired",
        ):
            continue
        lease = transition["lease"]
        state.remove_follow_relationship(lease["followerClientId"])
    return transitions


def _require_follow_generation_player(
    current_user_name,
    generation,
    required_capabilities,
    playback_context_id,
    source=False,
):
    if not state.matches_current_physical_generation(
        generation["userName"],
        generation["clientId"],
        generation["deviceSessionId"],
        generation["sid"],
        generation["connectionNonce"],
        generation["connectionEpoch"],
    ):
        if source:
            raise PlaybackAuthorityOfflineError(
                "Follow source physical generation changed"
            )
        raise PermissionError("Follower physical generation changed")
    if not socketio.server.manager.is_connected(
        generation["sid"],
        namespace="/emo",
    ):
        if source:
            raise PlaybackAuthorityOfflineError("Follow source is offline")
        raise PermissionError("Follower Socket is unavailable")
    try:
        eligibility = requireEffectiveAtPlayer(
            state,
            current_user_name,
            generation["clientId"],
            now_ms=_server_time_ms(),
            require_broadcast=False,
            required_capabilities=required_capabilities,
        )
    except EffectiveAtEligibilityError as exc:
        if exc.reason == "capability_required":
            raise CapabilityRequiredError(str(exc)) from exc
        if source and exc.reason == "offline":
            raise PlaybackAuthorityOfflineError(str(exc)) from exc
        raise FollowConflictError(str(exc), playback_context_id) from exc
    if (
        eligibility["clockGate"].get("connectionNonce")
        != generation["connectionNonce"]
    ):
        raise FollowConflictError(
            "Follow clock gate belongs to another physical generation",
            playback_context_id,
        )
    return eligibility["client"]


def _validate_follow_start_transaction(
    current_user_name,
    source_context,
    source_fact,
    suspended_context,
    suspended_fact,
    follower_generation,
    source_generation,
):
    source_playback_context_id = source_context["playbackContextId"]
    suspended_playback_context_id = suspended_context["playbackContextId"]
    if (
        source_context.get("authorityClientId") != source_generation["clientId"]
        or source_context.get("authorityDeviceSessionId")
        != source_generation["deviceSessionId"]
    ):
        raise FollowConflictError(
            "Follow source authority binding changed",
            source_playback_context_id,
        )
    if (
        suspended_context.get("authorityClientId")
        != follower_generation["clientId"]
        or suspended_context.get("authorityDeviceSessionId")
        != follower_generation["deviceSessionId"]
    ):
        raise FollowConflictError(
            "Follow suspended authority binding changed",
            suspended_playback_context_id,
        )

    _require_follow_generation_player(
        current_user_name,
        follower_generation,
        (
            CAPABILITY_PLAYBACK_CONTEXT_V2,
            CAPABILITY_EFFECTIVE_AT,
            CAPABILITY_CAN_PLAY,
            CAPABILITY_CAN_PAUSE,
            CAPABILITY_CAN_SEEK,
            CAPABILITY_SUPPORTS_FOLLOW,
        ),
        suspended_playback_context_id,
    )
    _require_follow_generation_player(
        current_user_name,
        source_generation,
        (
            CAPABILITY_PLAYBACK_CONTEXT_V2,
            CAPABILITY_EFFECTIVE_AT,
        ),
        source_playback_context_id,
        source=True,
    )
    if source_fact.get("connectionNonce") != source_generation["connectionNonce"]:
        raise FollowConflictError(
            "Follow source fact belongs to another physical generation",
            source_playback_context_id,
        )
    if (
        suspended_fact.get("connectionNonce")
        != follower_generation["connectionNonce"]
        or suspended_fact.get("isAuthority") is not True
    ):
        raise FollowConflictError(
            "Follow suspended fact belongs to another physical generation",
            suspended_playback_context_id,
        )
    try:
        validateBroadcastSourceState(
            source_context,
            source_fact,
            now_ms=_server_time_ms(),
            has_unsettled_controls=False,
            require_playing=False,
        )
    except EffectiveAtEligibilityError as exc:
        if exc.reason == "queue_required":
            raise PlaybackContextQueueRequiredError(dict(source_context)) from exc
        raise FollowConflictError(
            str(exc),
            source_playback_context_id,
        ) from exc


def _handle_follow_start(current_user_name, current_client, payload, request_id, sid):
    if current_client is None:
        raise PermissionError("Register the device before starting follow playback")

    strict_v2 = _is_strict_playback_context_v2(current_client)
    if strict_v2 or _is_follow_context_payload(payload):
        if not strict_v2:
            raise CapabilityRequiredError("Follow requires strict-v2 PlaybackContext")
        _reject_session_id_for_strict_v2(payload, strict_v2)
        if not _client_supports(current_client, CAPABILITY_SUPPORTS_FOLLOW):
            raise CapabilityRequiredError("strict-v2 client does not support Follow")
        if not _has_role(current_client, "player"):
            raise CapabilityRequiredError("Follow requires the player role")
        for capability in (
            CAPABILITY_PLAYBACK_CONTEXT_V2,
            CAPABILITY_EFFECTIVE_AT,
            CAPABILITY_CAN_PLAY,
            CAPABILITY_CAN_PAUSE,
            CAPABILITY_CAN_SEEK,
        ):
            if not _client_supports(current_client, capability):
                raise CapabilityRequiredError(
                    "Follow requires %s" % capability
                )
        source_playback_context_id = payload.get("sourcePlaybackContextId")
        if not isinstance(source_playback_context_id, str) or not source_playback_context_id:
            raise ValueError("follow.start requires a non-empty sourcePlaybackContextId")
        device_session_id = _resolve_v2_device_session_id(
            payload,
            current_client,
            strict_v2=strict_v2,
        )
        if not isinstance(device_session_id, str) or not device_session_id:
            raise ValueError("follow.start requires a non-empty deviceSessionId")
        if strict_v2 and device_session_id != current_client.get("deviceSessionId"):
            raise PermissionError("deviceSessionId does not match the registered device")
        follower_client_id = current_client.get("clientId")
        _require_broadcast_pair_action_allowed(
            current_user_name,
            follower_client_id,
            device_session_id,
        )
        start_fingerprint = request_fingerprint(
            "command",
            "follow.start",
            payload,
        )
        replay = _follow_start_replay_or_conflict(
            current_user_name,
            follower_client_id,
            device_session_id,
            source_playback_context_id,
            start_fingerprint,
        )
        if replay is not None:
            lease, relationship = _resume_follow_replay(
                current_user_name,
                follower_client_id,
                device_session_id,
                source_playback_context_id,
                start_fingerprint,
                sid,
                replay,
            )
            if lease is not None:
                _send_ack(request_id, lease["startAck"])
                return relationship

        source_context = _get_existing_playback_context(
            source_playback_context_id,
            current_user_name,
        )
        if source_context is None:
            raise LookupError("Playback context not found")
        _ensure_playback_context_for_user(source_context, current_user_name)
        _ensure_playback_context_active(source_context)
        source_client_id = source_context.get("authorityClientId")
        source_device_session_id = source_context.get(
            "authorityDeviceSessionId"
        )
        if not isinstance(source_client_id, str) or not source_client_id:
            raise FollowConflictError(
                "Follow source authority is unavailable",
                source_playback_context_id,
            )
        if (
            not isinstance(source_device_session_id, str)
            or not source_device_session_id
        ):
            raise FollowConflictError(
                "Follow source authority device is unavailable",
                source_playback_context_id,
            )

        suspended_bindings = listActivePlaybackContextBindings(
            current_user_name,
            follower_client_id,
            device_session_id,
        )
        if len(suspended_bindings) != 1:
            raise FollowConflictError(
                "Follower requires one exact active suspended Context",
                (
                    suspended_bindings[0]["playbackContextId"]
                    if suspended_bindings
                    else None
                ),
            )
        suspended_playback_context_id = suspended_bindings[0][
            "playbackContextId"
        ]
        lifecycle_keys = tuple(
            sorted(
                {
                    (current_user_name, follower_client_id),
                    (current_user_name, source_client_id),
                }
            )
        )
        with strictPhysicalGenerationLockSet(lifecycle_keys):
            with _ordinary_control_dispatch_barrier_set(
                (
                    source_playback_context_id,
                    suspended_playback_context_id,
                )
            ):
                replay = _follow_start_replay_or_conflict(
                    current_user_name,
                    follower_client_id,
                    device_session_id,
                    source_playback_context_id,
                    start_fingerprint,
                )
                if replay is not None:
                    follower_generation = (
                        state.get_current_physical_generation(
                            current_user_name,
                            follower_client_id,
                            device_session_id,
                            expected_sid=sid,
                        )
                    )
                    if follower_generation is None:
                        raise PermissionError(
                            "Follower physical generation is unavailable"
                        )
                    try:
                        lease = resumeFollowSafetyLease(
                            current_user_name,
                            follower_client_id,
                            device_session_id,
                            follower_generation["connectionNonce"],
                            follower_generation["connectionEpoch"],
                            source_playback_context_id,
                            start_fingerprint,
                            _server_time_ms(),
                            pre_mutation_validator=lambda _lease: (
                                _require_follow_generation_player(
                                    current_user_name,
                                    follower_generation,
                                    (
                                        CAPABILITY_PLAYBACK_CONTEXT_V2,
                                        CAPABILITY_EFFECTIVE_AT,
                                        CAPABILITY_CAN_PLAY,
                                        CAPABILITY_CAN_PAUSE,
                                        CAPABILITY_CAN_SEEK,
                                        CAPABILITY_SUPPORTS_FOLLOW,
                                    ),
                                    replay["suspendedPlaybackContextId"],
                                )
                            ),
                        )
                    except FollowSafetyLeaseConflictError as exc:
                        raise FollowConflictError(
                            str(exc),
                            exc.playback_context_id
                            or replay["suspendedPlaybackContextId"],
                        ) from exc
                    created = False
                    relationship = _restore_follow_live_state(lease, sid)
                else:
                    current_source_context = getPlaybackContextStateForUser(
                        source_playback_context_id,
                        current_user_name,
                    )
                    current_suspended_context = getPlaybackContextStateForUser(
                        suspended_playback_context_id,
                        current_user_name,
                    )
                    if (
                        current_source_context is None
                        or current_source_context.get("lifecycle") != "active"
                    ):
                        raise FollowConflictError(
                            "Follow source Context is unavailable",
                            source_playback_context_id,
                        )
                    if (
                        current_suspended_context is None
                        or current_suspended_context.get("lifecycle") != "active"
                    ):
                        raise FollowConflictError(
                            "Follow suspended Context is unavailable",
                            suspended_playback_context_id,
                        )
                    if (
                        current_source_context.get("authorityClientId")
                        != source_client_id
                        or current_source_context.get(
                            "authorityDeviceSessionId"
                        )
                        != source_device_session_id
                    ):
                        raise FollowConflictError(
                            "Follow source authority changed",
                            source_playback_context_id,
                        )
                    if (
                        current_suspended_context.get("authorityClientId")
                        != follower_client_id
                        or current_suspended_context.get(
                            "authorityDeviceSessionId"
                        )
                        != device_session_id
                    ):
                        raise FollowConflictError(
                            "Follow suspended authority changed",
                            suspended_playback_context_id,
                        )
                    follower_generation = state.get_current_physical_generation(
                        current_user_name,
                        follower_client_id,
                        device_session_id,
                        expected_sid=sid,
                    )
                    if follower_generation is None:
                        raise PermissionError(
                            "Follower physical generation is unavailable"
                        )
                    source_generation = state.get_current_physical_generation(
                        current_user_name,
                        source_client_id,
                        source_device_session_id,
                    )
                    if source_generation is None:
                        raise PlaybackAuthorityOfflineError(
                            "Follow source authority is offline"
                        )
                    if (
                        follower_generation["clientId"]
                        == source_generation["clientId"]
                        and follower_generation["deviceSessionId"]
                        == source_generation["deviceSessionId"]
                    ):
                        raise FollowConflictError(
                            "Follow source and follower exact pair must differ",
                            source_playback_context_id,
                        )
                    _require_broadcast_pair_action_allowed(
                        current_user_name,
                        follower_generation["clientId"],
                        follower_generation["deviceSessionId"],
                    )
                    try:
                        lease, created = createFollowSafetyLease(
                            user_name=current_user_name,
                            follower_client_id=follower_generation["clientId"],
                            follower_device_session_id=follower_generation[
                                "deviceSessionId"
                            ],
                            follower_connection_nonce=follower_generation[
                                "connectionNonce"
                            ],
                            follower_connection_epoch=follower_generation[
                                "connectionEpoch"
                            ],
                            source_playback_context_id=(
                                source_playback_context_id
                            ),
                            source_authority_client_id=source_generation[
                                "clientId"
                            ],
                            source_authority_device_session_id=(
                                source_generation["deviceSessionId"]
                            ),
                            source_connection_nonce=source_generation[
                                "connectionNonce"
                            ],
                            source_connection_epoch=source_generation[
                                "connectionEpoch"
                            ],
                            suspended_playback_context_id=(
                                suspended_playback_context_id
                            ),
                            suspended_authority_client_id=(
                                follower_generation["clientId"]
                            ),
                            suspended_authority_device_session_id=(
                                follower_generation["deviceSessionId"]
                            ),
                            suspended_connection_nonce=follower_generation[
                                "connectionNonce"
                            ],
                            suspended_connection_epoch=follower_generation[
                                "connectionEpoch"
                            ],
                            start_request_fingerprint=start_fingerprint,
                            server_time_ms=_server_time_ms(),
                            pre_mutation_validator=(
                                lambda source, source_fact, suspended, suspended_fact: (
                                    _validate_follow_start_transaction(
                                        current_user_name,
                                        source,
                                        source_fact,
                                        suspended,
                                        suspended_fact,
                                        follower_generation,
                                        source_generation,
                                    )
                                )
                            ),
                        )
                    except FollowSafetyLeaseConflictError as exc:
                        raise FollowConflictError(
                            str(exc),
                            exc.playback_context_id
                            or suspended_playback_context_id,
                        ) from exc
                    relationship = _follow_replay_relationship(lease)
                    if created:
                        relationship = state.start_follow_relationship(
                            follower_generation["clientId"],
                            follower_generation["deviceSessionId"],
                            source_generation["clientId"],
                            None,
                            current_user_name,
                            source_playback_context_id=(
                                source_playback_context_id
                            ),
                        )
                        state.subscribe_playback_context(
                            sid,
                            source_playback_context_id,
                        )
        _send_ack(request_id, lease["startAck"])
        return relationship

    source_client_id = payload.get("sourceClientId") or payload.get("followSourceClientId")
    if not isinstance(source_client_id, str) or not source_client_id:
        raise ValueError("follow.start requires a non-empty sourceClientId")
    if source_client_id == current_client.get("clientId"):
        raise ValueError("follow.start sourceClientId cannot be the current client")

    source_client = state.get_client(
        source_client_id,
        user_name=current_user_name,
    )
    if source_client is None:
        raise LookupError("Follow source client is offline")
    if source_client.get("userName") != current_user_name:
        raise PermissionError("Cross-user follow is not allowed")

    source_session_id = (
        payload.get("sourceSessionId")
        or payload.get("followSessionId")
        or payload.get("sessionId")
        or source_client.get("sessionId")
    )
    if not isinstance(source_session_id, str) or not source_session_id:
        raise ValueError("follow.start requires a non-empty sourceSessionId")
    if source_client.get("sessionId") != source_session_id:
        raise ValueError("follow.start sourceSessionId must match the source client")

    relationship = state.start_follow_relationship(
        current_client.get("clientId"),
        current_client.get("sessionId"),
        source_client_id,
        source_session_id,
        current_user_name,
    )
    subscriptions = state.subscribe_session(sid, source_session_id)
    _send_ack(
        request_id,
        {"relationship": relationship, "subscriptions": subscriptions},
    )
    _push_session_snapshot(sid, source_session_id)
    return relationship


def _handle_follow_stop(current_client, payload, request_id, sid):
    if current_client is None:
        raise PermissionError("Register the device before stopping follow playback")

    strict_v2 = _is_strict_playback_context_v2(current_client)
    if strict_v2 or _is_follow_context_payload(payload):
        _reject_session_id_for_strict_v2(payload, strict_v2)
        source_playback_context_id = payload.get("sourcePlaybackContextId")
        if source_playback_context_id is None:
            source_playback_context_id = payload.get("playbackContextId")
        if not isinstance(source_playback_context_id, str) or not source_playback_context_id:
            raise ValueError(
                "follow.stop requires a non-empty sourcePlaybackContextId"
            )
        user_name = current_client.get("userName")
        follower_client_id = current_client.get("clientId")
        follower_device_session_id = current_client.get("deviceSessionId")
        relationship = state.get_follow_relationship(current_client.get("clientId"))
        if (
            relationship is not None
            and relationship.get("sourcePlaybackContextId")
            != source_playback_context_id
        ):
            raise FollowConflictError(
                "Follow relationship targets another playback context"
            )
        lease = getFollowSafetyLeaseForFollower(
            user_name,
            follower_client_id,
            follower_device_session_id,
        )
        if (
            lease is not None
            and lease["sourcePlaybackContextId"]
            != source_playback_context_id
        ):
            raise FollowConflictError(
                "Follow safety lease targets another playback context",
                lease["suspendedPlaybackContextId"],
            )
        if lease is not None:
            lifecycle_keys = tuple(
                sorted(
                    {
                        (user_name, follower_client_id),
                        (user_name, lease["sourceAuthorityClientId"]),
                    }
                )
            )
            context_ids = (
                lease["sourcePlaybackContextId"],
                lease["suspendedPlaybackContextId"],
            )
            with strictPhysicalGenerationLockSet(lifecycle_keys):
                with _ordinary_control_dispatch_barrier_set(context_ids):
                    current_lease = getFollowSafetyLeaseForFollower(
                        user_name,
                        follower_client_id,
                        follower_device_session_id,
                    )
                    if (
                        current_lease is not None
                        and current_lease["sourcePlaybackContextId"]
                        != source_playback_context_id
                    ):
                        raise FollowConflictError(
                            "Follow safety lease targets another playback context",
                            current_lease["suspendedPlaybackContextId"],
                        )
                    follower_generation = (
                        state.get_current_physical_generation(
                            user_name,
                            follower_client_id,
                            follower_device_session_id,
                            expected_sid=sid,
                        )
                    )
                    if follower_generation is None:
                        raise PermissionError(
                            "Follow stop physical generation is unavailable"
                        )

                    def validate_stop_generation(current):
                        if (
                            current["followerClientId"]
                            != follower_generation["clientId"]
                            or current["followerDeviceSessionId"]
                            != follower_generation["deviceSessionId"]
                            or not state.matches_current_physical_generation(
                                follower_generation["userName"],
                                follower_generation["clientId"],
                                follower_generation["deviceSessionId"],
                                follower_generation["sid"],
                                follower_generation["connectionNonce"],
                                follower_generation["connectionEpoch"],
                            )
                        ):
                            raise PermissionError(
                                "Follow stop physical generation changed"
                            )

                    try:
                        stopped_lease = stopFollowSafetyLease(
                            user_name,
                            follower_client_id,
                            follower_device_session_id,
                            source_playback_context_id,
                            request_fingerprint(
                                "command",
                                "follow.stop",
                                payload,
                            ),
                            _server_time_ms(),
                            pre_mutation_validator=(
                                validate_stop_generation
                            ),
                        )
                    except FollowSafetyLeaseConflictError as exc:
                        raise FollowConflictError(
                            str(exc),
                            exc.playback_context_id
                            or lease["suspendedPlaybackContextId"],
                        ) from exc
                    relationship = state.remove_follow_relationship(
                        follower_client_id
                    )
                    if relationship is None and stopped_lease is not None:
                        relationship = _follow_replay_relationship(
                            stopped_lease
                        )
                    state.unsubscribe_playback_context(
                        sid,
                        source_playback_context_id,
                    )
        else:
            relationship = state.remove_follow_relationship(
                follower_client_id
            )
            state.unsubscribe_playback_context(
                sid,
                source_playback_context_id,
            )

        _send_ack(request_id)
        return relationship

    relationship = state.stop_follow_relationship(current_client.get("clientId"))
    session_id = payload.get("sourceSessionId") or payload.get("followSessionId") or payload.get("sessionId")
    if session_id is None and relationship is not None:
        session_id = relationship.get("sourceSessionId")

    subscriptions = []
    if session_id:
        if not isinstance(session_id, str):
            raise ValueError("follow.stop sessionId must be a string")
        subscriptions = state.unsubscribe_session(sid, session_id)
    else:
        subscriptions = state.unsubscribe_session(sid)

    _send_ack(
        request_id,
        {"relationship": relationship, "subscriptions": subscriptions},
    )
    return relationship


def _resolve_local_queue_owner(current_user_name, current_client, payload):
    if current_client is None:
        raise PermissionError("Register the device before updating local queue")

    if "sessionId" in payload:
        session_id = payload.get("sessionId")
    else:
        session_id = current_client.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("queue.local.set requires a non-empty sessionId")

    if "clientId" in payload:
        owner_client_id = payload.get("clientId")
    else:
        owner_client_id = current_client.get("clientId")
    if not isinstance(owner_client_id, str) or not owner_client_id:
        raise ValueError("queue.local.set clientId must be a non-empty string")

    owner_client = state.get_client(
        owner_client_id,
        user_name=current_user_name,
    )
    if owner_client is None:
        if state.get_client(owner_client_id) is not None:
            raise PermissionError("Cross-user local queue update is not allowed")
        raise LookupError("Local queue client is offline")
    if owner_client.get("userName") != current_user_name:
        raise PermissionError("Cross-user local queue update is not allowed")
    if owner_client.get("sessionId") != session_id:
        raise ValueError("queue.local.set clientId must belong to sessionId")

    return session_id, owner_client_id


def _validate_local_queue_target(current_user_name, target_client_id):
    if not isinstance(target_client_id, str) or not target_client_id:
        raise ValueError("targetClientId must be a non-empty string")

    target_client = state.get_client(
        target_client_id,
        user_name=current_user_name,
    )
    if target_client is None:
        if state.get_client(target_client_id) is not None:
            raise PermissionError("Cross-user local queue routing is not allowed")
        raise LookupError("Target client is offline")
    if target_client.get("userName") != current_user_name:
        raise PermissionError("Cross-user local queue routing is not allowed")


def _build_ready_complete_payload(current_client, payload):
    if current_client is None:
        raise PermissionError("Register the device before sending ready signal")

    session_id = payload.get("sessionId") or current_client.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("queue.ready.complete requires a non-empty sessionId")

    queue_type = payload.get("queueType")
    if queue_type not in ("session", "local"):
        raise ValueError("queueType must be either 'session' or 'local'")

    queue_song_ids = payload.get("queueSongIds")
    if not isinstance(queue_song_ids, list):
        raise ValueError("queueSongIds must be a list")
    if not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids):
        raise ValueError("queueSongIds must contain non-empty strings")

    current_client_id = current_client.get("clientId")
    ready_payload = {
        "sessionId": session_id,
        "queueType": queue_type,
        "queueSongIds": list(queue_song_ids),
        "sourceClientId": current_client_id,
    }

    if queue_type == "local":
        client_id = payload.get("clientId") or current_client_id
        if not isinstance(client_id, str) or not client_id:
            raise ValueError("queue.ready.complete local queue requires a non-empty clientId")
        if client_id != current_client_id:
            raise ValueError("queue.ready.complete clientId must match the current device")
        ready_payload["clientId"] = client_id

    return ready_payload


def _handle_playback_ready(
    current_client,
    payload,
    request_id,
    request_sid=None,
    _handoff_lifecycle_locked=False,
):
    if current_client is None:
        raise PermissionError("Register the device before sending playback ready")

    strict_v2 = _is_strict_playback_context_v2(current_client)
    payload_device_session_id = payload.get("deviceSessionId")
    if strict_v2:
        if not isinstance(payload_device_session_id, str) or not payload_device_session_id:
            raise ValueError(
                "Strict playback.ready requires a non-empty deviceSessionId"
            )
        if payload_device_session_id != current_client.get("deviceSessionId"):
            raise PermissionError(
                "playback.ready deviceSessionId must match the current physical device"
            )

    prepare_id = payload.get("prepareId")
    if not isinstance(prepare_id, str) or not prepare_id:
        raise ValueError("playback.ready requires a non-empty prepareId")

    ready = payload.get("ready")
    if not isinstance(ready, bool):
        raise ValueError("playback.ready ready must be a boolean")

    payload_client_id = payload.get("clientId")
    current_client_id = current_client.get("clientId")
    if payload_client_id is not None and payload_client_id != current_client_id:
        raise PermissionError("playback.ready clientId must match the current device")

    prepare = state.get_prepare(prepare_id)
    allow_restore_pending_cleanup = (
        strict_v2
        and ready is False
        and payload.get("errorCode") == "restore_in_progress"
    )
    if prepare is None:
        if strict_v2:
            handoff_id = payload.get("handoffId")
            handoff = (
                getPlaybackHandoff(handoff_id)
                if isinstance(handoff_id, str) and handoff_id
                else None
            )
            if handoff is None or handoff.get("prepareId") != prepare_id:
                raise LookupError("Playback prepare not found")
            if payload.get("playbackContextId") != handoff.get(
                "playbackContextId"
            ):
                raise ValueError(
                    "playback.ready playbackContextId does not match handoff"
                )
            if current_client_id != handoff.get("targetClientId"):
                raise PermissionError(
                    "playback.ready sender is not the handoff target"
                )
            if current_client.get("deviceSessionId") != handoff.get(
                "targetDeviceSessionId"
            ):
                raise PermissionError(
                    "playback.ready device does not match handoff target"
                )
            if payload_device_session_id != handoff.get("targetDeviceSessionId"):
                raise PermissionError(
                    "playback.ready payload device does not match frozen target"
                )
            if not _handoff_lifecycle_locked:
                with _locked_handoff_lifecycle(handoff_id):
                    return _handle_playback_ready(
                        current_client,
                        payload,
                        request_id,
                        request_sid=request_sid,
                        _handoff_lifecycle_locked=True,
                    )
            handoff = getPlaybackHandoff(handoff_id)
            if handoff is None or handoff.get("prepareId") != prepare_id:
                raise LookupError("Playback prepare not found")
            _source_generation, target_generation = (
                _require_current_handoff_generations(
                handoff,
                target_expected_sid=request_sid,
                require_source=handoff.get("status")
                in HANDOFF_NONTERMINAL_STATUSES,
                )
            )
            if payload_device_session_id != target_generation["deviceSessionId"]:
                raise PermissionError(
                    "playback.ready payload device does not match current target generation"
                )
            _require_broadcast_pair_action_allowed(
                handoff["userName"],
                target_generation["clientId"],
                target_generation["deviceSessionId"],
                allow_restore_pending_cleanup=(
                    allow_restore_pending_cleanup
                ),
            )
            _require_broadcast_fence_action_allowed(
                handoff["userName"],
                getBroadcastFenceForContext(
                    handoff["userName"],
                    handoff["playbackContextId"],
                ),
                allow_restore_pending_cleanup=(
                    allow_restore_pending_cleanup
                ),
            )
            if allow_restore_pending_cleanup:
                terminal_result = terminateStrictPlaybackHandoff(
                    handoff["playbackContextId"],
                    handoff["handoffId"],
                    handoff["userName"],
                    "failed",
                    error_code="restore_in_progress",
                    error_message=payload.get("errorMessage"),
                    expected_generation_role="target",
                    expected_device_session_id=target_generation[
                        "deviceSessionId"
                    ],
                    expected_connection_nonce=target_generation[
                        "connectionNonce"
                    ],
                    expected_connection_epoch=target_generation[
                        "connectionEpoch"
                    ],
                    allow_restore_pending_cleanup=True,
                )
                if terminal_result is None:
                    raise LookupError("Playback handoff not found")
                handoff, _transitioned = terminal_result
                state.update_playback_handoff(
                    handoff["handoffId"],
                    status=handoff["status"],
                    error_code=handoff.get("errorCode"),
                    error_message=handoff.get("errorMessage"),
                )
            return handoff
        _send_ack(request_id, {"ignored": True, "prepareId": prepare_id})
        return None
    commit_payload = prepare.get("commitPayload") or {}
    if strict_v2:
        if prepare.get("action") != "playback.handoff.start":
            raise PermissionError("Strict playback.ready requires a handoff prepare")
        if payload.get("playbackContextId") != commit_payload.get(
            "playbackContextId"
        ):
            raise ValueError("playback.ready playbackContextId does not match prepare")
        payload_handoff_id = payload.get("handoffId")
        if payload_handoff_id != commit_payload.get("handoffId"):
            raise ValueError("playback.ready handoffId does not match prepare")
        if current_client_id != commit_payload.get("targetClientId"):
            raise PermissionError("playback.ready sender is not the handoff target")
        if current_client.get("deviceSessionId") != commit_payload.get(
            "targetDeviceSessionId"
        ):
            raise PermissionError("playback.ready device does not match handoff target")
        if payload_device_session_id != commit_payload.get("targetDeviceSessionId"):
            raise PermissionError(
                "playback.ready payload device does not match frozen prepare target"
            )
        handoff = getPlaybackHandoff(commit_payload.get("handoffId"))
        if handoff is None:
            raise LookupError("Playback handoff not found")
        if payload_device_session_id != handoff.get("targetDeviceSessionId"):
            raise PermissionError(
                "playback.ready payload device does not match frozen handoff target"
            )
        if not _handoff_lifecycle_locked:
            with _locked_handoff_lifecycle(handoff["handoffId"]):
                return _handle_playback_ready(
                    current_client,
                    payload,
                    request_id,
                    request_sid=request_sid,
                    _handoff_lifecycle_locked=True,
                )
        handoff = getPlaybackHandoff(commit_payload.get("handoffId"))
        if handoff is None:
            raise LookupError("Playback handoff not found")
        _source_generation, target_generation = (
            _require_current_handoff_generations(
            handoff,
            target_expected_sid=request_sid,
            require_source=handoff.get("status")
            in ("preparing", "ready", "committed", "committing"),
            )
        )
        if payload_device_session_id != target_generation["deviceSessionId"]:
            raise PermissionError(
                "playback.ready payload device does not match current target generation"
            )
        _require_broadcast_pair_action_allowed(
            handoff["userName"],
            target_generation["clientId"],
            target_generation["deviceSessionId"],
            allow_restore_pending_cleanup=allow_restore_pending_cleanup,
        )
        _require_broadcast_fence_action_allowed(
            handoff["userName"],
            getBroadcastFenceForContext(
                handoff["userName"],
                handoff["playbackContextId"],
            ),
            allow_restore_pending_cleanup=allow_restore_pending_cleanup,
        )
        if allow_restore_pending_cleanup and prepare.get("status") == "preparing":
            terminal_result = terminateStrictPlaybackHandoff(
                handoff["playbackContextId"],
                handoff["handoffId"],
                handoff["userName"],
                "failed",
                error_code="restore_in_progress",
                error_message=payload.get("errorMessage"),
                expected_generation_role="target",
                expected_device_session_id=target_generation[
                    "deviceSessionId"
                ],
                expected_connection_nonce=target_generation[
                    "connectionNonce"
                ],
                expected_connection_epoch=target_generation[
                    "connectionEpoch"
                ],
                allow_restore_pending_cleanup=True,
            )
            if terminal_result is None:
                raise LookupError("Playback handoff not found")
            handoff, _transitioned = terminal_result
            state.finish_prepare_if_preparing(prepare_id, "failed")
            state.update_playback_handoff(
                handoff["handoffId"],
                status=handoff["status"],
                error_code=handoff.get("errorCode"),
                error_message=handoff.get("errorMessage"),
            )
            return handoff

    if prepare.get("status") != "preparing":
        if not strict_v2:
            _send_ack(
                request_id,
                {
                    "ignored": True,
                    "prepareId": prepare_id,
                    "status": prepare.get("status"),
                },
            )
        return prepare

    control_version = payload.get("controlVersion")
    if (
        control_version is not None
        and control_version != prepare.get("controlVersion")
    ):
        raise ValueError("playback.ready controlVersion does not match prepare")

    updated_prepare = state.update_prepare_ready(
        prepare_id,
        current_client_id,
        ready,
    )
    if updated_prepare is None:
        raise PermissionError("playback.ready sender is not a prepare target")
    if updated_prepare.get("status") != "preparing":
        _send_ack(
            request_id,
            {
                "ignored": True,
                "prepareId": prepare_id,
                "status": updated_prepare.get("status"),
            },
        )
        return updated_prepare

    if (
        not ready
        and current_client_id in set(updated_prepare.get("requiredClientIds") or [])
    ):
        terminal_status = "failed" if strict_v2 else "aborted"
        aborted_prepare = state.finish_prepare_if_preparing(
            prepare_id,
            terminal_status,
        )
        if aborted_prepare is None:
            latest_prepare = state.get_prepare(prepare_id) or updated_prepare
            if not strict_v2:
                _send_ack(
                    request_id,
                    {
                        "ignored": True,
                        "prepareId": prepare_id,
                        "status": latest_prepare.get("status"),
                    },
                )
            return latest_prepare
        _update_handoff_for_prepare(
            aborted_prepare,
            terminal_status,
            error_code=payload.get("errorCode") or "prepare_failed",
            error_message=payload.get("errorMessage"),
            post_commit_action="playback.ready" if strict_v2 else None,
            post_commit_request_id=request_id,
        )
        if not strict_v2:
            _send_ack(
                request_id,
                {"ready": False, "prepareId": prepare_id, "status": "aborted"},
            )
        return aborted_prepare

    committed = None
    if _prepare_ready_to_commit(updated_prepare):
        committed = _commit_prepare(
            updated_prepare,
            post_commit_request_id=request_id,
            _handoff_lifecycle_locked=_handoff_lifecycle_locked,
        )
    if not strict_v2:
        _send_ack(
            request_id,
            {
                "ready": ready,
                "prepareId": prepare_id,
                "status": "committed" if committed is not None else "preparing",
            },
        )
    return committed or updated_prepare


def _get_or_restore_playback_context(playback_context_id):
    context = state.get_playback_context(playback_context_id)
    if context is not None:
        return context

    persisted_context = getPlaybackContextState(playback_context_id)
    if persisted_context is not None:
        return state.restore_playback_context(playback_context_id, persisted_context)

    legacy_queue = getQueueState(playback_context_id)
    if legacy_queue is None:
        return None
    return state.restore_playback_context(
        playback_context_id,
        {
            "playbackContextId": playback_context_id,
            "userName": legacy_queue.get("userName"),
            "authorityClientId": legacy_queue.get("sourceClientId"),
            "originClientId": legacy_queue.get("sourceClientId"),
            "queueSongIds": legacy_queue.get("queueSongIds") or [],
            "currentIndex": legacy_queue.get("currentIndex", 0),
            "positionMs": legacy_queue.get("positionMs", 0),
            "queueRevision": legacy_queue.get("queueRevision", 1),
            "controlVersion": legacy_queue.get("controlVersion", 1),
            "version": legacy_queue.get("version", 1),
            "epoch": legacy_queue.get("epoch", 1),
            "serverUpdatedAtMs": legacy_queue.get("serverUpdatedAtMs"),
        },
    )


def _get_existing_playback_context(playback_context_id, user_name=None):
    context = state.get_playback_context(playback_context_id)
    if context is not None and (
        user_name is None or context.get("userName") == user_name
    ):
        return context

    persisted_context = (
        getPlaybackContextState(playback_context_id)
        if user_name is None
        else getPlaybackContextStateForUser(playback_context_id, user_name)
    )
    if persisted_context is not None:
        return state.restore_playback_context(playback_context_id, persisted_context)

    return None


def _ensure_playback_context_for_user(context, user_name):
    context_user_name = context.get("userName")
    if context_user_name is not None and context_user_name != user_name:
        raise LookupError("Playback context not found")

    authority_client_id = context.get("authorityClientId")
    authority_client = state.get_client(authority_client_id, user_name=user_name)
    if authority_client is not None and authority_client.get("userName") != user_name:
        raise LookupError("Playback context not found")


def _ensure_playback_context_active(context):
    if context.get("lifecycle") == "closed":
        raise PlaybackContextClosedError(context)


def _validate_playback_context_queue_payload(payload):
    queue_song_ids = payload.get("queueSongIds")
    if queue_song_ids is None:
        queue_song_ids = []
    if not isinstance(queue_song_ids, list):
        raise ValueError("queueSongIds must be a list")
    if not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids):
        raise ValueError("queueSongIds must contain non-empty strings")

    current_index = payload.get("currentIndex", 0)
    position_ms = payload.get("positionMs", 0)
    if not _is_int(current_index):
        raise ValueError("currentIndex must be an integer")
    if not _is_int(position_ms):
        raise ValueError("positionMs must be an integer")
    if queue_song_ids:
        if current_index < 0 or current_index >= len(queue_song_ids):
            raise ValueError("currentIndex is out of bounds")
        if position_ms < 0:
            raise ValueError("positionMs must be >= 0")
    elif current_index != 0 or position_ms != 0:
        raise ValueError("empty queue must use currentIndex=0 and positionMs=0")

    return queue_song_ids, current_index, position_ms


def _normalize_v2_playback_update_payload(
    payload,
    playback_context=None,
    authoritative=False,
):
    normalized = dict(payload)
    if "state" in normalized:
        state_name = normalized.get("state")
        if not isinstance(state_name, str) or not state_name:
            raise ValueError("playback.update state must be a non-empty string")
    if "trackId" in normalized:
        track_id = normalized.get("trackId")
        if track_id is not None and (
            not isinstance(track_id, str) or not track_id
        ):
            raise ValueError("playback.update trackId must be null or a non-empty string")
    if "positionMs" in normalized and not _is_non_negative_int(
        normalized.get("positionMs")
    ):
        raise ValueError("playback.update positionMs must be a non-negative integer")
    if "currentIndex" in normalized:
        current_index = normalized.get("currentIndex")
        if not _is_int(current_index) or current_index < 0:
            raise ValueError("playback.update currentIndex must be a non-negative integer")
    if "queueSongIds" in normalized:
        queue_song_ids = normalized.get("queueSongIds")
        if not isinstance(queue_song_ids, list):
            raise ValueError("playback.update queueSongIds must be a list")
        if not all(
            isinstance(song_id, str) and song_id
            for song_id in queue_song_ids
        ):
            raise ValueError(
                "playback.update queueSongIds must contain non-empty strings"
            )

    if playback_context is None:
        queue_song_ids = normalized.get("queueSongIds")
        current_index = normalized.get("currentIndex")
        if queue_song_ids is not None and current_index is not None:
            if queue_song_ids and current_index >= len(queue_song_ids):
                raise ValueError("playback.update currentIndex is out of bounds")
            if not queue_song_ids and current_index != 0:
                raise ValueError("empty queue must use currentIndex=0")
        return normalized

    queue_song_ids = list(
        normalized.get(
            "queueSongIds",
            playback_context.get("queueSongIds") or [],
        )
    )
    current_index = normalized.get(
        "currentIndex",
        playback_context.get("currentIndex", 0),
    )
    if not _is_int(current_index) or current_index < 0:
        raise ValueError("playback.update currentIndex must be a non-negative integer")
    if queue_song_ids:
        if current_index >= len(queue_song_ids):
            raise ValueError("playback.update currentIndex is out of bounds")
        expected_track_id = queue_song_ids[current_index]
    else:
        if current_index != 0:
            raise ValueError("empty queue must use currentIndex=0")
        expected_track_id = None

    if authoritative:
        if "trackId" in normalized and normalized.get("trackId") != expected_track_id:
            raise ValueError("playback.update trackId does not match context queue")
        if "queueSongIds" in normalized or "currentIndex" in normalized:
            normalized.setdefault("trackId", expected_track_id)
    return normalized


def _build_playback_context_status_payload(playback_context):
    playback_context_id = playback_context.get("playbackContextId")
    user_name = playback_context.get("userName")
    with strictPlaybackContextLockSet((playback_context_id,)):
        snapshot = getPlaybackContextWithDeviceStates(
            playback_context_id, user_name=user_name,
        )
        if snapshot is None:
            raise LookupError("Playback context not found")
        playback_context = snapshot["playbackContext"]
        _ensure_playback_context_for_user(playback_context, user_name)
        _ensure_playback_context_active(playback_context)
        device_states_by_client_id = {
            item["sourceClientId"]: item for item in snapshot["deviceStates"]
        }
        for device_state in state.list_device_playback_states(playback_context_id):
            client_id = (
                device_state.get("clientId")
                or device_state.get("sourceClientId")
                or device_state.get("ownerClientId")
            )
            device_session_id = device_state.get("deviceSessionId")
            context_epoch = device_state.get("contextEpoch", device_state.get("epoch"))
            generation = state.get_current_physical_generation(
                user_name, client_id, device_session_id,
            )
            runtime_nonce = device_state.get(
                "_connectionNonce", device_state.get("connectionNonce"),
            )
            runtime_connection_epoch = device_state.get(
                "_connectionEpoch", device_state.get("connectionEpoch"),
            )
            if (
                generation is None
                or device_state.get("userName", user_name) != user_name
                or type(context_epoch) is not int
                or context_epoch != playback_context["epoch"]
                or runtime_nonce != generation["connectionNonce"]
                or type(runtime_connection_epoch) is not int
                or runtime_connection_epoch != generation["connectionEpoch"]
            ):
                continue
            previous = device_states_by_client_id.get(client_id)
            if (
                previous is not None
                and previous.get("deviceSessionId") == device_session_id
                and previous.get("_connectionNonce", previous.get("connectionNonce")) == runtime_nonce
            ):
                # Ordinary SQLite facts persist the physical nonce but may omit
                # the strict-v2 connection epoch, which is always 1 on registration.
                previous_epoch = previous.get("_connectionEpoch", previous.get("connectionEpoch", 1))

                def sequence(value):
                    return tuple(
                        value.get(key) if type(value.get(key)) is int else 0
                        for key in ("appliedControlVersion", "clientSeq")
                    )
                if (
                    type(previous_epoch) is int
                    and previous_epoch == runtime_connection_epoch
                    and sequence(device_state) < sequence(previous)
                ):
                    continue
            device_states_by_client_id[client_id] = device_state
        device_states = list(device_states_by_client_id.values())
    serialized_device_states = [
        serializeDevicePlaybackStateV2(device_state)
        for device_state in device_states
    ]
    serialized_device_states = sorted(
        (
            device_state
            for device_state in serialized_device_states
            if device_state is not None
        ),
        key=lambda device_state: device_state["clientId"],
    )
    return {
        "playbackContext": serializePlaybackContextV2(playback_context),
        "deviceStates": serialized_device_states,
    }


def _push_playback_context_snapshot(sid, playback_context):
    _emit_message(
        _build_message(
            "state",
            "playback.context.status",
            _build_playback_context_status_payload(playback_context),
        ),
        sid,
    )


def _handle_playback_context_ensure(
    current_user_name,
    current_client,
    payload,
    request_id,
    sid,
):
    if current_client is None:
        raise PermissionError("Register the device before ensuring playback context")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    device_session_id = _resolve_v2_device_session_id(
        payload,
        current_client,
        strict_v2=True,
    )
    if not isinstance(device_session_id, str) or not device_session_id:
        raise ValueError("playback.context.ensure requires a non-empty deviceSessionId")
    if not _has_role(current_client, "player"):
        raise PermissionError("Only a player can ensure a playback context")
    if not _client_supports(current_client, CAPABILITY_CAN_PLAY):
        raise CapabilityRequiredError("playback.context.ensure requires canPlay")
    if device_session_id != current_client.get("deviceSessionId"):
        raise PermissionError("deviceSessionId does not match the registered device")

    queue_song_ids, current_index, position_ms = _validate_playback_context_queue_payload(
        payload
    )
    ensure_result = ensureStrictPlaybackContextState(
        current_user_name,
        current_client.get("clientId"),
        device_session_id,
        queue_song_ids,
        current_index if queue_song_ids else None,
        position_ms,
        payload["state"],
    )
    playback_context, _mutated = ensure_result
    playback_context_id = playback_context["playbackContextId"]
    _ensure_playback_context_for_user(playback_context, current_user_name)
    playback_context = state.restore_playback_context(
        playback_context_id,
        playback_context,
    )
    state.subscribe_playback_context(sid, playback_context_id)
    _send_direct_response(
        "state",
        "playback.context.ensure",
        request_id,
        serializePlaybackContextV2(playback_context),
    )
    if len(ensure_result.affected_authority_pairs) > 1:
        settled_prepares = (
            _settle_active_context_prepares_for_authority_change(
                playback_context_id,
                playback_context["controlVersion"],
            )
        )
        for canonical_result in settled_prepares:
            _run_post_commit_push(
                "playback.context.ensure",
                request_id,
                lambda result=canonical_result: _broadcast_context_prepared(
                    current_user_name,
                    playback_context_id,
                    result,
                    include_sids=(sid,),
                ),
            )
    if ensure_result.binding_mutated:
        _run_post_commit_push(
            "playback.context.ensure",
            request_id,
            lambda: _broadcast_playback_context_bindings_changed(
                current_user_name,
                ensure_result.affected_authority_pairs,
            ),
        )
    return playback_context


def _build_context_prepared_message(canonical_result):
    return _build_message(
        "event",
        "playback.context.prepared",
        canonical_result,
    )


def _broadcast_context_prepared(
    user_name,
    playback_context_id,
    canonical_result,
    include_sids=(),
):
    message = _build_context_prepared_message(canonical_result)
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    target_sids.update(include_sids)
    for target_sid in sorted(target_sids):
        try:
            _emit_message(message, target_sid)
        except Exception:
            logger.exception(
                "Failed to emit playback.context.prepared context=%s sid=%s",
                playback_context_id,
                target_sid,
            )


def _settle_active_context_prepares_for_authority_change(
    playback_context_id,
    control_version,
):
    settled_results = []
    for prepare in listActivePlaybackPrepareTransactions(playback_context_id):
        canonical_result = {
            "playbackContextId": playback_context_id,
            "intentId": prepare["intentId"],
            "ready": False,
            "errorCode": "authority_changed",
            "controlVersion": control_version,
        }
        try:
            settled, changed = settlePlaybackPrepareTransaction(
                playback_context_id,
                prepare["epoch"],
                prepare["intentId"],
                "failed",
                canonical_result,
                _server_time_ms(),
                error_code="authority_changed",
            )
        except PlaybackPrepareTransactionConflictError:
            continue
        if changed:
            settled_results.append(settled["canonicalResult"])
    return settled_results


def _settle_active_context_prepares_ready(
    playback_context_id,
    epoch,
    control_version,
):
    settled_results = []
    for prepare in listActivePlaybackPrepareTransactions(
        playback_context_id,
        epoch=epoch,
    ):
        canonical_result = {
            "playbackContextId": playback_context_id,
            "intentId": prepare["intentId"],
            "ready": True,
            "controlVersion": control_version,
        }
        try:
            settled, changed = settlePlaybackPrepareTransaction(
                playback_context_id,
                epoch,
                prepare["intentId"],
                "ready",
                canonical_result,
                _server_time_ms(),
            )
        except PlaybackPrepareTransactionConflictError:
            continue
        if changed:
            settled_results.append(settled["canonicalResult"])
    return settled_results


def _last_applied_control_version(playback_context, authority_client_id):
    device_state = getDevicePlaybackState(
        playback_context["playbackContextId"],
        authority_client_id,
    )
    if (
        device_state is not None
        and device_state.get("contextEpoch") == playback_context.get("epoch")
        and isinstance(device_state.get("appliedControlVersion"), int)
        and device_state["appliedControlVersion"] >= 1
    ):
        return device_state["appliedControlVersion"]
    return 1


def _control_watchdog_key(
    playback_context_id: str,
    epoch: int,
    command_control_version: int,
) -> Tuple[str, int, int]:
    return (
        playback_context_id,
        epoch,
        command_control_version,
    )


def _reset_control_watchdog_runtime() -> int:
    global _control_watchdog_generation
    with _control_watchdog_lock:
        _control_watchdog_generation += 1
        _control_watchdog_tokens.clear()
        return _control_watchdog_generation


def _control_watchdog_is_active(
    key: Optional[Tuple[str, int, int]],
    generation: int,
    token: Optional[object] = None,
) -> bool:
    with _control_watchdog_lock:
        if generation != _control_watchdog_generation:
            return False
        if token is None:
            return True
        return _control_watchdog_tokens.get(key) is token


def _cancel_control_watchdog(
    playback_context_id: str,
    epoch: int,
    command_control_version: int,
) -> None:
    key = _control_watchdog_key(
        playback_context_id,
        epoch,
        command_control_version,
    )
    with _control_watchdog_lock:
        _control_watchdog_tokens.pop(key, None)


def _start_control_watchdog(transaction: Dict[str, object]) -> None:
    key = _control_watchdog_key(
        transaction["playbackContextId"],
        transaction["epoch"],
        transaction["commandControlVersion"],
    )
    token = object()
    with _control_watchdog_lock:
        generation = _control_watchdog_generation
        _control_watchdog_tokens[key] = token
    socketio.start_background_task(
        _expire_control_transaction_later,
        transaction["playbackContextId"],
        transaction["epoch"],
        transaction["commandControlVersion"],
        generation,
        token,
    )


def _settle_control_transactions_unknown(
    transactions: Iterable[Dict[str, object]],
    emit: bool,
    terminal_at_ms: Optional[int] = None,
    lifecycle_locked: bool = False,
) -> List[Dict[str, object]]:
    settled = []
    settled_for_emit = []
    ordered = sorted(
        transactions,
        key=lambda item: (
            item["playbackContextId"],
            item["epoch"],
            item["commandControlVersion"],
        ),
    )
    for pending in ordered:
        lifecycle_context = (
            strictPhysicalGenerationLockSet(_control_lifecycle_keys(pending))
            if not lifecycle_locked
            else nullcontext()
        )
        with lifecycle_context:
            with _ordinary_control_dispatch_barrier(
                pending["playbackContextId"]
            ):
                playback_context = getPlaybackContextState(
                    pending["playbackContextId"]
                )
                persisted_pending = getPlaybackControlTransaction(
                    pending["playbackContextId"],
                    pending["epoch"],
                    pending["commandControlVersion"],
                )
                if persisted_pending is None:
                    _cancel_control_watchdog(
                        pending["playbackContextId"],
                        pending["epoch"],
                        pending["commandControlVersion"],
                    )
                    continue
                if persisted_pending.get("status") != "pending":
                    _cancel_control_watchdog(
                        pending["playbackContextId"],
                        pending["epoch"],
                        pending["commandControlVersion"],
                    )
                    continue
                pending = persisted_pending
                applied_control_version = pending.get("appliedControlVersion")
                if applied_control_version is None:
                    applied_control_version = (
                        _last_applied_control_version(
                            playback_context,
                            pending["authorityClientId"],
                        )
                        if playback_context is not None
                        else 1
                    )
                actual_terminal_at_ms = _server_time_ms()
                if terminal_at_ms is not None:
                    actual_terminal_at_ms = max(
                        actual_terminal_at_ms,
                        terminal_at_ms,
                    )
                eligible_at_ms = pending.get("executionEligibleAtMs")
                if eligible_at_ms is not None:
                    actual_terminal_at_ms = max(
                        actual_terminal_at_ms,
                        eligible_at_ms,
                    )
                try:
                    settlement = settlePlaybackControlTransaction(
                        pending["playbackContextId"],
                        pending["epoch"],
                        pending["commandControlVersion"],
                        "failed",
                        actual_terminal_at_ms,
                        error_code="execution_unknown",
                        applied_control_version=applied_control_version,
                    )
                    transaction, changed = settlement
                except PlaybackControlTransactionConflictError:
                    _cancel_control_watchdog(
                        pending["playbackContextId"],
                        pending["epoch"],
                        pending["commandControlVersion"],
                    )
                    continue
        _cancel_control_watchdog(
            pending["playbackContextId"],
            pending["epoch"],
            pending["commandControlVersion"],
        )
        if not changed:
            continue
        settled.append((transaction, playback_context))
        settled_for_emit.append((transaction, playback_context))
        for dependent in settlement.dependency_settlements:
            _cancel_control_watchdog(
                dependent["playbackContextId"],
                dependent["epoch"],
                dependent["commandControlVersion"],
            )
            settled_for_emit.append((dependent, playback_context))
    if emit:
        for transaction, playback_context in settled_for_emit:
            if playback_context is not None:
                _broadcast_control_settled(transaction, playback_context)
    return [transaction for transaction, _playback_context in settled]


def _settle_authority_connection_controls_unknown(
    user_name: Optional[str],
    authority_client_id: Optional[str],
    authority_device_session_id: Optional[str],
    routed_connection_nonce: Optional[str],
    lifecycle_locked: bool = False,
) -> List[Dict[str, object]]:
    if not all(
        isinstance(value, str) and value
        for value in (
            user_name,
            authority_client_id,
            authority_device_session_id,
            routed_connection_nonce,
        )
    ):
        return []
    pending = listPendingPlaybackControlTransactionsForAuthorityConnection(
        user_name,
        authority_client_id,
        authority_device_session_id,
        routed_connection_nonce,
    )
    return _settle_control_transactions_unknown(
        pending,
        emit=True,
        lifecycle_locked=lifecycle_locked,
    )


def _sweep_expired_control_transactions(
    now_ms: Optional[int] = None,
) -> List[Dict[str, object]]:
    now_ms = _server_time_ms() if now_ms is None else now_ms
    return _settle_control_transactions_unknown(
        listExpiredPlaybackControlTransactions(now_ms),
        emit=True,
        terminal_at_ms=now_ms,
    )


def _is_database_connection_exhausted(error: BaseException) -> bool:
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in visited:
            continue
        visited.add(identity)
        if current.args and current.args[0] == 1040:
            return True
        for nested in (current.__cause__, current.__context__):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False


def _run_control_watchdog_sweep_step(callback, failure_message):
    try:
        return callback()
    except Exception as exc:
        if _is_database_connection_exhausted(exc):
            raise
        logger.exception(failure_message)
        return None


def _sweep_broadcast_authority_disconnects() -> None:
    terminal_broadcasts = sweepBroadcastAuthorityDisconnectDeadlines()
    for terminal_broadcast in terminal_broadcasts:
        _emit_r18_broadcast_projection(terminal_broadcast)


def _run_control_watchdog_sweep_round() -> None:
    with connection_scope(reuse=True):
        _run_control_watchdog_sweep_step(
            _sweep_permanent_device_decommissions,
            "Strict permanent device decommission sweep failed",
        )
        _run_control_watchdog_sweep_step(
            _sweep_expired_control_transactions,
            "Strict playback control watchdog sweep failed",
        )
        _run_control_watchdog_sweep_step(
            sweepBroadcastFeedbackDeadlines,
            "Strict Broadcast feedback deadline sweep failed",
        )
        _run_control_watchdog_sweep_step(
            _sweep_broadcast_authority_disconnects,
            "Strict Broadcast source timeout sweep failed",
        )
        _run_control_watchdog_sweep_step(
            _sweep_follow_safety_leases,
            "Strict Follow safety lease sweep failed",
        )
        _run_control_watchdog_sweep_step(
            compactExpiredBroadcastStates,
            "Strict Broadcast terminal compaction failed",
        )


def _control_watchdog_sweep_later(generation: int) -> None:
    delay_seconds = 1
    backoff_index = 0
    while _control_watchdog_is_active(None, generation):
        socketio.sleep(delay_seconds)
        if not _control_watchdog_is_active(None, generation):
            return
        try:
            _run_control_watchdog_sweep_round()
        except Exception as exc:
            if not _is_database_connection_exhausted(exc):
                logger.exception("Strict control watchdog sweep round failed")
                delay_seconds = 1
                backoff_index = 0
                continue
            delay_seconds = _CONTROL_WATCHDOG_DB_BACKOFF_SECONDS[
                min(
                    backoff_index,
                    len(_CONTROL_WATCHDOG_DB_BACKOFF_SECONDS) - 1,
                )
            ]
            backoff_index += 1
            logger.warning(
                "Strict control watchdog database connection exhausted; "
                "retrying full sweep in %s seconds",
                delay_seconds,
            )
            continue
        delay_seconds = 1
        backoff_index = 0


def _matching_control_generation_sid(
    transaction,
    client_field,
    device_field,
    nonce_field,
    epoch_field,
):
    user_name = transaction.get("userName")
    client_id = transaction.get(client_field)
    device_session_id = transaction.get(device_field)
    nonce = transaction.get(nonce_field)
    connection_epoch = transaction.get(epoch_field)
    if not all(
        isinstance(value, str) and value
        for value in (user_name, client_id, device_session_id, nonce)
    ) or type(connection_epoch) is not int or connection_epoch != 1:
        return None
    generation = state.get_current_physical_generation(
        user_name,
        client_id,
        device_session_id,
    )
    if generation is None or (
        generation["connectionNonce"] != nonce
        or generation["connectionEpoch"] != connection_epoch
    ):
        return None
    if not socketio.server.manager.is_connected(
        generation["sid"],
        namespace="/emo",
    ):
        return None
    return generation["sid"]


def _control_settled_payload(transaction, playback_context):
    error_code = transaction.get("errorCode")
    if error_code not in {"dependency_failed", "execution_unknown"}:
        raise ValueError("Control transaction has no server-only settlement")
    for field_name in (
        "playbackContextId",
        "requestingClientId",
        "requestingDeviceSessionId",
    ):
        if not isinstance(transaction.get(field_name), str) or not transaction[
            field_name
        ]:
            raise ValueError(
                "Control transaction is missing wire settlement identity"
            )
    payload = {
        "playbackContextId": transaction["playbackContextId"],
        "epoch": transaction["epoch"],
        "commandControlVersion": transaction["commandControlVersion"],
        "status": "failed",
        "errorCode": error_code,
        "controlVersion": playback_context["controlVersion"],
        "appliedControlVersion": transaction.get("appliedControlVersion")
        or _last_applied_control_version(
            playback_context,
            transaction["authorityClientId"],
        ),
        "requestingClientId": transaction["requestingClientId"],
        "requestingDeviceSessionId": transaction[
            "requestingDeviceSessionId"
        ],
        "serverUpdatedAtMs": transaction["terminalAtMs"],
    }
    if error_code == "dependency_failed":
        if transaction.get("dependsOnControlVersion") is None:
            raise ValueError(
                "Dependency settlement is missing its direct dependency"
            )
        payload["dependsOnControlVersion"] = transaction[
            "dependsOnControlVersion"
        ]
    error_message = transaction.get("errorMessage")
    if isinstance(error_message, str) and error_message:
        payload["errorMessage"] = error_message
    return payload


def _broadcast_control_settled(transaction, playback_context):
    try:
        payload = _control_settled_payload(transaction, playback_context)
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "Skipping invalid playback.control.settled context=%s version=%s",
            transaction.get("playbackContextId"),
            transaction.get("commandControlVersion"),
        )
        return False
    message = _build_message("event", "playback.control.settled", payload)
    with strictPhysicalGenerationLockSet(_control_lifecycle_keys(transaction)):
        target_sids = set(
            state.list_playback_context_subscribers(
                transaction["playbackContextId"],
                user_name=transaction["userName"],
            )
        )
        requester_sid = _matching_control_generation_sid(
            transaction,
            "requestingClientId",
            "requestingDeviceSessionId",
            "requestingConnectionNonce",
            "requestingConnectionEpoch",
        )
        if requester_sid is not None:
            target_sids.add(requester_sid)
        authority_sid = _matching_control_generation_sid(
            transaction,
            "authorityClientId",
            "authorityDeviceSessionId",
            "routedConnectionNonce",
            "routedConnectionEpoch",
        )
        if authority_sid is not None:
            target_sids.add(authority_sid)
        for target_sid in sorted(target_sids):
            try:
                _emit_message(message, target_sid)
            except Exception:
                logger.exception(
                    "Failed to emit playback.control.settled "
                    "context=%s version=%s sid=%s",
                    transaction["playbackContextId"],
                    transaction["commandControlVersion"],
                    target_sid,
                )
    return True


def _expire_control_transaction_later(
    playback_context_id: str,
    epoch: int,
    command_control_version: int,
    generation: int,
    token: object,
) -> None:
    key = _control_watchdog_key(
        playback_context_id,
        epoch,
        command_control_version,
    )
    transaction = getPlaybackControlTransaction(
        playback_context_id,
        epoch,
        command_control_version,
    )
    if transaction is None or transaction["status"] != "pending":
        _cancel_control_watchdog(
            playback_context_id,
            epoch,
            command_control_version,
        )
        return
    remaining_ms = transaction["watchdogDeadlineAtMs"] - _server_time_ms()
    while remaining_ms > 0:
        socketio.sleep(min(remaining_ms / 1000, 1.0))
        if not _control_watchdog_is_active(key, generation, token):
            return
        remaining_ms = transaction["watchdogDeadlineAtMs"] - _server_time_ms()
    if not _control_watchdog_is_active(key, generation, token):
        return
    transaction = getPlaybackControlTransaction(
        playback_context_id,
        epoch,
        command_control_version,
    )
    if transaction is None or transaction["status"] != "pending":
        _cancel_control_watchdog(
            playback_context_id,
            epoch,
            command_control_version,
        )
        return
    _settle_control_transactions_unknown(
        [transaction],
        emit=True,
        terminal_at_ms=max(
            _server_time_ms(),
            transaction["watchdogDeadlineAtMs"],
        ),
    )


def _context_prepare_request_record(payload):
    record = {"baseControlVersion": payload["baseControlVersion"]}
    if "initialQueueSongIds" in payload:
        record["initialQueue"] = {
            "queueSongIds": list(payload["initialQueueSongIds"]),
            "currentIndex": payload["currentIndex"],
            "positionMs": payload["positionMs"],
        }
    return record


def _handle_playback_context_prepare(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None:
        raise PermissionError("Register before preparing a playback context")
    if not _has_role(current_client, "controller"):
        raise PermissionError("Only a controller can prepare a playback context")
    playback_context_id = payload["playbackContextId"]
    context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    _ensure_playback_context_active(context)

    authority_client_id = context.get("authorityClientId")
    authority_device_session_id = context.get("authorityDeviceSessionId")
    authority_generation = state.get_current_physical_generation(
        current_user_name,
        authority_client_id,
        authority_device_session_id,
    )
    if authority_generation is None:
        raise PlaybackAuthorityOfflineError("Playback context authority is offline")
    authority_sid = authority_generation["sid"]
    authority_client = state.get_client_for_sid(authority_sid)
    if authority_client is None:
        raise PlaybackAuthorityOfflineError("Playback context authority is offline")
    if not socketio.server.manager.is_connected(authority_sid, namespace="/emo"):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority connection is unavailable"
        )
    if not _has_role(authority_client, "player"):
        raise PlaybackAuthorityOfflineError("Playback context authority is not a player")
    if not _client_supports(authority_client, CAPABILITY_CAN_PLAY):
        raise CapabilityRequiredError("Playback authority lacks canPlay")

    should_reserve = not context.get("queueSongIds")
    if should_reserve and not strict_v2_safety.reserve_emit(authority_sid):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority send buffer is unavailable"
        )
    try:
        now_ms = _server_time_ms()
        prepare, created = createPlaybackPrepareTransaction(
            playback_context_id,
            current_user_name,
            context["epoch"],
            payload["intentId"],
            current_client.get("clientId"),
            authority_client_id,
            authority_generation["deviceSessionId"],
            authority_generation["connectionNonce"],
            authority_generation["connectionEpoch"],
            _context_prepare_request_record(payload),
            payload["baseControlVersion"],
            now_ms + CONTEXT_PREPARE_TIMEOUT_MS,
            validate_context=True,
        )
        if prepare is None:
            raise LookupError("Playback context not found")
        if created and prepare["status"] == "preparing":
            command_payload = {
                "playbackContextId": playback_context_id,
                "intentId": prepare["intentId"],
                "controlVersion": prepare["controlVersion"],
                "sourceClientId": current_client.get("clientId"),
            }
            if "initialQueueSongIds" in payload:
                command_payload.update(
                    {
                        "initialQueueSongIds": list(
                            payload["initialQueueSongIds"]
                        ),
                        "currentIndex": payload["currentIndex"],
                        "positionMs": payload["positionMs"],
                    }
                )
            _emit_message(
                _build_message(
                    "command",
                    "playback.context.prepare",
                    command_payload,
                ),
                authority_sid,
                emit_reserved=should_reserve,
            )
            socketio.start_background_task(
                _expire_context_prepare_later,
                playback_context_id,
                prepare["epoch"],
                prepare["intentId"],
            )
    finally:
        if should_reserve:
            strict_v2_safety.release_emit(authority_sid)

    ack_status = "ready" if prepare["status"] == "ready" else "preparing"
    _send_ack(
        request_id,
        {
            "intentId": prepare["intentId"],
            "status": ack_status,
            "controlVersion": prepare["controlVersion"],
        },
    )
    if not created and prepare.get("canonicalResult") is not None:
        _run_post_commit_push(
            "playback.context.prepare",
            request_id,
            lambda: _broadcast_context_prepared(
                current_user_name,
                playback_context_id,
                prepare["canonicalResult"],
                include_sids=(request.sid,),
            ),
        )
    return prepare


def _handle_playback_context_prepared(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None or not _has_role(current_client, "player"):
        raise PermissionError("Only the authority player can settle prepare")
    playback_context_id = payload["playbackContextId"]
    context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    if (
        context.get("authorityClientId") != current_client.get("clientId")
        or context.get("authorityDeviceSessionId") != payload["deviceSessionId"]
        or payload["deviceSessionId"] != current_client.get("deviceSessionId")
    ):
        raise PermissionError("Prepare feedback authority binding mismatch")
    allow_restore_pending_cleanup = (
        payload["ready"] is False
        and payload.get("errorCode") == "restore_in_progress"
    )
    _require_broadcast_pair_action_allowed(
        current_user_name,
        current_client["clientId"],
        current_client["deviceSessionId"],
        allow_restore_pending_cleanup=allow_restore_pending_cleanup,
    )
    _require_broadcast_fence_action_allowed(
        current_user_name,
        getBroadcastFenceForContext(
            current_user_name,
            playback_context_id,
        ),
        allow_restore_pending_cleanup=allow_restore_pending_cleanup,
    )
    _ensure_playback_context_active(context)

    prepare = getPlaybackPrepareTransaction(
        playback_context_id,
        context["epoch"],
        payload["intentId"],
    )
    if prepare is None:
        raise PlaybackPrepareTransactionConflictError(
            "Prepare transaction not found"
        )
    session_info = state.get_session(request.sid) or {}
    if (
        prepare["authorityClientId"] != current_client.get("clientId")
        or prepare["authorityDeviceSessionId"] != payload["deviceSessionId"]
        or prepare["routedConnectionNonce"]
        != session_info.get("connectionNonce")
    ):
        raise PermissionError("Prepare feedback came from a replaced Socket")

    if prepare["status"] != "preparing":
        canonical_result = prepare.get("canonicalResult")
        if canonical_result is None:
            raise PlaybackPrepareTransactionConflictError(
                "Prepare terminal has no canonical result"
            )
        same_result = canonical_result.get("ready") == payload["ready"]
        if not payload["ready"]:
            same_result = same_result and canonical_result.get(
                "errorCode"
            ) == payload.get("errorCode")
        if not same_result and prepare["status"] != "ready":
            raise PlaybackPrepareTransactionConflictError(
                "Prepare terminal conflict"
            )
    else:
        if payload["ready"] and not context.get("queueSongIds"):
            raise PlaybackPrepareTransactionConflictError(
                "Prepare cannot be ready while Context is idle"
            )
        canonical_result = {
            "playbackContextId": playback_context_id,
            "intentId": payload["intentId"],
            "ready": payload["ready"],
            "controlVersion": context["controlVersion"],
        }
        status = "ready" if payload["ready"] else "failed"
        if not payload["ready"]:
            canonical_result["errorCode"] = payload["errorCode"]
            if "errorMessage" in payload:
                canonical_result["errorMessage"] = payload["errorMessage"]
        prepare, _changed = settlePlaybackPrepareTransaction(
            playback_context_id,
            context["epoch"],
            payload["intentId"],
            status,
            canonical_result,
            _server_time_ms(),
            error_code=canonical_result.get("errorCode"),
            error_message=canonical_result.get("errorMessage"),
            allow_restore_pending_cleanup=(
                allow_restore_pending_cleanup
            ),
        )
        canonical_result = prepare["canonicalResult"]

    confirmation = _build_context_prepared_message(canonical_result)
    _store_event_confirmations([confirmation])
    _run_post_commit_push(
        "playback.context.prepared",
        request_id,
        lambda: _broadcast_context_prepared(
            current_user_name,
            playback_context_id,
            canonical_result,
            include_sids=(request.sid,),
        ),
    )
    return prepare


def _expire_context_prepare_later(playback_context_id, epoch, intent_id):
    socketio.sleep(CONTEXT_PREPARE_TIMEOUT_MS / 1000)
    prepare = getPlaybackPrepareTransaction(
        playback_context_id,
        epoch,
        intent_id,
    )
    if prepare is None or prepare["status"] != "preparing":
        return
    context = getPlaybackContextState(playback_context_id)
    ready = bool(
        context is not None
        and context.get("lifecycle") == "active"
        and context.get("epoch") == epoch
        and context.get("authorityClientId") == prepare["authorityClientId"]
        and context.get("authorityDeviceSessionId")
        == prepare["authorityDeviceSessionId"]
        and context.get("queueSongIds")
    )
    error_code = None
    if not ready:
        if (
            context is None
            or context.get("lifecycle") != "active"
            or context.get("epoch") != epoch
            or context.get("authorityClientId") != prepare["authorityClientId"]
            or context.get("authorityDeviceSessionId")
            != prepare["authorityDeviceSessionId"]
        ):
            error_code = "authority_changed"
        else:
            error_code = "prepare_timeout"
    canonical_result = {
        "playbackContextId": playback_context_id,
        "intentId": intent_id,
        "ready": ready,
        "controlVersion": (
            prepare["controlVersion"]
            if context is None
            else context.get("controlVersion", prepare["controlVersion"])
        ),
    }
    if error_code is not None:
        canonical_result["errorCode"] = error_code
    try:
        settled, changed = settlePlaybackPrepareTransaction(
            playback_context_id,
            epoch,
            intent_id,
            "ready" if ready else "failed",
            canonical_result,
            _server_time_ms(),
            error_code=error_code,
        )
    except PlaybackPrepareTransactionConflictError:
        return
    if changed:
        _broadcast_context_prepared(
            prepare["userName"],
            playback_context_id,
            settled["canonicalResult"],
        )


def _handle_playback_context_list(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None:
        raise PermissionError(
            "Register the device before listing playback contexts"
        )
    if not _client_supports(
        current_client,
        CAPABILITY_PLAYBACK_CONTEXT_V2,
    ):
        raise CapabilityRequiredError(
            "playbackContextV2 is required to list playback contexts"
        )
    if not _has_role(current_client, "controller"):
        raise PermissionError(
            "Only a controller can list playback contexts"
        )

    authority_client_id = payload["authorityClientId"]
    authority_device_session_id = payload[
        "authorityDeviceSessionId"
    ]
    bindings = listActivePlaybackContextBindings(
        current_user_name,
        authority_client_id,
        authority_device_session_id,
    )
    _send_direct_response(
        "state",
        "playback.context.list",
        request_id,
        {"contexts": bindings},
    )
    return bindings


def _handle_playback_context_status(current_user_name, current_client, payload, request_id):
    if current_client is None:
        raise PermissionError("Register the device before requesting playback context")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    playback_context_id = _resolve_v2_playback_context_id(payload, strict_v2=True)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playback.context.status requires a non-empty playbackContextId")

    playback_context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if playback_context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_active(playback_context)
    _send_direct_response(
        "state",
        "playback.context.status",
        request_id,
        _build_playback_context_status_payload(playback_context),
    )
    return playback_context


def _handle_playback_context_subscribe(
    current_user_name,
    current_client,
    payload,
    request_id,
    sid,
):
    if current_client is None:
        raise PermissionError("Register the device before subscribing to playback context")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    playback_context_id = _resolve_v2_playback_context_id(payload, strict_v2=True)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playback.context.subscribe requires a non-empty playbackContextId")

    playback_context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if playback_context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_active(playback_context)
    state.subscribe_playback_context(sid, playback_context_id)
    _send_ack(request_id)
    return playback_context


def _handle_playback_context_unsubscribe(
    current_user_name,
    current_client,
    payload,
    request_id,
    sid,
):
    if current_client is None:
        raise PermissionError("Register the device before unsubscribing from playback context")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    playback_context_id = _resolve_v2_playback_context_id(payload, strict_v2=True)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playback.context.unsubscribe requires a non-empty playbackContextId")

    playback_context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if playback_context is not None:
        _ensure_playback_context_active(playback_context)
    state.unsubscribe_playback_context(sid, playback_context_id)
    _send_ack(request_id)
    return playback_context


def _handle_playback_context_close(current_user_name, current_client, payload, request_id):
    if current_client is None:
        raise PermissionError("Register the device before closing playback context")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    playback_context_id = _resolve_v2_playback_context_id(payload, strict_v2=True)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playback.context.close requires a non-empty playbackContextId")
    expected_epoch = payload.get("expectedEpoch")
    base_version = payload.get("baseVersion")
    if not _is_int(expected_epoch) or expected_epoch < 1:
        raise ValueError("playback.context.close expectedEpoch must be an integer >= 1")
    if not _is_int(base_version) or base_version < 1:
        raise ValueError("playback.context.close baseVersion must be an integer >= 1")

    playback_context = getPlaybackContextStateForUser(
        playback_context_id,
        current_user_name,
    )
    if playback_context is None:
        raise LookupError("Playback context not found")
    requester_is_controller = _has_role(current_client, "controller")
    requester_is_exact_authority = (
        playback_context.get("authorityClientId") == current_client.get("clientId")
        and playback_context.get("authorityDeviceSessionId")
        == current_client.get("deviceSessionId")
    )
    if not requester_is_controller and not requester_is_exact_authority:
        raise PermissionError(
            "Only the exact playback authority pair or a controller can close context"
        )

    closed_follow_leases = []
    with followSourceContextCloseLock((playback_context_id,)):
        closed_context = closeStrictPlaybackContextState(
            playback_context_id,
            current_user_name,
            expected_epoch=expected_epoch,
            base_version=base_version,
            requesting_client_id=current_client.get("clientId"),
            requesting_device_session_id=current_client.get(
                "deviceSessionId"
            ),
            requester_is_controller=requester_is_controller,
            post_close_hook=lambda _closed_context: (
                closed_follow_leases.extend(
                    markFollowSourceContextsClosedInTransaction(
                        (playback_context_id,),
                        _server_time_ms(),
                    )
                )
            ),
        )
    if closed_context is None:
        raise LookupError("Playback context not found")
    state.restore_playback_context(playback_context_id, closed_context)
    for lease in closed_follow_leases:
        state.remove_follow_relationship(lease["followerClientId"])
    _send_ack(request_id, closed_context.close_outcome)
    if closed_context.mutated:
        settled_prepares = _settle_active_context_prepares_for_authority_change(
            playback_context_id,
            closed_context.get("controlVersion", 1),
        )
        for canonical_result in settled_prepares:
            _run_post_commit_push(
                "playback.context.close",
                request_id,
                lambda result=canonical_result: _broadcast_context_prepared(
                    current_user_name,
                    playback_context_id,
                    result,
                ),
            )
        _run_post_commit_push(
            "playback.context.close",
            request_id,
            lambda: _broadcast_playback_context_closed_v2(
                current_user_name,
                playback_context_id,
            ),
        )
        _run_post_commit_push(
            "playback.context.close",
            request_id,
            lambda: _broadcast_playback_context_bindings_changed(
                current_user_name,
                closed_context.affected_authority_pairs,
            ),
        )
        state.clear_playback_context_subscriptions(playback_context_id)
    return closed_context


def _require_fresh_broadcast_position(sampled_at_ms, server_time_ms, source):
    if sampled_at_ms > server_time_ms + 50 or server_time_ms - sampled_at_ms > 2000:
        raise BroadcastConflictError("%s position sample is not fresh" % source)


@contextmanager
def _locked_source_broadcast(
    user_name: str,
    playback_context_id: str,
    candidate: Optional[Tuple[str, str]],
) -> Iterator[Optional[Dict[str, object]]]:
    if candidate is None:
        # broadcast.start acquires the source Context lock before installing its fence.
        with strictPlaybackContextLockSet((playback_context_id,)):
            if findNonterminalBroadcastForContext(user_name, playback_context_id):
                raise BroadcastConflictError(
                    "Broadcast started during source update", retryable=True
                )
            yield None
        return

    broadcast_id, lifecycle = candidate
    with broadcastMutationLock(broadcast_id):
        current = getPersistentBroadcastState(broadcast_id, include_ledger=False)
        if current is None or current["lifecycleState"] != lifecycle:
            raise BroadcastConflictError(
                "Broadcast lifecycle changed during source update", retryable=True
            )
        yield current


def _handle_queue_context_sync(current_user_name, current_client, payload, request_id):
    if current_client is None:
        raise PermissionError("Register the device before syncing context queue")
    _reject_session_id_for_strict_v2(payload, strict_v2=True)
    playback_context_id = _resolve_v2_playback_context_id(payload, strict_v2=True)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("queue.context.sync requires a non-empty playbackContextId")
    device_session_id = _resolve_v2_device_session_id(
        payload,
        current_client,
        strict_v2=True,
    )
    if not isinstance(device_session_id, str) or not device_session_id:
        raise ValueError("queue.context.sync requires a non-empty deviceSessionId")

    playback_context = _get_existing_playback_context(
        playback_context_id,
        current_user_name,
    )
    if playback_context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(playback_context, current_user_name)
    _ensure_playback_context_active(playback_context)
    if playback_context.get("authorityClientId") != current_client.get("clientId"):
        raise PermissionError("Playback context authority mismatch")
    if (
        device_session_id != current_client.get("deviceSessionId")
        or playback_context.get("authorityDeviceSessionId") != device_session_id
    ):
        raise PermissionError("Playback context authority device mismatch")
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    if not isinstance(connection_nonce, str) or not connection_nonce:
        raise PermissionError("Registered connection provenance is missing")

    queue_song_ids, current_index, position_ms = _validate_playback_context_queue_payload(
        payload
    )
    if payload["positionSampledAtServerMs"] > _server_time_ms() + 1000:
        raise ValueError("positionSampledAtServerMs is too far in the future")
    candidate = findNonterminalBroadcastForContext(
        current_user_name,
        playback_context_id,
    )
    next_track_id = (
        queue_song_ids[current_index]
        if queue_song_ids and current_index is not None
        else None
    )
    track_duration_ms = getTrackDurationMs(next_track_id)
    broadcast_mutation = None

    def projection_hook(_record, result, _previous):
        if waiting:
            if (
                _server_time_ms()
                >= persisted_broadcast["authorityDisconnectDeadlineMs"]
            ):
                raise BroadcastConflictError("Source reconnect deadline expired")
            _require_fresh_broadcast_position(
                payload["positionSampledAtServerMs"], server_time_ms, "Source queue"
            )
            snapshot = _build_r18_broadcast_snapshot(
                persisted_broadcast,
                result,
                result["positionMs"],
                "paused",
                waiting["playbackRate"],
                server_time_ms,
            )
            snapshot["lifecycleState"] = "waitingForSource"
            return commitWaitingBroadcastInTransaction(snapshot, server_time_ms)
        if not queue_song_ids:
            return _commit_r18_broadcast_terminal(
                persisted_broadcast,
                server_time_ms,
            )
        effective_at_server_ms = server_time_ms + 250
        # Queue sync supplies the new item and position, but no transport state.
        previous_snapshot = persisted_broadcast["snapshot"]
        state_name = previous_snapshot["state"]
        playback_rate = previous_snapshot["playbackRate"]
        projected_position_ms = result["positionMs"]
        if state_name == "playing":
            sampled_at_ms = payload["positionSampledAtServerMs"]
            _require_fresh_broadcast_position(
                sampled_at_ms, server_time_ms, "Source queue"
            )
            projected_position_ms = projectBroadcastPositionMs(
                result["positionMs"],
                sampled_at_ms,
                effective_at_server_ms,
                playback_rate,
                duration_ms=track_duration_ms,
            )
        return _commit_r18_broadcast_projection(
            persisted_broadcast,
            result,
            "broadcast.queue.sync",
            projected_position_ms,
            state_name,
            playback_rate,
            server_time_ms,
            effective_at_server_ms,
        )

    try:
        generation_lock = (
            strictPhysicalGenerationLockSet(
                (_physical_generation_key(current_user_name, current_client["clientId"]),)
            )
            if candidate is not None
            else nullcontext()
        )
        with generation_lock, _locked_source_broadcast(
            current_user_name, playback_context_id, candidate
        ) as persisted_broadcast:
            waiting = (
                persisted_broadcast["snapshot"]
                if persisted_broadcast
                and persisted_broadcast["lifecycleState"] == "waitingForSource"
                else None
            )
            if persisted_broadcast:
                generation = state.get_current_physical_generation(
                    current_user_name,
                    current_client["clientId"],
                    device_session_id,
                    expected_sid=request.sid,
                )
                if (
                    not generation
                    or generation["connectionNonce"] != connection_nonce
                    or not socketio.server.manager.is_connected(
                        request.sid, namespace="/emo"
                    )
                ):
                    raise PermissionError("Source queue physical generation changed")
            server_time_ms = _server_time_ms()
            updated_context = mutateStrictPlaybackContextQueue(
                playback_context_id,
                current_user_name,
                current_client.get("clientId"),
                device_session_id,
                queue_song_ids,
                current_index,
                position_ms,
                _get_base_queue_revision(payload),
                payload.get("baseControlVersion"),
                position_sampled_at_server_ms=payload[
                    "positionSampledAtServerMs"
                ],
                connection_nonce=connection_nonce,
                post_mutation_hook=projection_hook if persisted_broadcast else None,
                waiting_broadcast=waiting,
            )
            if updated_context is not None:
                broadcast_mutation = updated_context.pop("_broadcastMutation", None)
                state.restore_playback_context(playback_context_id, updated_context)
    except (
        BroadcastNotFoundError,
        BroadcastResourceConflictError,
        BroadcastRevisionConflictError,
    ) as exc:
        raise BroadcastConflictError(str(exc)) from exc
    if updated_context is None:
        raise LookupError("Playback context not found")

    settled_prepares = []
    if updated_context.get("queueSongIds"):
        settled_prepares = _settle_active_context_prepares_ready(
            playback_context_id,
            updated_context["epoch"],
            updated_context["controlVersion"],
        )

    if broadcast_mutation is not None:
        _emit_r18_broadcast_projection(broadcast_mutation)
    _send_ack(request_id)
    for canonical_result in settled_prepares:
        _run_post_commit_push(
            "queue.context.sync",
            request_id,
            lambda result=canonical_result: _broadcast_context_prepared(
                current_user_name,
                playback_context_id,
                result,
            ),
        )
    _run_post_commit_push(
        "queue.context.sync",
        request_id,
        lambda: _broadcast_context_queue_v2(
            current_user_name,
            playback_context_id,
        ),
    )
    return updated_context


def _handle_strict_v2_playback_update(
    current_user_name,
    current_client,
    payload,
    request_id,
):
    if current_client is None or not _has_role(current_client, "player"):
        raise PermissionError("playback.update requires the authority player")
    if payload["deviceSessionId"] != current_client.get("deviceSessionId"):
        raise PermissionError("playback.update deviceSessionId mismatch")
    session_info = state.get_session(request.sid) or {}
    connection_nonce = session_info.get("connectionNonce")
    if not isinstance(connection_nonce, str) or not connection_nonce:
        raise PermissionError("Registered connection provenance is missing")
    authority_client_id = current_client.get("clientId")
    authority_device_session_id = payload["deviceSessionId"]
    candidate = findNonterminalBroadcastForContext(
        current_user_name,
        payload["playbackContextId"],
    )
    track_duration_ms = (
        getTrackDurationMs(payload.get("trackId")) if candidate is not None else None
    )

    def projection_hook(
        _record,
        hook_result,
        previous_context,
        previous_device_state,
    ):
        return _commit_r18_source_playback_update(
            persisted_broadcast,
            hook_result,
            previous_context,
            previous_device_state,
            payload,
            server_time_ms,
            track_duration_ms,
        )

    try:
        lifecycle_key = _physical_generation_key(
            current_user_name,
            authority_client_id,
        )
        if lifecycle_key is None:
            raise PermissionError(
                "Playback update physical generation is unavailable"
            )
        def resolve_update_handoffs():
            generation = _current_stable_client_generation(
                current_user_name,
                authority_client_id,
            )
            return _active_handoffs_for_generation(generation)

        lifecycle_scope = (
            _handoff_lifecycle_scope(
                resolve_update_handoffs,
                base_keys=(lifecycle_key,),
            )
            if candidate is None
            else strictPhysicalGenerationLockSet((lifecycle_key,))
        )
        with lifecycle_scope:
            authority_generation = state.get_current_physical_generation(
                current_user_name,
                authority_client_id,
                authority_device_session_id,
                expected_sid=request.sid,
            )
            if authority_generation is None:
                raise PermissionError(
                    "Playback update physical generation is unavailable"
                )
            connection_nonce = authority_generation["connectionNonce"]
            if not state.matches_current_physical_generation(
                authority_generation["userName"],
                authority_generation["clientId"],
                authority_generation["deviceSessionId"],
                authority_generation["sid"],
                authority_generation["connectionNonce"],
                authority_generation["connectionEpoch"],
            ) or not socketio.server.manager.is_connected(
                authority_generation["sid"],
                namespace="/emo",
            ):
                raise PermissionError(
                    "Playback update physical generation changed"
                )
            with _ordinary_control_dispatch_barrier(
                payload["playbackContextId"]
            ):
                with _locked_source_broadcast(
                    current_user_name, payload["playbackContextId"], candidate
                ) as persisted_broadcast:
                    server_time_ms = _server_time_ms()
                    result = applyStrictPlaybackUpdate(
                        payload["playbackContextId"],
                        current_user_name,
                        current_client.get("clientId"),
                        payload["deviceSessionId"],
                        connection_nonce,
                        payload,
                        server_time_ms,
                        post_mutation_hook=(
                            projection_hook if persisted_broadcast else None
                        ),
                        waiting_broadcast=(
                            persisted_broadcast["snapshot"]
                            if persisted_broadcast
                            and persisted_broadcast["lifecycleState"] == "waitingForSource"
                            else None
                        ),
                        require_execution_eligible=True,
                    )
                    if result is not None:
                        state.restore_playback_context(
                            payload["playbackContextId"], result["playbackContext"]
                        )
                if result is not None:
                    refreshFollowSourceGeneration(
                        current_user_name,
                        payload["playbackContextId"],
                        authority_generation["clientId"],
                        authority_generation["deviceSessionId"],
                        authority_generation["connectionNonce"],
                        authority_generation["connectionEpoch"],
                        server_time_ms,
                    )
                    for eligible_transaction in result.get(
                        "executionEligibleTransactions",
                        (),
                    ):
                        _activate_execution_eligible_control_transaction(
                            eligible_transaction,
                            result["playbackContext"],
                        )
    except (
        BroadcastNotFoundError,
        BroadcastResourceConflictError,
        BroadcastRevisionConflictError,
    ) as exc:
        raise BroadcastConflictError(str(exc)) from exc
    if result is None:
        raise LookupError("Playback context not found")
    broadcast_mutation = result.pop("_broadcastMutation", None)
    playback_context = result["playbackContext"]
    handoff_settlement = result.get("handoffSettlement")
    if handoff_settlement is not None:
        state.update_playback_handoff(
            handoff_settlement["handoffId"],
            status=handoff_settlement["status"],
            error_code=handoff_settlement.get("errorCode"),
            error_message=handoff_settlement.get("errorMessage"),
        )
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _broadcast_handoff_cancel(
                handoff_settlement,
                handoff_settlement.get("errorCode") or "source_changed",
            ),
        )
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _broadcast_handoff_status(handoff_settlement),
        )
    for command_control_version in result.get(
        "terminalControlVersions",
        (),
    ):
        _cancel_control_watchdog(
            playback_context["playbackContextId"],
            playback_context["epoch"],
            command_control_version,
        )
    confirmation = _build_v2_playback_update_message(
        result["canonicalUpdate"]
    )
    _store_event_confirmations([confirmation])
    if broadcast_mutation is not None:
        _emit_r18_broadcast_projection(broadcast_mutation)
    if result["sourceOnly"]:
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _emit_message(confirmation, request.sid),
        )
        return result

    _run_post_commit_push(
        "playback.update",
        request_id,
        lambda: _broadcast_v2_playback_update(
            current_user_name,
            playback_context["playbackContextId"],
            result["canonicalUpdate"],
        ),
    )
    for dependency in result["dependencySettlements"]:
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda transaction=dependency: _broadcast_control_settled(
                transaction,
                playback_context,
            ),
        )
    context_and_queue_changed = (
        payload["origin"] == "localUser"
        or (payload["origin"] == "remoteCommand" and payload["executionStatus"] == "failed")
        or result.get("controlReconciliation") is not None
        or result.get("queueReplaced")
    )
    if context_and_queue_changed:
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _broadcast_context_queue_v2(
                current_user_name,
                playback_context["playbackContextId"],
            ),
        )
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _broadcast_playback_context_state_v2(
                current_user_name,
                playback_context["playbackContextId"],
            ),
        )
    elif result.get("naturalTerminal"):
        _run_post_commit_push(
            "playback.update",
            request_id,
            lambda: _broadcast_playback_context_state_v2(
                current_user_name,
                playback_context["playbackContextId"],
            ),
        )
    return result


def _ensure_handoff_for_user(handoff, user_name):
    handoff_user_name = handoff.get("userName")
    if handoff_user_name is not None and handoff_user_name != user_name:
        raise PermissionError("Playback handoff belongs to another user")


def _handoff_start_matches_frozen_request(
    handoff: Dict[str, object],
    user_name: str,
    playback_context_id: str,
    source_client_id: str,
    target_client_id: str,
    target_device_session_id: str,
    origin_client_id: str,
    base_control_version: int,
) -> bool:
    return all(
        (
            handoff.get("userName") == user_name,
            handoff.get("playbackContextId") == playback_context_id,
            handoff.get("sourceClientId") == source_client_id,
            handoff.get("targetClientId") == target_client_id,
            handoff.get("targetDeviceSessionId") == target_device_session_id,
            handoff.get("originClientId") == origin_client_id,
            handoff.get("baseControlVersion") == base_control_version,
        )
    )


def _send_handoff_start_ack(
    request_id,
    handoff,
    duplicate=False,
    strict_v2=False,
):
    status = handoff.get("status") or "preparing"
    payload = {
        "handoffId": handoff.get("handoffId"),
        "prepareId": handoff.get("prepareId"),
        "controlVersion": handoff.get(
            "baseControlVersion" if strict_v2 else "controlVersion"
        ),
        "status": status,
    }
    _send_ack(request_id, payload)


def _build_handoff_status_payload(handoff):
    durable_status = handoff.get("status")
    status = durable_status
    status = {
        "aborted": "failed",
        "canceled": "cancelled",
        "committed": "committing",
        "superseded": "failed",
        "timed_out": "timedOut",
    }.get(status, status)
    payload = {
        "playbackContextId": handoff.get("playbackContextId"),
        "handoffId": handoff.get("handoffId"),
        "status": status,
        "controlVersion": (
            handoff.get("controlVersion")
            if durable_status in {"committed", "committing", "completed"}
            else handoff.get("baseControlVersion")
        ),
    }
    source_client_id = handoff.get("sourceClientId")
    if source_client_id:
        payload["sourceClientId"] = source_client_id
    if status == "completed":
        payload["newAuthorityClientId"] = handoff.get("targetClientId")
        payload["newAuthorityDeviceSessionId"] = handoff.get(
            "targetDeviceSessionId"
        )
    elif status in {"failed", "timedOut"}:
        payload["errorCode"] = handoff.get("errorCode") or "prepare_failed"
        if handoff.get("errorMessage"):
            payload["errorMessage"] = handoff["errorMessage"]
    return payload


def _current_handoff_generation_sids(handoff):
    target_sids = set()
    for role in ("source", "target"):
        generation = _current_handoff_generation(handoff, role)
        if generation is not None:
            target_sids.add(generation["sid"])
    return target_sids


def _broadcast_handoff_status(handoff, include_sid=None):
    user_name = handoff.get("userName")
    playback_context_id = handoff.get("playbackContextId")
    message = _build_handoff_status_message(handoff)
    target_sids = set(
        state.list_playback_context_subscribers(
            playback_context_id,
            user_name=user_name,
        )
    )
    generation_sids = _current_handoff_generation_sids(handoff)
    target_sids.update(generation_sids)
    if include_sid is not None and (
        not _has_exact_handoff_generations(handoff)
        or include_sid in generation_sids
    ):
        target_sids.add(include_sid)
    for target_sid in target_sids:
        _emit_message(message, target_sid)
    return message


def _build_handoff_status_message(handoff):
    return _build_message(
        "state",
        "playback.handoff.status",
        _build_handoff_status_payload(handoff),
    )


def _broadcast_handoff_cancel(
    handoff: Dict[str, object],
    reason: str,
    include_sid: Optional[str] = None,
) -> Dict[str, object]:
    payload = {
        "playbackContextId": handoff.get("playbackContextId"),
        "handoffId": handoff.get("handoffId"),
        "reason": reason,
        "controlVersion": handoff.get("baseControlVersion"),
    }
    if handoff.get("errorCode"):
        payload["errorCode"] = handoff["errorCode"]
    if handoff.get("errorMessage"):
        payload["errorMessage"] = handoff["errorMessage"]
    message = _build_message(
        "command",
        "playback.handoff.cancel",
        payload,
    )
    target_sids = set(
        state.list_playback_context_subscribers(
            handoff.get("playbackContextId"),
            user_name=handoff.get("userName"),
        )
    )
    generation_sids = _current_handoff_generation_sids(handoff)
    target_sids.update(generation_sids)
    if include_sid is not None and (
        not _has_exact_handoff_generations(handoff)
        or include_sid in generation_sids
    ):
        target_sids.add(include_sid)
    for target_sid in target_sids:
        _emit_message(message, target_sid)
    return message


def _send_handoff_cancel_to_target(
    handoff: Dict[str, object],
    reason: str,
) -> bool:
    target_generation = _current_handoff_generation(handoff, "target")
    if target_generation is None:
        return False
    payload = {
        "playbackContextId": handoff.get("playbackContextId"),
        "handoffId": handoff.get("handoffId"),
        "reason": reason,
        "controlVersion": handoff.get("baseControlVersion"),
        "errorCode": handoff.get("errorCode") or reason,
    }
    if handoff.get("errorMessage"):
        payload["errorMessage"] = handoff["errorMessage"]
    _emit_message(
        _build_message(
            "command",
            "playback.handoff.cancel",
            payload,
        ),
        target_generation["sid"],
    )
    return True


def _handoff_expiry_ms(handoff):
    snapshot = handoff.get("snapshot") or {}
    status = handoff.get("status")
    if status == "preparing":
        expires_at_ms = handoff.get("prepareExpiresAtMs")
        if expires_at_ms is None:
            expires_at_ms = snapshot.get("prepareExpiresAtMs")
        timeout_ms = HANDOFF_PREPARE_TIMEOUT_MS
    elif status in ("ready", "committed", "committing"):
        expires_at_ms = handoff.get("completeExpiresAtMs")
        if expires_at_ms is None:
            expires_at_ms = snapshot.get("completeExpiresAtMs")
        timeout_ms = HANDOFF_COMPLETE_TIMEOUT_MS
    else:
        return None
    if isinstance(expires_at_ms, (int, float)):
        return int(expires_at_ms)

    updated_at_ms = handoff.get("updatedAtMs")
    if not isinstance(updated_at_ms, (int, float)):
        updated_at = handoff.get("updatedAt") or handoff.get("createdAt")
        if isinstance(updated_at, (int, float)):
            updated_at_ms = updated_at * 1000
    if not isinstance(updated_at_ms, (int, float)):
        return None
    return int(updated_at_ms + timeout_ms)


def _expire_stale_handoff(handoff, now_ms=None):
    expires_at_ms = _handoff_expiry_ms(handoff)
    now_ms = _server_time_ms() if now_ms is None else now_ms
    if expires_at_ms is None or now_ms < expires_at_ms:
        return None

    handoff_id = handoff.get("handoffId")
    error_code = (
        "prepare_timeout"
        if handoff.get("status") == "preparing"
        else "commit_timeout"
    )
    error_message = (
        "Handoff prepare timed out"
        if handoff.get("status") == "preparing"
        else "Handoff commit timed out"
    )
    expired = state.update_playback_handoff(
        handoff_id,
        status="timed_out",
        error_code=error_code,
        error_message=error_message,
    )
    if expired is None:
        expired = dict(handoff)
        expired["status"] = "timed_out"
        expired["errorCode"] = error_code
        expired["errorMessage"] = error_message
    prepare_id = handoff.get("prepareId")
    if prepare_id:
        state.finish_prepare_if_preparing(prepare_id, "timed_out")
    savePlaybackHandoff(expired)
    _send_handoff_release(
        expired,
        expired.get("targetClientId"),
        "timed_out",
        request_id=expired.get("requestId"),
        authority_client_id=expired.get("sourceClientId"),
        source_client_id=expired.get("sourceClientId"),
    )
    return expired


def _require_online_handoff_target(handoff):
    target_client_id = handoff.get("targetClientId")
    target_client = state.get_client(
        target_client_id,
        user_name=handoff.get("userName"),
    )
    target_generation = (
        _current_handoff_generation(handoff, "target")
        if _has_exact_handoff_generations(handoff)
        else None
    )
    target_sid = (
        target_generation["sid"]
        if target_generation is not None
        else state.get_sid_for_client(
            target_client_id,
            user_name=handoff.get("userName"),
        )
    )
    if _has_exact_handoff_generations(handoff) and target_generation is None:
        raise LookupError("Handoff target physical generation is offline")
    if target_client is None and state.get_client(target_client_id) is not None:
        raise PermissionError("Cross-user handoff is not allowed")
    if target_client is None or target_sid is None:
        raise LookupError("Handoff target client is offline")
    if target_client.get("userName") != handoff.get("userName"):
        raise PermissionError("Cross-user handoff is not allowed")
    if not _has_role(target_client, "player"):
        raise PermissionError("Handoff target must be a player")
    strict_v2 = _is_strict_playback_context_v2(target_client)
    if strict_v2:
        if not (
            _client_supports(target_client, CAPABILITY_EFFECTIVE_AT)
            and _client_supports(target_client, CAPABILITY_PLAYBACK_PREPARE)
            and _client_supports(target_client, CAPABILITY_CAN_PLAY)
        ):
            raise CapabilityRequiredError(
                "Handoff target requires playbackPrepare, effectiveAtPlayback, and canPlay"
            )
        try:
            requireEffectiveAtPlayer(
                state,
                handoff.get("userName"),
                target_client_id,
                require_broadcast=False,
                required_capabilities=(
                    CAPABILITY_PLAYBACK_CONTEXT_V2,
                    CAPABILITY_PLAYBACK_PREPARE,
                    CAPABILITY_EFFECTIVE_AT,
                    CAPABILITY_CAN_PLAY,
                ),
            )
        except EffectiveAtEligibilityError as exc:
            raise ControlConflictError(
                str(exc),
                current_control_version=handoff.get("baseControlVersion"),
            ) from exc
    elif not (
        _client_supports(target_client, CAPABILITY_EFFECTIVE_AT)
        and _client_supports(target_client, CAPABILITY_PLAYBACK_PREPARE)
    ):
        raise PermissionError(
            "Handoff target must support playbackPrepare and effectiveAtPlayback"
        )
    return target_client


def _rebuild_handoff_prepare_if_missing(
    handoff,
    context,
    request_sid,
    strict_v2=False,
):
    prepare_id = handoff.get("prepareId")
    if (
        handoff.get("status") != "preparing"
        or not prepare_id
        or state.get_prepare(prepare_id) is not None
    ):
        return handoff

    target_client_id = handoff.get("targetClientId")
    exact_handoff = _has_exact_handoff_generations(handoff)
    structured_lane = handoff.get("contextEpoch") is not None
    if exact_handoff:
        _source_generation, target_generation = (
            _require_current_handoff_generations(handoff)
        )
        target_client = state.get_client(
            target_generation["clientId"],
            user_name=handoff.get("userName"),
        )
        if target_client is None:
            raise LookupError("Handoff target client is offline")
    else:
        target_generation = None
        target_client = _require_online_handoff_target(handoff)

    playback_context_id = handoff.get("playbackContextId")
    source_client_id = handoff.get("sourceClientId")
    target_device_session_id = _device_session_id(target_client)
    origin_client_id = handoff.get("originClientId") or source_client_id
    base_control_version = handoff.get("baseControlVersion")
    if base_control_version is None:
        base_control_version = context.get("controlVersion", 0)
    control_version = handoff.get("controlVersion")
    if control_version is None:
        control_version = (handoff.get("snapshot") or {}).get("handoffControlVersion")
    if control_version is None:
        control_version = context.get("controlVersion", 0) + 1

    now_ms = _server_time_ms()
    expires_at_ms = _handoff_expiry_ms(handoff)
    if expires_at_ms is None:
        expires_at_ms = now_ms + HANDOFF_PREPARE_TIMEOUT_MS
    snapshot = dict(handoff.get("snapshot") or context)
    if not structured_lane:
        snapshot["handoffControlVersion"] = control_version
        snapshot["prepareId"] = prepare_id
        snapshot["prepareExpiresAtMs"] = expires_at_ms
        snapshot["targetDeviceSessionId"] = target_device_session_id
        snapshot.pop("targetSid", None)
    if state.get_playback_handoff(handoff.get("handoffId")) is None:
        handoff = state.create_playback_handoff(
            handoff.get("handoffId"),
            handoff.get("requestId"),
            playback_context_id,
            handoff.get("userName"),
            source_client_id,
            target_client_id,
            base_control_version,
            control_version,
            snapshot,
            prepare_id=prepare_id,
            origin_client_id=origin_client_id,
            source_device_session_id=handoff.get("sourceDeviceSessionId"),
            source_connection_nonce=handoff.get("sourceConnectionNonce"),
            source_connection_epoch=handoff.get("sourceConnectionEpoch"),
            target_device_session_id=handoff.get("targetDeviceSessionId"),
            target_connection_nonce=handoff.get("targetConnectionNonce"),
            target_connection_epoch=handoff.get("targetConnectionEpoch"),
        )

    handoff = dict(handoff)
    handoff["snapshot"] = snapshot
    if not structured_lane:
        savePlaybackHandoff(handoff)
    commit_payload = {
        "userName": handoff.get("userName"),
        "handoffId": handoff.get("handoffId"),
        "playbackContextId": playback_context_id,
        "sourceClientId": source_client_id,
        "targetClientId": target_client_id,
        "originClientId": origin_client_id,
        "targetDeviceSessionId": target_device_session_id,
        "sourceDeviceSessionId": handoff.get("sourceDeviceSessionId"),
        "sourceConnectionNonce": handoff.get("sourceConnectionNonce"),
        "sourceConnectionEpoch": handoff.get("sourceConnectionEpoch"),
        "targetConnectionNonce": handoff.get("targetConnectionNonce"),
        "targetConnectionEpoch": handoff.get("targetConnectionEpoch"),
        "timelineId": snapshot.get("timelineId")
        or context.get("timelineId")
        or f"playback:{playback_context_id}",
        "queueSongIds": list(snapshot.get("queueSongIds") or []),
        "currentIndex": snapshot.get("currentIndex", 0),
        "trackId": snapshot.get("trackId"),
        "positionMs": snapshot.get("positionMs", 0),
        "state": snapshot.get("state") or "stopped",
        "queueRevision": snapshot.get(
            "sourceQueueRevision",
            snapshot.get("queueRevision", 0),
        ),
        "baseControlVersion": base_control_version,
        "controlVersion": control_version,
        "_strictV2Handoff": strict_v2,
    }
    prepare = state.create_prepare(
        prepare_id,
        "playback.handoff.start",
        commit_payload["timelineId"],
        [target_client_id],
        [target_client_id],
        control_version,
        commit_payload,
        now_ms,
        expires_at_ms,
        request_sid=request_sid,
        request_id=handoff.get("requestId"),
    )
    if strict_v2:
        socketio.start_background_task(_expire_prepare_later, prepare_id)
        return handoff

    prepare_payload = {
        "prepareId": prepare_id,
        "handoffId": handoff.get("handoffId"),
        "playbackContextId": playback_context_id,
        "deviceSessionId": target_device_session_id,
        "sourceClientId": source_client_id,
        "authorityClientId": source_client_id,
        "queueSongIds": list(context.get("queueSongIds") or []),
        "currentIndex": context.get("currentIndex", 0),
        "trackId": context.get("trackId"),
        "positionMs": context.get("positionMs", 0),
        "controlVersion": control_version,
    }
    if context.get("timelineId"):
        prepare_payload["timelineId"] = context["timelineId"]
    _send_playback_prepare(prepare, prepare_payload)
    socketio.start_background_task(_expire_prepare_later, prepare_id)
    return handoff


def _restore_ready_handoff_if_missing(handoff, context, strict_v2=False):
    if (
        handoff.get("status") != "ready"
        or state.get_playback_handoff(handoff.get("handoffId")) is not None
    ):
        return handoff

    if strict_v2:
        return handoff

    target_client = _require_online_handoff_target(handoff)
    snapshot = dict(handoff.get("snapshot") or context)
    control_version = handoff.get("controlVersion")
    if control_version is None:
        control_version = snapshot.get("handoffControlVersion")
    if control_version is None:
        control_version = context.get("controlVersion", 0) + 1
    base_control_version = handoff.get("baseControlVersion")
    if base_control_version is None:
        base_control_version = context.get("controlVersion", 0)

    restored = state.create_playback_handoff(
        handoff.get("handoffId"),
        handoff.get("requestId"),
        handoff.get("playbackContextId"),
        handoff.get("userName"),
        handoff.get("sourceClientId"),
        handoff.get("targetClientId"),
        base_control_version,
        control_version,
        snapshot,
        prepare_id=handoff.get("prepareId"),
        origin_client_id=handoff.get("originClientId"),
        source_device_session_id=handoff.get("sourceDeviceSessionId"),
        source_connection_nonce=handoff.get("sourceConnectionNonce"),
        source_connection_epoch=handoff.get("sourceConnectionEpoch"),
        target_device_session_id=handoff.get("targetDeviceSessionId"),
        target_connection_nonce=handoff.get("targetConnectionNonce"),
        target_connection_epoch=handoff.get("targetConnectionEpoch"),
    )
    complete_expires_at_ms = _server_time_ms() + HANDOFF_COMPLETE_TIMEOUT_MS
    restored = state.update_playback_handoff(
        restored.get("handoffId"),
        status="ready",
        complete_expires_at_ms=complete_expires_at_ms,
    )
    if handoff.get("contextEpoch") is None:
        savePlaybackHandoff(restored)
    effective_at_server_ms = _effective_at_server_ms(PROTOCOL_TWO_PHASE)
    target_device_session_id = _device_session_id(target_client)
    _send_target_player_play(
        restored.get("targetClientId"),
        restored.get("sourceClientId"),
        restored.get("requestId"),
        target_device_session_id,
        effective_at_server_ms,
        control_version,
        extra_payload={
            "playbackContextId": restored.get("playbackContextId"),
            "deviceSessionId": target_device_session_id,
            "handoffId": restored.get("handoffId"),
            "trackId": context.get("trackId"),
            "positionMs": context.get("positionMs", 0),
            "state": context.get("state") or "playing",
            "completeExpiresAtServerMs": complete_expires_at_ms,
        },
        user_name=restored.get("userName"),
    )
    socketio.start_background_task(
        _expire_handoff_complete_later,
        restored.get("handoffId"),
    )
    return restored


def _send_handoff_release(
    handoff,
    target_client_id,
    reason,
    request_id=None,
    authority_client_id=None,
    source_client_id=None,
):
    if not isinstance(target_client_id, str) or not target_client_id:
        return False
    target_role = None
    for role in ("source", "target"):
        prefix = role[0].lower() + role[1:]
        if handoff.get("%sClientId" % prefix) == target_client_id:
            target_role = role
            break
    exact_handoff = _has_exact_handoff_generations(handoff)
    target_generation = (
        _current_handoff_generation(handoff, target_role)
        if exact_handoff and target_role is not None
        else None
    )
    target_sid = (
        target_generation["sid"]
        if target_generation is not None
        else None
        if exact_handoff
        else state.get_sid_for_client(
            target_client_id,
            user_name=handoff.get("userName"),
        )
    )
    if target_sid is None:
        return False
    playback_context_id = handoff.get("playbackContextId")
    authority_client_id = authority_client_id or handoff.get("sourceClientId")
    target_client = state.get_client(
        target_client_id,
        user_name=handoff.get("userName"),
    )
    if (
        _is_strict_playback_context_v2(target_client)
        and reason == "handoff_completed"
    ):
        _emit_message(
            _build_message(
                "command",
                "playback.handoff.release",
                {
                    "playbackContextId": playback_context_id,
                    "handoffId": handoff.get("handoffId"),
                    "instruction": "pause",
                    "controlVersion": handoff.get("controlVersion"),
                    "newAuthorityClientId": authority_client_id,
                    "newAuthorityDeviceSessionId": handoff.get(
                        "targetDeviceSessionId"
                    ),
                },
            ),
            target_sid,
        )
        return True
    _emit_message(
        _build_message(
            "command",
            "playback.handoff.release",
            {
                "playbackContextId": playback_context_id,
                "handoffId": handoff.get("handoffId"),
                "authorityClientId": authority_client_id,
                "reason": reason,
            },
            requestId=request_id,
            sourceClientId=source_client_id or authority_client_id,
            targetClientId=target_client_id,
        ),
        target_sid,
    )
    return True


def _handle_handoff_start(
    current_user_name,
    current_client,
    payload,
    request_id,
    request_sid,
    _lifecycle_locked=False,
):
    if current_client is None:
        raise PermissionError("Register the device before starting handoff")

    strict_v2 = _is_strict_playback_context_v2(current_client)
    use_v2_context = strict_v2 or _is_context_payload(payload)
    if use_v2_context:
        playback_context_id = _resolve_v2_playback_context_id(
            payload,
            strict_v2=strict_v2,
        )
    else:
        playback_context_id = _resolve_playback_context_id(payload, current_client)
    if not isinstance(playback_context_id, str) or not playback_context_id:
        raise ValueError("playback.handoff.start requires a non-empty playbackContextId")

    context = (
        _get_existing_playback_context(
            playback_context_id,
            current_user_name,
        )
        if use_v2_context
        else _get_or_restore_playback_context(playback_context_id)
    )
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)
    if strict_v2:
        _ensure_playback_context_active(context)
        if not _has_role(current_client, "controller"):
            raise PermissionError("Playback handoff requires the controller role")

    def context_conflict(message: str) -> ControlConflictError:
        fields = {
            "current_control_version": context.get("controlVersion", 0),
        }
        if strict_v2:
            # This Context was loaded and authorized above. Never derive
            # conflict cursors from the incoming request payload.
            fields.update(
                playback_context_id=context["playbackContextId"],
                current_epoch=context["epoch"],
                current_version=context["version"],
                current_queue_revision=context["queueRevision"],
            )
        return ControlConflictError(message, **fields)

    origin_client_id = current_client.get("clientId")
    requested_source_client_id = payload.get("sourceClientId")
    source_client_id = requested_source_client_id or context.get("authorityClientId")
    target_client_id = payload.get("targetClientId")
    if not isinstance(source_client_id, str) or not source_client_id:
        raise ValueError("playback.handoff.start requires a non-empty sourceClientId")
    if not isinstance(target_client_id, str) or not target_client_id:
        raise ValueError("playback.handoff.start requires a non-empty targetClientId")
    if source_client_id == target_client_id:
        raise ValueError("playback.handoff.start source and target must be different")
    if strict_v2 and _lifecycle_locked:
        # Fence reads are authoritative after acquiring the generation locks and dispatch barrier.
        _require_broadcast_pair_action_allowed(
            current_user_name,
            current_client.get("clientId"),
            current_client.get("deviceSessionId"),
        )
        _require_broadcast_fence_action_allowed(
            current_user_name,
            getBroadcastFenceForContext(
                current_user_name,
                playback_context_id,
            ),
        )
        _require_broadcast_pair_action_allowed(
            current_user_name,
            target_client_id,
            payload.get("targetDeviceSessionId"),
        )
    if not _lifecycle_locked:
        lifecycle_keys = tuple(
            key
            for key in (
                _physical_generation_key(current_user_name, source_client_id),
                _physical_generation_key(current_user_name, target_client_id),
                _physical_generation_key(current_user_name, origin_client_id),
            )
            if key is not None
        )

        def resolve_context_handoffs():
            return getActivePlaybackHandoffs(playback_context_id)

        with _handoff_lifecycle_scope(
            resolve_context_handoffs,
            base_keys=lifecycle_keys,
        ):
            with _ordinary_control_dispatch_barrier(playback_context_id):
                locked_client = state.get_client_for_sid(request_sid)
                if (
                    locked_client is None
                    or locked_client.get("clientId") != origin_client_id
                    or locked_client.get("deviceSessionId")
                    != current_client.get("deviceSessionId")
                ):
                    raise PermissionError(
                        "Playback handoff requester physical generation changed"
                    )
                # Reuse the connection for synchronous admission, including its independent
                # database transactions. The target's ready/complete events run in later requests.
                with connection_scope(reuse=True) if strict_v2 else nullcontext():
                    return _handle_handoff_start(
                        current_user_name,
                        locked_client,
                        payload,
                        request_id,
                        request_sid,
                        _lifecycle_locked=True,
                    )

    existing_handoff = (
        state.get_playback_handoff_by_request(
            current_user_name,
            origin_client_id,
            request_id,
        )
        or getPlaybackHandoffByRequest(
            current_user_name,
            origin_client_id,
            request_id,
        )
    )
    if existing_handoff is not None:
        _ensure_handoff_for_user(existing_handoff, current_user_name)
        if existing_handoff.get("playbackContextId") != playback_context_id:
            raise context_conflict(
                "Playback handoff requestId already belongs to another context"
            )
        if (
            requested_source_client_id is not None
            and existing_handoff.get("sourceClientId") != requested_source_client_id
        ):
            raise context_conflict(
                "Playback handoff requestId already belongs to another source"
            )
        if existing_handoff.get("targetClientId") != target_client_id:
            raise context_conflict(
                "Playback handoff requestId already belongs to another target"
            )
        if strict_v2 and existing_handoff.get(
            "targetDeviceSessionId"
        ) != payload.get("targetDeviceSessionId"):
            raise context_conflict(
                "Playback handoff requestId already belongs to another target device"
            )
        if strict_v2:
            existing_base_control_version = payload.get("baseControlVersion")
            if existing_base_control_version is None:
                existing_base_control_version = context.get("controlVersion", 0)
            if existing_handoff.get("baseControlVersion") != (
                existing_base_control_version
            ):
                raise context_conflict(
                    "Playback handoff requestId already belongs to another control baseline"
                )
        expired_handoff = _expire_stale_handoff(existing_handoff)
        if expired_handoff is not None:
            existing_handoff = expired_handoff
        else:
            try:
                existing_handoff = _rebuild_handoff_prepare_if_missing(
                    existing_handoff,
                    context,
                    request_sid,
                    strict_v2=strict_v2,
                )
                existing_handoff = _restore_ready_handoff_if_missing(
                    existing_handoff,
                    context,
                    strict_v2=strict_v2,
                )
            except PlaybackAuthorityMismatchError:
                raise context_conflict(
                    "Playback handoff already in progress"
                )
        _send_handoff_start_ack(
            request_id,
            existing_handoff,
            duplicate=True,
            strict_v2=strict_v2,
        )
        return existing_handoff

    for active_handoff in getActivePlaybackHandoffs(playback_context_id):
        _ensure_handoff_for_user(active_handoff, current_user_name)
        requested_target_device_session_id = payload.get("targetDeviceSessionId")
        requested_base_control_version = payload.get("baseControlVersion")
        if requested_base_control_version is None:
            requested_base_control_version = context.get("controlVersion", 0)
        if strict_v2:
            if not _handoff_start_matches_frozen_request(
                active_handoff,
                current_user_name,
                playback_context_id,
                source_client_id,
                target_client_id,
                requested_target_device_session_id,
                origin_client_id,
                requested_base_control_version,
            ):
                raise ControlConflictError(
                    "Playback handoff already in progress",
                    current_control_version=context.get("controlVersion", 0),
                    playback_context_id=context.get("playbackContextId"),
                    current_epoch=context.get("epoch"),
                    current_version=context.get("version"),
                    current_queue_revision=context.get("queueRevision"),
                )
            if _expire_stale_handoff(active_handoff) is not None:
                continue
            active_handoff = _rebuild_handoff_prepare_if_missing(
                active_handoff,
                context,
                request_sid,
                strict_v2=True,
            )
            _send_handoff_start_ack(
                request_id,
                active_handoff,
                duplicate=True,
                strict_v2=True,
            )
            return active_handoff
        if _expire_stale_handoff(active_handoff) is not None:
            continue
        raise ControlConflictError(
            "Playback handoff already in progress",
            current_control_version=context.get("controlVersion", 0),
            playback_context_id=context.get("playbackContextId"),
            current_epoch=context.get("epoch"),
            current_version=context.get("version"),
            current_queue_revision=context.get("queueRevision"),
        )

    if context.get("authorityClientId") != source_client_id:
        raise PermissionError("sourceClientId must be the current authority")
    if (
        current_client.get("clientId") != source_client_id
        and not _has_role(current_client, "controller")
    ):
        raise PermissionError("Only handoff source or a controller can start handoff")

    source_device_session_id = context.get("authorityDeviceSessionId")
    source_generation = state.get_current_physical_generation(
        current_user_name,
        source_client_id,
        source_device_session_id,
    )
    source_client = state.get_client(
        source_client_id,
        user_name=current_user_name,
    )
    if source_client is not None and source_client.get("userName") != current_user_name:
        raise PermissionError("Handoff source belongs to another user")
    if source_client is None or source_generation is None:
        raise PlaybackAuthorityOfflineError("Playback context authority is offline")
    if not socketio.server.manager.is_connected(
        source_generation["sid"],
        namespace="/emo",
    ):
        raise PlaybackAuthorityOfflineError(
            "Playback context authority socket is unavailable"
        )
    if strict_v2:
        if not _has_role(source_client, "player"):
            raise PermissionError("Playback context authority must be a player")
        try:
            requireEffectiveAtPlayer(
                state,
                current_user_name,
                source_client_id,
                required_capabilities=(
                    CAPABILITY_PLAYBACK_CONTEXT_V2,
                    CAPABILITY_EFFECTIVE_AT,
                    CAPABILITY_CAN_PAUSE,
                ),
                require_broadcast=False,
            )
        except EffectiveAtEligibilityError as exc:
            if exc.reason == "capability_required":
                raise CapabilityRequiredError(str(exc)) from exc
            raise context_conflict(str(exc)) from exc
        if (
            source_client.get("deviceSessionId")
            != context.get("authorityDeviceSessionId")
        ):
            raise PlaybackAuthorityOfflineError(
                "Playback context authority device is unavailable"
            )
        try:
            validateBroadcastSourceState(
                context,
                getDevicePlaybackState(
                    playback_context_id,
                    source_client_id,
                ),
                now_ms=_server_time_ms(),
                has_unsettled_controls=bool(
                    listPendingPlaybackControlTransactions(
                        playback_context_id,
                        context["epoch"],
                    )
                ),
            )
        except EffectiveAtEligibilityError as exc:
            raise context_conflict(str(exc)) from exc

    requested_target_device_session_id = payload.get("targetDeviceSessionId")
    if strict_v2 and (
        not isinstance(requested_target_device_session_id, str)
        or not requested_target_device_session_id
    ):
        raise ValueError(
            "playback.handoff.start requires a non-empty targetDeviceSessionId"
        )
    target_client = state.get_client(
        target_client_id,
        user_name=current_user_name,
    )
    if target_client is None and state.get_client(target_client_id) is not None:
        raise PermissionError("Cross-user handoff is not allowed")
    if target_client is None:
        raise LookupError("Handoff target client is offline")
    target_device_session_id = (
        requested_target_device_session_id
        if strict_v2
        else _device_session_id(target_client)
    )
    target_generation = state.get_current_physical_generation(
        current_user_name,
        target_client_id,
        target_device_session_id,
    )
    if target_generation is None:
        raise LookupError("Handoff target physical generation is offline")
    target_sid = target_generation["sid"]
    if strict_v2 and not socketio.server.manager.is_connected(
        target_sid,
        namespace="/emo",
    ):
        raise LookupError("Handoff target physical generation is offline")
    if target_client.get("userName") != current_user_name:
        raise PermissionError("Cross-user handoff is not allowed")
    if not _has_role(target_client, "player"):
        raise PermissionError("Handoff target must be a player")
    if _is_strict_playback_context_v2(target_client):
        if not (
            _client_supports(target_client, CAPABILITY_EFFECTIVE_AT)
            and _client_supports(target_client, CAPABILITY_PLAYBACK_PREPARE)
            and _client_supports(target_client, CAPABILITY_CAN_PLAY)
        ):
            raise CapabilityRequiredError(
                "Handoff target requires playbackPrepare, effectiveAtPlayback, and canPlay"
            )
        try:
            requireEffectiveAtPlayer(
                state,
                current_user_name,
                target_client_id,
                require_broadcast=False,
                required_capabilities=(
                    CAPABILITY_PLAYBACK_CONTEXT_V2,
                    CAPABILITY_PLAYBACK_PREPARE,
                    CAPABILITY_EFFECTIVE_AT,
                    CAPABILITY_CAN_PLAY,
                    CAPABILITY_CAN_PAUSE,
                    CAPABILITY_CAN_SEEK,
                ),
            )
        except EffectiveAtEligibilityError as exc:
            raise context_conflict(str(exc)) from exc
    elif not (
        _client_supports(target_client, CAPABILITY_EFFECTIVE_AT)
        and _client_supports(target_client, CAPABILITY_PLAYBACK_PREPARE)
    ):
        raise PermissionError(
            "Handoff target must support playbackPrepare and effectiveAtPlayback"
        )

    base_control_version = payload.get("baseControlVersion")
    if base_control_version is None:
        base_control_version = context.get("controlVersion", 0)
    if base_control_version != context.get("controlVersion", 0):
        raise context_conflict(
            "Playback control version conflict"
        )

    handoff_id = payload.get("handoffId") or _new_handoff_id()
    if not isinstance(handoff_id, str) or not handoff_id:
        raise ValueError("handoffId must be a non-empty string")
    control_version = context.get("controlVersion", 0) + 1
    prepare_id = _new_prepare_id()
    now_ms = _server_time_ms()
    prepare_expires_at_ms = now_ms + HANDOFF_PREPARE_TIMEOUT_MS
    snapshot = dict(context)
    snapshot["handoffControlVersion"] = control_version
    snapshot["prepareId"] = prepare_id
    snapshot["prepareExpiresAtMs"] = prepare_expires_at_ms
    if strict_v2 and target_device_session_id != _device_session_id(target_client):
        raise PermissionError("Handoff target device generation changed")
    try:
        handoff = state.create_playback_handoff(
            handoff_id,
            request_id,
            playback_context_id,
            current_user_name,
            source_client_id,
            target_client_id,
            base_control_version,
            control_version,
            snapshot,
            prepare_id=prepare_id,
            origin_client_id=origin_client_id,
            source_device_session_id=(
                source_generation["deviceSessionId"]
                if source_generation is not None
                else None
            ),
            source_connection_nonce=(
                source_generation["connectionNonce"]
                if source_generation is not None
                else None
            ),
            source_connection_epoch=(
                source_generation["connectionEpoch"]
                if source_generation is not None
                else None
            ),
            target_device_session_id=(
                target_generation["deviceSessionId"]
                if target_generation is not None
                else None
            ),
            target_connection_nonce=(
                target_generation["connectionNonce"]
                if target_generation is not None
                else None
            ),
            target_connection_epoch=(
                target_generation["connectionEpoch"]
                if target_generation is not None
                else None
            ),
        )
    except PlaybackAuthorityMismatchError:
        raise context_conflict(
            "Playback handoff already in progress"
        )
    try:
        persisted_handoff, _created = createStrictPlaybackHandoff(
            playback_context_id,
            handoff,
            target_device_session_id,
            restore_target_queue=strict_v2 and target_client.get("handoffRestoreVersion") == 1,
        )
    except Exception:
        state.discard_playback_handoff(handoff_id)
        raise
    handoff = state.update_playback_handoff(
        handoff_id,
        snapshot=persisted_handoff.get("snapshot") or {},
    ) or persisted_handoff
    frozen_snapshot = handoff.get("snapshot") or {}

    commit_payload = {
        "userName": current_user_name,
        "handoffId": handoff["handoffId"],
        "playbackContextId": playback_context_id,
        "sourceClientId": source_client_id,
        "targetClientId": target_client_id,
        "originClientId": origin_client_id,
        "targetDeviceSessionId": target_device_session_id,
        "sourceDeviceSessionId": handoff.get("sourceDeviceSessionId"),
        "sourceConnectionNonce": handoff.get("sourceConnectionNonce"),
        "sourceConnectionEpoch": handoff.get("sourceConnectionEpoch"),
        "targetConnectionNonce": handoff.get("targetConnectionNonce"),
        "targetConnectionEpoch": handoff.get("targetConnectionEpoch"),
        "timelineId": frozen_snapshot.get("timelineId")
        or f"playback:{playback_context_id}",
        "queueSongIds": list(frozen_snapshot.get("queueSongIds") or []),
        "currentIndex": frozen_snapshot.get("currentIndex", 0),
        "trackId": frozen_snapshot.get("trackId"),
        "positionMs": frozen_snapshot.get("positionMs", 0),
        "state": frozen_snapshot.get("state") or "stopped",
        "queueRevision": frozen_snapshot.get("sourceQueueRevision", 0),
        "baseControlVersion": base_control_version,
        "controlVersion": control_version,
        "_strictV2Handoff": strict_v2,
    }
    prepare = state.create_prepare(
        prepare_id,
        "playback.handoff.start",
        commit_payload["timelineId"],
        [target_client_id],
        [target_client_id],
        control_version,
        commit_payload,
        now_ms,
        prepare_expires_at_ms,
        request_sid=request_sid,
        request_id=request_id,
    )
    prepare_payload = {
        "prepareId": prepare_id,
        "handoffId": handoff["handoffId"],
        "playbackContextId": playback_context_id,
        "deviceSessionId": target_device_session_id,
        "sourceClientId": source_client_id,
        "authorityClientId": source_client_id,
        "authorityDeviceSessionId": handoff.get(
            "sourceDeviceSessionId"
        ),
        "queueSongIds": list(frozen_snapshot.get("queueSongIds") or []),
        "currentIndex": frozen_snapshot.get(
            "currentIndex",
            0,
        ),
        "trackId": frozen_snapshot.get("trackId"),
        "positionMs": frozen_snapshot.get(
            "positionMs",
            0,
        ),
        "positionSampledAtServerMs": frozen_snapshot.get(
            "positionSampledAtServerMs"
        ),
        "playbackRate": frozen_snapshot.get(
            "playbackRate",
            1.0,
        ),
        "controlVersion": (
            base_control_version if strict_v2 else control_version
        ),
        "sourceEpoch": frozen_snapshot.get("sourceEpoch"),
        "sourceVersion": frozen_snapshot.get("sourceVersion"),
        "sourceQueueRevision": frozen_snapshot.get("sourceQueueRevision"),
    }
    if frozen_snapshot.get("timelineId"):
        prepare_payload["timelineId"] = frozen_snapshot["timelineId"]
    if strict_v2:
        try:
            if not _send_playback_prepare(prepare, prepare_payload):
                raise RuntimeError("Handoff prepare could not be enqueued")
        except Exception as exc:
            state.finish_prepare_if_preparing(prepare_id, "failed")
            terminal = terminateStrictPlaybackHandoff(
                playback_context_id,
                handoff_id,
                current_user_name,
                "failed",
                error_code="prepare_failed",
                error_message="Handoff prepare could not be enqueued",
            )
            failed = handoff if terminal is None else terminal[0]
            state.update_playback_handoff(
                handoff_id,
                status="failed",
                error_code="prepare_failed",
                error_message="Handoff prepare could not be enqueued",
            )
            logger.error(
                "Strict handoff prepare enqueue failed for %s: %s",
                handoff_id,
                type(exc).__name__,
            )
            _run_post_commit_push(
                "playback.handoff.start",
                request_id,
                lambda: _broadcast_handoff_cancel(
                    failed,
                    "prepare_failed",
                    include_sid=request_sid,
                ),
            )
            raise RuntimeError(
                "Handoff prepare could not be enqueued"
            ) from exc
    _send_handoff_start_ack(
        request_id,
        handoff,
        strict_v2=strict_v2,
    )
    if not strict_v2:
        _run_post_commit_push(
            "playback.handoff.start",
            request_id,
            lambda: _send_playback_prepare(prepare, prepare_payload),
        )
    _run_post_commit_push(
        "playback.handoff.start",
        request_id,
        lambda: socketio.start_background_task(
            _expire_prepare_later,
            prepare_id,
        ),
    )
    return handoff


def _handle_handoff_complete(
    current_user_name: str,
    current_client: Optional[Dict[str, object]],
    payload: Dict[str, object],
    request_id: str,
    request_sid: Optional[str] = None,
    _handoff_lifecycle_locked: bool = False,
) -> Dict[str, object]:
    if current_client is None:
        raise PermissionError("Register the device before completing handoff")
    _reject_session_id_for_strict_v2(
        payload,
        _is_strict_playback_context_v2(current_client),
    )

    handoff_id = payload.get("handoffId")
    if not isinstance(handoff_id, str) or not handoff_id:
        raise ValueError("playback.handoff.complete requires a non-empty handoffId")
    strict_v2 = _is_strict_playback_context_v2(current_client)
    handoff = (
        getPlaybackHandoff(handoff_id)
        if strict_v2
        else state.get_playback_handoff(handoff_id)
        or getPlaybackHandoff(handoff_id)
    )
    if handoff is None:
        raise LookupError("Playback handoff not found")
    if strict_v2 and not _handoff_lifecycle_locked:
        with _locked_handoff_lifecycle(handoff_id):
            return _handle_handoff_complete(
                current_user_name,
                current_client,
                payload,
                request_id,
                request_sid=request_sid,
                _handoff_lifecycle_locked=True,
            )
    if strict_v2:
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            raise LookupError("Playback handoff not found")
    _ensure_handoff_for_user(handoff, current_user_name)
    if handoff.get("targetClientId") != current_client.get("clientId"):
        raise PermissionError("playback.handoff.complete sender must be targetClientId")

    if strict_v2:
        playback_context_id = payload.get("playbackContextId")
        if playback_context_id != handoff.get("playbackContextId"):
            raise ValueError("playback.handoff.complete playbackContextId does not match")
        playback_context = _get_or_restore_playback_context(playback_context_id)
        if playback_context is None:
            raise LookupError("Playback context not found")
        _ensure_playback_context_for_user(playback_context, current_user_name)
        _ensure_playback_context_active(playback_context)
        target_device_session_id = handoff.get("targetDeviceSessionId")
        if (
            target_device_session_id != current_client.get("deviceSessionId")
            or target_device_session_id != payload.get("deviceSessionId")
        ):
            raise PermissionError(
                "playback.handoff.complete device does not match handoff target"
            )
        source_generation, target_generation = (
            _require_current_handoff_generations(
            handoff,
            target_expected_sid=request_sid,
            require_source=handoff.get("status") != "completed",
        )
        )
        if source_generation is None:
            source_generation = {
                "clientId": handoff.get("sourceClientId"),
                "deviceSessionId": handoff.get("sourceDeviceSessionId"),
                "connectionNonce": handoff.get("sourceConnectionNonce"),
                "connectionEpoch": handoff.get("sourceConnectionEpoch"),
            }
        if handoff.get("status") not in (
            "committed",
            "committing",
            "completed",
        ):
            raise ControlConflictError(
                "Playback handoff is not committing",
                current_control_version=handoff.get("controlVersion"),
            )
        server_received_at_ms = _server_time_ms()
        if handoff.get("status") != "completed":
            clock_gate = state.get_clock_gate_for_client(
                current_user_name,
                target_generation["clientId"],
            )
            if (
                clock_gate is None
                or clock_gate.get("sid") != target_generation["sid"]
                or clock_gate.get("connectionNonce")
                != target_generation["connectionNonce"]
                or not isClockGateReady(
                    clock_gate,
                    now_ms=server_received_at_ms,
                )
            ):
                raise ControlConflictError(
                    "Handoff target clock gate is not current",
                    current_control_version=handoff.get("controlVersion"),
                )
        try:
            result = completeStrictPlaybackHandoff(
                playback_context_id,
                handoff_id,
                current_user_name,
                current_client.get("clientId"),
                target_device_session_id,
                position_ms=payload.get("positionMs"),
                queue_index=payload.get("queueIndex"),
                track_id=payload.get("trackId"),
                state=payload.get("state"),
                position_sampled_at_server_ms=payload.get(
                    "positionSampledAtServerMs"
                ),
                playback_rate=payload.get("playbackRate"),
                applied_control_version=payload.get(
                    "appliedControlVersion"
                ),
                client_seq=payload.get("clientSeq"),
                server_received_at_ms=server_received_at_ms,
                expected_source_client_id=source_generation["clientId"],
                expected_source_device_session_id=(
                    source_generation["deviceSessionId"]
                ),
                expected_source_connection_nonce=(
                    source_generation["connectionNonce"]
                ),
                expected_source_connection_epoch=(
                    source_generation["connectionEpoch"]
                ),
                expected_target_connection_nonce=(
                    target_generation["connectionNonce"]
                ),
                expected_target_connection_epoch=(
                    target_generation["connectionEpoch"]
                ),
            )
        except ValueError as exc:
            if str(exc) == "Playback handoff is not committing":
                raise ControlConflictError(
                    str(exc),
                    current_control_version=handoff.get("controlVersion"),
                )
            raise
        if result is None:
            raise LookupError("Playback handoff not found")
        updated_context, completed_handoff, device_state, _mutated = result
        if result.terminalized:
            state.restore_playback_context(playback_context_id, updated_context)
            state.update_playback_handoff(
                handoff_id,
                status=completed_handoff.get("status"),
                error_code=completed_handoff.get("errorCode"),
                error_message=completed_handoff.get("errorMessage"),
            )
            completed_handoff["_completionTimedOut"] = True
            return completed_handoff
        if result.retired_context is not None:
            retired_context = result.retired_context
            state.restore_playback_context(
                retired_context["playbackContextId"],
                retired_context,
            )
            completed_handoff["_retiredStandbyPlaybackContextId"] = (
                retired_context["playbackContextId"]
            )
        if result.mutated:
            completed_handoff["_completionMutated"] = True
            completed_handoff["_bindingMutation"] = {
                "mutated": result.mutated,
                "affectedAuthorityPairs": result.affected_authority_pairs,
            }
        state.restore_playback_context(playback_context_id, updated_context)
        for lease in result.transferred_follow_leases:
            state.transfer_follow_relationship_source(
                lease,
                completed_handoff["sourceClientId"],
            )
        if device_state is not None:
            state.record_device_playback_state(
                playback_context_id,
                target_device_session_id,
                current_client.get("clientId"),
                current_user_name,
                device_state,
                is_authority=True,
                mode="handoff",
            )
        state.update_playback_handoff(handoff_id, status="completed")
        return completed_handoff

    playback_context_id = payload.get("playbackContextId") or handoff.get("playbackContextId")
    if playback_context_id != handoff.get("playbackContextId"):
        raise ValueError("playback.handoff.complete playbackContextId does not match")
    expected_control_version = handoff.get("controlVersion")
    if expected_control_version is None:
        expected_control_version = (handoff.get("snapshot") or {}).get("handoffControlVersion")
    control_version = payload.get("controlVersion", expected_control_version)
    if control_version != expected_control_version:
        raise ControlConflictError(
            "Playback control version conflict",
            current_control_version=expected_control_version,
        )

    context = _get_or_restore_playback_context(playback_context_id)
    if context is None:
        raise LookupError("Playback context not found")
    _ensure_playback_context_for_user(context, current_user_name)

    if handoff.get("status") == "ready":
        expired_handoff = _expire_handoff_complete(handoff_id)
        if expired_handoff is not None:
            handoff = expired_handoff
    if handoff.get("status") == "completed":
        _send_ack(
            request_id,
            {
                "completed": True,
                "duplicate": True,
                "handoffId": handoff_id,
                "playbackContextId": playback_context_id,
                "authorityClientId": handoff.get("targetClientId"),
            },
        )
        return handoff
    if handoff.get("status") != "ready":
        raise ControlConflictError(
            "Playback handoff is not ready",
            current_control_version=expected_control_version,
        )

    playback_payload = dict(payload)
    playback_payload.setdefault("state", context.get("state") or "playing")
    playback_payload.setdefault("trackId", context.get("trackId"))
    playback_payload.setdefault("positionMs", context.get("positionMs", 0))
    playback_payload.setdefault("queueSongIds", context.get("queueSongIds") or [])
    playback_payload.setdefault("currentIndex", context.get("currentIndex", 0))

    try:
        updated_context = state.transfer_playback_authority(
            playback_context_id,
            handoff.get("sourceClientId"),
            handoff.get("targetClientId"),
            target_device_session_id=handoff.get("targetDeviceSessionId"),
            expected_control_version=handoff.get("baseControlVersion"),
            next_control_version=control_version,
            playback_state=playback_payload,
            origin_client_id=handoff.get("originClientId"),
        )
    except PlaybackAuthorityMismatchError as exc:
        raise PermissionError(
            f"Current authority is {exc.current_authority_client_id}"
        )
    except PlaybackControlVersionMismatchError as exc:
        raise ControlConflictError(
            "Playback control version conflict",
            current_control_version=exc.current_control_version,
        )
    if updated_context is None:
        raise LookupError("Playback context not found")

    target_device_state = state.record_device_playback_state(
        playback_context_id,
        _device_session_id(current_client),
        current_client.get("clientId"),
        current_user_name,
        playback_payload,
        is_authority=True,
        mode="handoff",
    )
    updated_handoff = state.update_playback_handoff(handoff_id, status="completed")
    if updated_handoff is None:
        handoff = dict(handoff)
        handoff["status"] = "completed"
    else:
        handoff = updated_handoff
    savePlaybackHandoff(handoff)
    _update_playback_context_snapshot(current_user_name, updated_context)
    _save_device_playback_state_snapshot(current_user_name, target_device_state)

    _send_handoff_release(
        handoff,
        handoff.get("sourceClientId"),
        "handoff_completed",
        request_id=f"{request_id}-release" if request_id else None,
        authority_client_id=handoff.get("targetClientId"),
        source_client_id=handoff.get("targetClientId"),
    )

    _send_ack(
        request_id,
        {
            "completed": True,
            "handoffId": handoff_id,
            "playbackContextId": playback_context_id,
            "authorityClientId": handoff.get("targetClientId"),
            "playback": updated_context,
        },
    )
    _broadcast_playback_context_state_v2(current_user_name, playback_context_id)
    return handoff


def _handle_handoff_cancel(
    current_user_name,
    current_client,
    payload,
    request_id,
    request_sid=None,
    _handoff_lifecycle_locked=False,
):
    if current_client is None:
        raise PermissionError("Register the device before canceling handoff")
    _reject_session_id_for_strict_v2(
        payload,
        _is_strict_playback_context_v2(current_client),
    )
    handoff_id = payload.get("handoffId")
    if not isinstance(handoff_id, str) or not handoff_id:
        raise ValueError("playback.handoff.cancel requires a non-empty handoffId")
    handoff = state.get_playback_handoff(handoff_id) or getPlaybackHandoff(handoff_id)
    if handoff is None:
        raise LookupError("Playback handoff not found")
    _ensure_handoff_for_user(handoff, current_user_name)
    strict_v2 = _is_strict_playback_context_v2(current_client)
    if strict_v2:
        if not _handoff_lifecycle_locked:
            sender_key = _physical_generation_key(
                current_user_name,
                current_client.get("clientId"),
            )
            with _handoff_lifecycle_scope(
                lambda: tuple(
                    item
                    for item in (getPlaybackHandoff(handoff_id),)
                    if item is not None
                ),
                base_keys=() if sender_key is None else (sender_key,),
            ):
                with _ordinary_control_dispatch_barrier(
                    handoff["playbackContextId"]
                ):
                    locked_client = state.get_client_for_sid(request_sid)
                    if (
                        locked_client is None
                        or locked_client.get("clientId")
                        != current_client.get("clientId")
                        or locked_client.get("deviceSessionId")
                        != current_client.get("deviceSessionId")
                    ):
                        raise PermissionError(
                            "Playback handoff cancel sender generation changed"
                        )
                    return _handle_handoff_cancel(
                        current_user_name,
                        locked_client,
                        payload,
                        request_id,
                        request_sid=request_sid,
                        _handoff_lifecycle_locked=True,
                    )
        handoff = getPlaybackHandoff(handoff_id)
        if handoff is None:
            raise LookupError("Playback handoff not found")
        if payload.get("playbackContextId") != handoff.get("playbackContextId"):
            raise ValueError("playback.handoff.cancel playbackContextId does not match")
        reason = payload.get("reason") or "cancelled"
        error_code = payload.get("errorCode")
        error_message = payload.get("errorMessage")
        commit_failed = reason == "commit_failed"
        if commit_failed != (error_code == "commit_failed"):
            raise ValueError(
                "commit_failed reason and errorCode must be paired"
            )
        if not commit_failed and (
            error_code is not None or error_message is not None
        ):
            raise ValueError(
                "playback.handoff.cancel error fields require commit_failed"
            )
        sender_role = None
        if current_client.get("clientId") == handoff.get("sourceClientId"):
            sender_role = "source"
        elif current_client.get("clientId") == handoff.get("targetClientId"):
            sender_role = "target"
        if commit_failed and sender_role != "target":
            raise PermissionError(
                "Only the frozen handoff target can report commit_failed"
            )
        sender_generation = None
        if commit_failed:
            sender_generation = _current_handoff_generation(
                handoff,
                "target",
                expected_sid=request_sid,
            )
            if sender_generation is None:
                raise PermissionError(
                    "Playback handoff commit failure sender generation changed"
                )
        status = handoff.get("status")
        if status == "cancelled" and not commit_failed:
            _send_ack(request_id)
            return handoff
        if (
            status == "failed"
            and commit_failed
            and handoff.get("errorCode") == "commit_failed"
        ):
            _send_ack(request_id)
            return handoff
        if status in {"completed", "failed", "timed_out"}:
            raise ControlConflictError(
                "Playback handoff is already terminal",
                current_control_version=handoff.get("controlVersion"),
            )
        if current_client.get("clientId") not in (
            handoff.get("sourceClientId"),
            handoff.get("targetClientId"),
            handoff.get("originClientId"),
        ):
            raise PermissionError("Only handoff members can cancel handoff")
        if sender_role is not None and sender_generation is None:
            sender_generation = _current_handoff_generation(
                handoff,
                sender_role,
                expected_sid=request_sid,
            )
            if sender_generation is None:
                raise PermissionError(
                    "Playback handoff cancel sender generation changed"
                )
        terminal_status = "failed" if commit_failed else "cancelled"
        terminal_result = terminateStrictPlaybackHandoff(
            handoff.get("playbackContextId"),
            handoff_id,
            current_user_name,
            terminal_status,
            error_code=error_code if commit_failed else None,
            error_message=error_message if commit_failed else None,
            expected_generation_role=sender_role,
            expected_device_session_id=(
                None
                if sender_generation is None
                else sender_generation["deviceSessionId"]
            ),
            expected_connection_nonce=(
                None
                if sender_generation is None
                else sender_generation["connectionNonce"]
            ),
            expected_connection_epoch=(
                None
                if sender_generation is None
                else sender_generation["connectionEpoch"]
            ),
            allow_restore_pending_cleanup=True,
        )
        if terminal_result is None:
            raise LookupError("Playback handoff not found")
        handoff, transitioned = terminal_result
        if handoff.get("status") != terminal_status:
            raise ControlConflictError(
                "Playback handoff is already terminal",
                current_control_version=handoff.get("controlVersion"),
            )
        state.update_playback_handoff(
            handoff_id,
            status=terminal_status,
            error_code=error_code if commit_failed else None,
            error_message=error_message if commit_failed else None,
        )
        if handoff.get("prepareId"):
            state.finish_prepare_if_preparing(
                handoff["prepareId"],
                terminal_status,
            )
        _send_ack(request_id)
        if not transitioned:
            return handoff
        _run_post_commit_push(
            "playback.handoff.cancel",
            request_id,
            lambda: _broadcast_handoff_cancel(
                    handoff,
                    reason,
                    include_sid=request_sid,
            ),
        )
        _run_post_commit_push(
            "playback.handoff.cancel",
            request_id,
            lambda: _broadcast_handoff_status(
                    handoff,
                    include_sid=request_sid,
            ),
        )
        return handoff
    if handoff.get("status") == "ready":
        expired_handoff = _expire_handoff_complete(handoff_id)
        if expired_handoff is not None:
            handoff = expired_handoff
    if handoff.get("status") == "completed":
        _send_ack(request_id, {"ignored": True, "handoffId": handoff_id, "status": "completed"})
        return handoff
    if handoff.get("status") in ("canceled", "timed_out", "aborted", "superseded"):
        _send_ack(
            request_id,
            {
                "ignored": True,
                "handoffId": handoff_id,
                "status": handoff.get("status"),
            },
        )
        return handoff
    if current_client.get("clientId") not in (
        handoff.get("sourceClientId"),
        handoff.get("targetClientId"),
    ):
        raise PermissionError("Only handoff source or target can cancel handoff")
    previous_status = handoff.get("status")
    updated_handoff = state.update_playback_handoff(handoff_id, status="canceled")
    if updated_handoff is None:
        handoff = dict(handoff)
        handoff["status"] = "canceled"
    else:
        handoff = updated_handoff
    savePlaybackHandoff(handoff)
    prepare_id = handoff.get("prepareId")
    if prepare_id:
        state.finish_prepare_if_preparing(prepare_id, "canceled")
    if previous_status in ("preparing", "ready", "committed"):
        _send_handoff_release(
            handoff,
            handoff.get("targetClientId"),
            "canceled",
            request_id=request_id,
            authority_client_id=handoff.get("sourceClientId"),
            source_client_id=current_client.get("clientId"),
        )
    context = _get_or_restore_playback_context(handoff.get("playbackContextId"))
    _send_ack(
        request_id,
        {
            "canceled": True,
            "handoffId": handoff_id,
            "status": "canceled",
            "authorityClientId": None if context is None else context.get("authorityClientId"),
            "sourceKeptAuthority": (
                context is not None
                and context.get("authorityClientId") == handoff.get("sourceClientId")
            ),
        },
    )
    return handoff


class EmoNamespace(Namespace):
    def on_connect(self):
        if not current_app.config["WEBAPP"].get("emo_ws_enabled", True):
            return False
        if not strict_v2_safety.accepts_connections():
            return False
        remote_address = request.remote_addr or "unknown"
        session_info = state.try_register_session(
            request.sid,
            remote_address,
            strict_v2_safety.limit("unauthenticated_connections_per_ip"),
        )
        if session_info is None:
            _log_emo_event(
                logging.WARNING,
                "socket_connect",
                result="rate_limited",
            )
            return False
        _log_socket_access("connect")
        _log_emo_event(logging.INFO, "socket_connect", sid=request.sid)

    def on_disconnect(self, _reason=None):
        observed_session = state.get_session(request.sid) or {}
        observed_client = state.get_client_for_sid(request.sid)
        observed_generation = _follow_connection_generation(
            observed_client,
            observed_session,
        )
        lifecycle_key = _physical_generation_key(
            observed_session.get("userName"),
            observed_session.get("clientId"),
        )
        handoff_transitions = []

        def resolve_disconnect_handoffs():
            return _active_handoffs_for_generation(observed_generation)

        with _handoff_lifecycle_scope(
            resolve_disconnect_handoffs,
            base_keys=() if lifecycle_key is None else (lifecycle_key,),
        ):
            current_session = state.get_session(request.sid) or {}
            current_client = state.get_client_for_sid(request.sid)
            current_generation = _follow_connection_generation(
                current_client,
                current_session,
            )
            if (
                observed_generation is not None
                and current_generation == observed_generation
            ):
                try:
                    _follow, handoff_transitions = (
                        _mark_profile_connection_unavailable(
                            current_client,
                            current_session,
                        )
                    )
                except Exception:
                    logger.exception(
                        "Unable to transition profile state for disconnect"
                    )
                _settle_authority_connection_controls_unknown(
                    current_generation["userName"],
                    current_generation["clientId"],
                    current_generation["deviceSessionId"],
                    current_generation["connectionNonce"],
                    lifecycle_locked=True,
                )
            session_info, client_info = state.unregister_session(request.sid)
            if session_info is not None and session_info.get("connectionNonce"):
                connection_nonce = session_info["connectionNonce"]
                strict_request_cache.clear_connection(connection_nonce)
                state.clear_strict_feedback_connection(connection_nonce)
                strict_v2_safety.clear_connection(connection_nonce)
                with _source_terminal_replay_lock:
                    _source_terminal_replays.pop(connection_nonce, None)
        _log_socket_access("disconnect")
        _log_emo_event(logging.INFO, "socket_disconnect", sid=request.sid)
        _emit_handoff_terminal_outcomes(
            handoff_transitions,
            "playback.handoff.cancel",
        )
        if client_info is not None:
            _suspend_strict_broadcasts_for_authority_disconnect(client_info)
            _broadcast_clients(client_info["userName"])
        elif session_info is not None and session_info.get("userName"):
            _broadcast_clients(session_info["userName"])

    def on_message(self, message):
        g.emo_request_started_at = time.monotonic()
        if not isinstance(message, dict):
            _log_emo_event(logging.WARNING, "bad_message", result="bad_request", reason="message_not_object")
            disconnect(sid=request.sid, namespace="/emo")
            return

        action = message.get("action")
        request_id = message.get("requestId")
        if (
            not isinstance(action, str)
            or not action.strip()
            or not isinstance(request_id, str)
            or not request_id.strip()
        ):
            _log_emo_event(
                logging.WARNING,
                "bad_message",
                result="bad_request",
                reason="invalid_correlation",
            )
            disconnect(sid=request.sid, namespace="/emo")
            return
        g.emo_request_action = action
        session_info = state.get_session(request.sid)
        current_client = state.get_client_for_sid(request.sid)
        # These handlers cross stores, starting with the durable device revocation check.
        scoped = action in {
            "playback.update", "follow.start", "broadcast.start", "broadcast.feedback"
        } and _is_strict_playback_context_v2(current_client)
        with connection_scope(reuse=True) if scoped else nullcontext():
            return self._dispatch_message(message, action, request_id, session_info, current_client)

    def _dispatch_message(self, message, action, request_id, session_info, current_client):
        current_user_name = None if session_info is None else session_info.get("userName")
        if current_client is not None and _revoke_decommissioned_sid_if_needed(
            request.sid
        ):
            return
        unregistered_strict_business = (
            current_client is None
            and action in ACTION_SCHEMAS
            and action not in {"auth.login", "device.register"}
        )
        strict_request = (
            action == "auth.login"
            or is_strict_registration_request(message)
            or _is_strict_playback_context_v2(current_client)
            or unregistered_strict_business
            or action == "playback.context.list"
        )
        g.emo_strict_request = strict_request
        if unregistered_strict_business:
            if not _prepare_strict_request_cache(
                message,
                session_info,
                action,
                request_id,
            ):
                return
            _log_emo_event(
                logging.WARNING,
                "unauthorized_action",
                result="unauthorized",
                action=action,
                client_request_id=request_id,
                reason="register_first",
                sid=request.sid,
            )
            _send_error(
                "unauthorized",
                "Register the device before sending business requests",
                request_id,
            )
            return
        if strict_request:
            try:
                message = validate_strict_request(message)
            except StrictRequestValidationError as exc:
                _log_emo_event(
                    logging.WARNING,
                    "strict_v2_contract_rejected",
                    result=exc.code,
                    reason=str(exc),
                    action=action,
                    client_request_id=request_id,
                    sid=request.sid,
                )
                if not exc.correlatable:
                    disconnect(sid=request.sid, namespace="/emo")
                else:
                    _send_error(exc.code, str(exc), request_id)
                return
            action = message["action"]
            request_id = message["requestId"]

        if strict_request and not _prepare_strict_request_cache(
            message,
            session_info,
            action,
            request_id,
        ):
            return

        payload = message.get("payload")
        if payload is None:
            payload = {}
            message["payload"] = payload
        elif not isinstance(payload, dict):
            _log_emo_event(
                logging.WARNING,
                "bad_message",
                result="bad_request",
                reason="payload_not_object",
                action=action,
                client_request_id=request_id,
            )
            _send_error("bad_request", "Payload must be a JSON object", request_id)
            return

        strict_runtime_request = False
        if strict_request:
            strict_runtime_request = strict_v2_safety.begin_request()
            if not strict_runtime_request:
                _send_error(
                    "internal_error",
                    "Server is shutting down",
                    request_id,
                )
                return

        state.touch_session(request.sid)
        try:
            _prune_stale_profile_clients(_get_client_stale_seconds())
        except Exception:
            logger.exception(
                "Unable to prune stale clients after Follow transition failure"
            )

        if action == "system.ping":
            try:
                if current_client is None:
                    _send_error(
                        "unauthorized",
                        "Register the device before sending heartbeat",
                        request_id,
                    )
                    return
                state.record_clock_ping(request.sid)
                _emit_message(
                    _build_message(
                        "system",
                        "system.pong",
                        {"serverTimeMs": _server_time_ms()},
                        requestId=request_id,
                    )
                )
            finally:
                if strict_runtime_request:
                    strict_v2_safety.finish_request()
            return

        if (session_info is None or not session_info.get("authenticated")) and action not in ALLOWED_PRE_AUTH:
            try:
                _log_emo_event(
                    logging.WARNING,
                    "unauthorized_action",
                    result="unauthorized",
                    action=action,
                    client_request_id=request_id,
                    reason="authenticate_first",
                    sid=request.sid,
                )
                _send_error("unauthorized", "Authenticate first", request_id)
            finally:
                if strict_runtime_request:
                    strict_v2_safety.finish_request()
            return

        try:
            if action == "auth.login":
                user = _authenticate(payload)
                if user is None:
                    _log_emo_event(
                        logging.WARNING,
                        "auth_login",
                        result="failure",
                        user=payload.get("u"),
                        client_request_id=request_id,
                        action=action,
                        reason="invalid_credentials",
                        sid=request.sid,
                    )
                    _send_error("unauthorized", "Invalid credentials", request_id)
                    return
                authenticated_session = state.try_authenticate_session(
                    request.sid,
                    user.name,
                    strict_v2_safety.limit("authenticated_connections_per_user"),
                )
                if authenticated_session is None:
                    _send_error(
                        "rate_limited",
                        "Authenticated connection limit exceeded",
                        request_id,
                        retryAfterMs=1000,
                    )
                    disconnect(sid=request.sid, namespace="/emo")
                    return
                current_user_name = user.name
                _log_emo_event(
                    logging.INFO,
                    "auth_login",
                    result="success",
                    user=user.name,
                    client_request_id=request_id,
                    action=action,
                    sid=request.sid,
                )
                _send_ack(
                    request_id,
                    {"authenticated": True, "userName": user.name},
                )
            elif action == "device.register":
                if not current_user_name:
                    raise PermissionError("Authenticate first")
                registration_client_id, prepared_client = (
                    _prepare_device_registration(
                        current_user_name,
                        payload,
                    )
                )
                broadcast_participant_replay = None
                broadcast_source_terminal_replays = []
                registration_key = _physical_generation_key(
                    current_user_name,
                    registration_client_id,
                )

                def resolve_replacement_handoffs():
                    return _active_handoffs_for_generation(
                        _current_stable_client_generation(
                            current_user_name,
                            registration_client_id,
                        )
                    )

                handoff_transitions = []
                critical_replay_error = None
                registration_ack_sent = False
                with _handoff_lifecycle_scope(
                    resolve_replacement_handoffs,
                    base_keys=(
                        ()
                        if registration_key is None
                        else (registration_key,)
                    ),
                ):
                    _require_device_pair_not_decommissioned(
                        current_user_name,
                        prepared_client["clientId"],
                        prepared_client["deviceSessionId"],
                    )
                    previous_sid = state.get_sid_for_client(
                        registration_client_id,
                        user_name=current_user_name,
                    )
                    previous_session = (
                        state.get_session(previous_sid)
                        if previous_sid is not None
                        and previous_sid != request.sid
                        else None
                    )
                    previous_client = (
                        state.get_client_for_sid(previous_sid)
                        if previous_session is not None
                        else None
                    )
                    if _is_strict_playback_context_v2(prepared_client):
                        broadcast_participant_replay = (
                            _prepare_strict_broadcast_participant_registration(
                                prepared_client
                            )
                        )
                        broadcast_source_terminal_replays = (
                            _prepare_strict_broadcast_source_terminal_registration(
                                prepared_client
                            )
                        )
                    if _is_critical_broadcast_registration_replay(
                        broadcast_participant_replay
                    ):
                        ack_payload = {
                            "clientId": prepared_client["clientId"],
                            "deviceSessionId": prepared_client[
                                "deviceSessionId"
                            ],
                            **_strict_registration_ack_fields(prepared_client, session_info),
                        }
                        _send_ack(
                            request_id,
                            ack_payload,
                            recipient_client=prepared_client,
                        )
                        registration_ack_sent = True
                        try:
                            _emit_strict_broadcast_participant_registration(
                                broadcast_participant_replay,
                                recipient_client=prepared_client,
                            )
                        except Exception as exc:
                            critical_replay_error = exc
                    if critical_replay_error is None and previous_client is not None:
                        _follow, handoff_transitions = (
                            _mark_profile_connection_unavailable(
                                previous_client,
                                previous_session,
                            )
                        )
                        _settle_authority_connection_controls_unknown(
                            previous_client.get("userName"),
                            previous_client.get("clientId"),
                            previous_client.get("deviceSessionId"),
                            previous_session.get("connectionNonce"),
                            lifecycle_locked=True,
                        )
                    if critical_replay_error is None:
                        current_client = _register_device(
                            request.sid,
                            current_user_name,
                            payload,
                            prepared=(
                                registration_client_id,
                                prepared_client,
                            ),
                        )
                if critical_replay_error is not None:
                    logger.error(
                        "Failed to enqueue critical Broadcast terminal replay client=%s device=%s sid=%s",
                        prepared_client["clientId"],
                        prepared_client["deviceSessionId"],
                        request.sid,
                        exc_info=(
                            type(critical_replay_error),
                            critical_replay_error,
                            critical_replay_error.__traceback__,
                        ),
                    )
                    _disconnect_strict_recipient(request.sid)
                    return
                _emit_handoff_terminal_outcomes(
                    handoff_transitions,
                    "playback.handoff.cancel",
                )
                _log_emo_event(
                    logging.INFO,
                    "device_register",
                    result="success",
                    user=current_user_name,
                    client_id=current_client.get("clientId"),
                    session_id=current_client.get("sessionId"),
                    roles=current_client.get("roles") or [],
                    client_request_id=request_id,
                    sid=request.sid,
                )
                if not registration_ack_sent:
                    ack_payload = {
                        "clientId": current_client.get("clientId"),
                        "deviceSessionId": current_client.get(
                            "deviceSessionId"
                        ),
                    }
                    if _is_strict_playback_context_v2(current_client):
                        ack_payload.update(_strict_registration_ack_fields(current_client, session_info))
                    else:
                        ack_payload["client"] = current_client
                    _send_ack(request_id, ack_payload)
                if not _is_critical_broadcast_registration_replay(
                    broadcast_participant_replay
                ):
                    _run_post_commit_push(
                        "broadcast.resync",
                        request_id,
                        lambda: _emit_strict_broadcast_participant_registration(
                            broadcast_participant_replay
                        ),
                    )
                _run_post_commit_push(
                    "broadcast.stop",
                    request_id,
                    lambda: _emit_strict_broadcast_source_terminal_registration(
                        broadcast_source_terminal_replays
                    ),
                )
                if previous_sid is not None and previous_sid != request.sid:
                    socketio.server.disconnect(previous_sid, namespace="/emo")
                _broadcast_clients(current_user_name)
                if not _is_strict_playback_context_v2(current_client):
                    _restorePersistedState(request.sid, current_client.get("sessionId"))
            elif action == "device.list":
                _emit_message(
                    _build_message(
                        "state",
                        "device.list",
                        {
                            "devices": _serialize_clients_for_target(
                                _list_clients(user_name=current_user_name),
                                current_client,
                            )
                        },
                        requestId=request_id,
                    ),
                )
            elif action == "device.setVolume":
                _handle_device_set_volume(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "device_set_volume",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    target_client_id=payload.get("targetClientId"),
                    target_device_session_id=payload.get(
                        "targetDeviceSessionId"
                    ),
                    volume=payload.get("volume"),
                )
            elif action == "device.volume.update":
                volume_state = _handle_device_volume_update(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "device_volume_update",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    device_session_id=payload.get("deviceSessionId"),
                    volume=None
                    if volume_state is None
                    else volume_state.get("volume"),
                    client_seq=payload.get("clientSeq"),
                )
            elif action == "playback.context.list":
                bindings = _handle_playback_context_list(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_list",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    authority_client_id=payload.get("authorityClientId"),
                    context_count=len(bindings),
                )
            elif action in SESSION_ACTIONS:
                if current_client is None:
                    raise PermissionError("Register the device before managing subscriptions")
                session_id = payload.get("sessionId")
                if not isinstance(session_id, str) or not session_id:
                    raise ValueError("Missing sessionId")
                if action == "session.subscribe":
                    if not any(
                        device.get("sessionId") == session_id
                        for device in _list_clients(user_name=current_user_name)
                    ):
                        raise PermissionError("Cannot subscribe to a session outside your scope")
                    subscriptions = state.subscribe_session(request.sid, session_id)
                    _log_emo_event(
                        logging.INFO,
                        "session_subscribe",
                        result="success",
                        user=current_user_name,
                        session_id=session_id,
                        client_id=current_client.get("clientId"),
                        client_request_id=request_id,
                    )
                    _send_ack(request_id, {"subscriptions": subscriptions})
                    _push_session_snapshot(request.sid, session_id)
                else:
                    subscriptions = state.unsubscribe_session(request.sid, session_id)
                    _log_emo_event(
                        logging.INFO,
                        "session_unsubscribe",
                        result="success",
                        user=current_user_name,
                        session_id=session_id,
                        client_id=current_client.get("clientId"),
                        client_request_id=request_id,
                    )
                    _send_ack(request_id, {"subscriptions": subscriptions})
            elif action in FOLLOW_ACTIONS:
                if action == "follow.start":
                    relationship = _handle_follow_start(
                        current_user_name,
                        current_client,
                        payload,
                        request_id,
                        request.sid,
                    )
                else:
                    relationship = _handle_follow_stop(
                        current_client,
                        payload,
                        request_id,
                        request.sid,
                    )
                _log_emo_event(
                    logging.INFO,
                    _get_action_event_name(action),
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None if current_client is None else current_client.get("clientId"),
                    target_client_id=None if relationship is None else relationship.get("sourceClientId"),
                    session_id=None if relationship is None else relationship.get("sourceSessionId"),
                )
            elif action in CONTROL_ACTIONS:
                if current_client is None:
                    raise PermissionError("Register the device before sending commands")
                if action == "queue.playItem":
                    if not (
                        _is_strict_playback_context_v2(current_client)
                        or _is_context_payload(payload)
                    ):
                        _validate_queue_play_item(message.get("targetClientId"), payload)
                elif action == "player.requestState":
                    _validate_player_request_state(payload)
                if _handle_server_mediated_control(
                    current_user_name,
                    current_client,
                    message,
                    request_id,
                ):
                    _log_emo_event(
                        logging.INFO,
                        "control_forward",
                        result="server_mediated",
                        action=action,
                        user=current_user_name,
                        session_id=payload.get("sessionId") or current_client.get("sessionId"),
                        source_client_id=current_client.get("clientId"),
                        target_client_id=message.get("targetClientId"),
                        client_request_id=request_id,
                    )
                    return
                _route_command(current_client, message)
                _log_emo_event(
                    logging.INFO,
                    "control_forward",
                    result="success",
                    action=action,
                    user=current_user_name,
                    session_id=payload.get("sessionId") or current_client.get("sessionId"),
                    source_client_id=current_client.get("clientId"),
                    target_client_id=message.get("targetClientId"),
                    client_request_id=request_id,
                )
                _send_ack(request_id, {"forwarded": True})
            elif action in BROADCAST_ACTIONS:
                updated_broadcast = _handle_broadcast_action(
                    current_user_name,
                    current_client,
                    action,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    _get_action_event_name(action),
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None if current_client is None else current_client.get("clientId"),
                    broadcast_id=None if updated_broadcast is None else updated_broadcast.get("broadcastId"),
                    version=None if updated_broadcast is None else updated_broadcast.get("version"),
                )
            elif action in HANDOFF_ACTIONS:
                if action == "playback.handoff.start":
                    handoff = _handle_handoff_start(
                        current_user_name,
                        current_client,
                        payload,
                        request_id,
                        request.sid,
                    )
                elif action == "playback.handoff.complete":
                    handoff = _handle_handoff_complete(
                        current_user_name,
                        current_client,
                        payload,
                        request_id,
                        request.sid,
                    )
                    if _is_strict_playback_context_v2(current_client):
                        handoff_status_message = _build_handoff_status_message(
                            handoff
                        )
                        playback_context_id = handoff.get("playbackContextId")
                        playback_context = state.get_playback_context(
                            playback_context_id
                        )
                        if playback_context is None:
                            raise LookupError("Playback context not found")
                        context_status_message = (
                            _build_playback_context_status_message(
                                playback_context
                            )
                        )
                        _store_event_confirmations(
                            [handoff_status_message, context_status_message]
                        )
                        if handoff.get("_completionTimedOut"):
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: _broadcast_handoff_cancel(
                                    handoff,
                                    "commit_timeout",
                                    include_sid=request.sid,
                                ),
                            )
                        _run_post_commit_push(
                            action,
                            request_id,
                            lambda: _broadcast_handoff_status(
                                handoff,
                                include_sid=request.sid,
                            ),
                        )
                        _run_post_commit_push(
                            action,
                            request_id,
                            lambda: _broadcast_playback_context_state_v2(
                                current_user_name,
                                playback_context_id,
                            ),
                        )
                        if handoff.get("_completionMutated"):
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: _send_handoff_release(
                                    handoff,
                                    handoff.get("sourceClientId"),
                                    "handoff_completed",
                                    authority_client_id=handoff.get(
                                        "targetClientId"
                                    ),
                                    source_client_id=handoff.get(
                                        "targetClientId"
                                    ),
                                ),
                            )
                        retired_standby_context_id = handoff.get(
                            "_retiredStandbyPlaybackContextId"
                        )
                        if retired_standby_context_id:
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: _broadcast_playback_context_closed_v2(
                                    current_user_name,
                                    retired_standby_context_id,
                                ),
                            )
                        binding_mutation = handoff.get(
                            "_bindingMutation"
                        ) or {}
                        if binding_mutation.get("mutated"):
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: (
                                    _broadcast_playback_context_bindings_changed(
                                        current_user_name,
                                        binding_mutation.get(
                                            "affectedAuthorityPairs"
                                        ) or (),
                                    )
                                ),
                            )
                else:
                    handoff = _handle_handoff_cancel(
                        current_user_name,
                        current_client,
                        payload,
                        request_id,
                        request_sid=request.sid,
                    )
                _log_emo_event(
                    logging.INFO,
                    _get_action_event_name(action),
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None if current_client is None else current_client.get("clientId"),
                    playback_context_id=None if handoff is None else handoff.get("playbackContextId"),
                    handoff_id=None if handoff is None else handoff.get("handoffId"),
                )
            elif action == "playback.ready":
                ready_result = _handle_playback_ready(
                    current_client,
                    payload,
                    request_id,
                    request_sid=request.sid,
                )
                if _is_strict_playback_context_v2(current_client):
                    prepare = state.get_prepare(payload.get("prepareId")) or {}
                    commit_payload = (
                        prepare.get("commitPayload")
                        or (ready_result or {}).get("commitPayload")
                        or {}
                    )
                    handoff_id = (
                        payload.get("handoffId")
                        or (ready_result or {}).get("handoffId")
                        or commit_payload.get("handoffId")
                    )
                    handoff = (
                        state.get_playback_handoff(handoff_id)
                        or getPlaybackHandoff(handoff_id)
                    )
                    if handoff is None:
                        raise LookupError("Playback handoff not found")
                    handoff_status_message = _build_handoff_status_message(
                        handoff
                    )
                    _store_event_confirmations([handoff_status_message])
                    _run_post_commit_push(
                        action,
                        request_id,
                        lambda: _broadcast_handoff_status(
                            handoff,
                            include_sid=request.sid,
                        ),
                    )
                _log_emo_event(
                    logging.INFO,
                    "playback_ready",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None if current_client is None else current_client.get("clientId"),
                    prepare_id=payload.get("prepareId"),
                    status=None if ready_result is None else ready_result.get("status"),
                )
            elif action == "playback.context.ensure":
                playback_context = _handle_playback_context_ensure(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                    request.sid,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_ensure",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=None
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "playback.context.prepare":
                prepare = _handle_playback_context_prepare(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_prepare",
                    result=prepare.get("status"),
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=prepare.get("playbackContextId"),
                )
            elif action == "playback.context.prepared":
                prepare = _handle_playback_context_prepared(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_prepared",
                    result=prepare.get("status"),
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=prepare.get("playbackContextId"),
                )
            elif action == "playback.context.status":
                playback_context = _handle_playback_context_status(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_status",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=None
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "playback.context.subscribe":
                playback_context = _handle_playback_context_subscribe(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                    request.sid,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_subscribe",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=None
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "playback.context.unsubscribe":
                playback_context = _handle_playback_context_unsubscribe(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                    request.sid,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_unsubscribe",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=payload.get("playbackContextId")
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "playback.context.close":
                playback_context = _handle_playback_context_close(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_context_close",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=None
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "playback.update" and _is_strict_playback_context_v2(
                current_client
            ):
                result = _handle_strict_v2_playback_update(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_update",
                    result=payload["origin"],
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=current_client.get("clientId"),
                    playback_context_id=payload["playbackContextId"],
                    command_control_version=payload.get(
                        "commandControlVersion"
                    ),
                    applied_control_version=result["canonicalUpdate"].get(
                        "appliedControlVersion"
                    ),
                )
            elif action == "playback.update":
                if current_client is None:
                    raise PermissionError("Register the device before publishing state")
                strict_v2 = _is_strict_playback_context_v2(current_client)
                context_payload = _is_context_payload(payload)
                _reject_session_id_for_strict_v2(
                    payload,
                    strict_v2,
                )
                if strict_v2:
                    if not isinstance(payload.get("state"), str) or not payload.get("state"):
                        raise ValueError("playback.update requires a non-empty state")
                    if not _is_non_negative_int(payload.get("positionMs")):
                        raise ValueError("playback.update requires a non-negative positionMs")
                payload_source_client_id = payload.get("sourceClientId")
                if (
                    payload_source_client_id is not None
                    and payload_source_client_id != current_client.get("clientId")
                ):
                    raise PermissionError("Cannot publish playback for another client")
                playback_payload = dict(payload)
                playback_payload["sourceClientId"] = current_client.get("clientId")
                broadcast_for_update = None
                if payload.get("broadcastId") is not None:
                    device_session_id = _resolve_device_session_id(
                        payload,
                        current_client,
                    )
                    if not isinstance(device_session_id, str) or not device_session_id:
                        raise ValueError("playback.update requires a non-empty deviceSessionId")
                    broadcast_for_update = _get_broadcast_from_payload(current_user_name, payload)
                    playback_payload = _normalize_v2_playback_update_payload(
                        playback_payload
                    )
                    broadcast_id = broadcast_for_update["broadcastId"]
                    payload_playback_context_id = payload.get("playbackContextId")
                    broadcast_playback_context_id = broadcast_for_update.get(
                        "playbackContextId"
                    )
                    if payload_playback_context_id is not None:
                        if (
                            not isinstance(payload_playback_context_id, str)
                            or not payload_playback_context_id
                        ):
                            raise ValueError("playback.update requires a non-empty playbackContextId")
                        if (
                            broadcast_playback_context_id is not None
                            and payload_playback_context_id != broadcast_playback_context_id
                        ):
                            raise ValueError("playback.update playbackContextId does not match broadcast")
                        broadcast_playback_context_id = payload_playback_context_id
                    if not state.is_broadcast_participant(
                        broadcast_id,
                        current_client.get("clientId"),
                    ):
                        raise PermissionError("Broadcast playback update requires participant")
                    if (
                        state.get_active_broadcast_for_client(current_client.get("clientId"))
                        != broadcast_id
                    ):
                        raise PermissionError(
                            "Broadcast playback update requires active participant"
                        )
                    state.update_broadcast_participant_state(
                        broadcast_for_update["broadcastId"],
                        current_client.get("clientId"),
                        device_session_id,
                        playback_payload,
                        online=True,
                    )
                    if broadcast_playback_context_id:
                        playback_payload["playbackContextId"] = broadcast_playback_context_id
                        playback_payload["deviceSessionId"] = device_session_id
                        device_feedback = state.record_device_playback_state(
                            broadcast_playback_context_id,
                            device_session_id,
                            current_client.get("clientId"),
                            current_user_name,
                            playback_payload,
                            is_authority=False,
                            mode="broadcast",
                        )
                        _save_device_playback_state_snapshot(
                            current_user_name,
                            device_feedback,
                        )
                    _log_emo_event(
                        logging.INFO,
                        "playback_update",
                        result="participant_feedback",
                        user=current_user_name,
                        client_request_id=request_id,
                        **_build_playback_summary(
                            device_session_id,
                            current_client.get("clientId"),
                            playback_payload,
                            broadcast_id=broadcast_id,
                        ),
                    )
                    _send_ack(request_id, {"updated": True, "participantFeedback": True})
                    return

                use_v2_context = strict_v2 or context_payload
                if use_v2_context:
                    playback_context_id = _resolve_v2_playback_context_id(
                        payload,
                        strict_v2=strict_v2,
                    )
                    if not isinstance(playback_context_id, str) or not playback_context_id:
                        raise ValueError("playback.update requires a non-empty playbackContextId")
                    device_session_id = _resolve_v2_device_session_id(
                        payload,
                        current_client,
                        strict_v2=strict_v2,
                    )
                    if not isinstance(device_session_id, str) or not device_session_id:
                        raise ValueError("playback.update requires a non-empty deviceSessionId")
                    playback_payload["playbackContextId"] = playback_context_id
                    playback_payload["deviceSessionId"] = device_session_id
                    context = _get_existing_playback_context(
                        playback_context_id,
                        current_user_name,
                    )
                    if context is None:
                        raise LookupError("Playback context not found")
                    _ensure_playback_context_for_user(context, current_user_name)
                    _ensure_playback_context_active(context)
                    if strict_v2 and device_session_id != current_client.get("deviceSessionId"):
                        raise PermissionError(
                            "deviceSessionId does not match the registered device"
                        )
                    authoritative_update = (
                        context.get("authorityClientId") == current_client.get("clientId")
                        and context.get("authorityDeviceSessionId") == device_session_id
                    )
                    playback_payload = _normalize_v2_playback_update_payload(
                        playback_payload,
                        playback_context=context,
                        authoritative=authoritative_update,
                    )

                    if strict_v2:
                        authoritative_context = context
                        authoritative = authoritative_update
                        device_feedback, feedback_created = (
                            state.record_strict_device_playback_state(
                                playback_context_id,
                                device_session_id,
                                current_client.get("clientId"),
                                current_user_name,
                                playback_payload,
                                session_info.get("connectionNonce"),
                                is_authority=authoritative,
                            )
                        )
                    else:
                        authoritative_context, authoritative = (
                            state.apply_authority_playback_update(
                                playback_context_id,
                                device_session_id,
                                current_client.get("clientId"),
                                current_user_name,
                                playback_payload,
                                create_if_missing=False,
                            )
                        )
                        device_feedback = state.record_device_playback_state(
                            playback_context_id,
                            device_session_id,
                            current_client.get("clientId"),
                            current_user_name,
                            playback_payload,
                            is_authority=authoritative,
                            mode=playback_payload.get("mode") or "normal",
                        )
                        feedback_created = True
                    if authoritative and not strict_v2:
                        _update_playback_context_snapshot(
                            current_user_name,
                            authoritative_context,
                        )
                    if feedback_created:
                        _save_device_playback_state_snapshot(
                            current_user_name,
                            device_feedback,
                        )
                    _log_emo_event(
                        logging.INFO,
                        "playback_update",
                        result="authority" if authoritative else "device_feedback",
                        user=current_user_name,
                        client_request_id=request_id,
                        **_build_playback_summary(
                            device_session_id,
                            current_client.get("clientId"),
                            playback_payload,
                            playback_context_id=playback_context_id,
                        ),
                    )
                    ack_payload = {
                        "updated": True,
                        "playbackContextId": playback_context_id,
                        "authorityClientId": (
                            authoritative_context.get("authorityClientId")
                            if authoritative_context is not None
                            else None
                        ),
                        "authoritative": authoritative,
                    }
                    if not authoritative:
                        ack_payload["deviceFeedback"] = True
                        ack_payload["currentAuthorityClientId"] = (
                            authoritative_context.get("authorityClientId")
                            if authoritative_context is not None
                            else None
                        )
                    _send_ack(request_id, ack_payload)
                    if strict_v2:
                        update_message = _build_v2_playback_update_message(
                            device_feedback
                        )
                        _store_event_confirmations([update_message])
                        if not feedback_created:
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: _emit_message(
                                    update_message,
                                    request.sid,
                                ),
                            )
                        else:
                            _run_post_commit_push(
                                action,
                                request_id,
                                lambda: _broadcast_v2_playback_update(
                                    current_user_name,
                                    playback_context_id,
                                    device_feedback,
                                ),
                            )
                    else:
                        update_message = _broadcast_v2_playback_update(
                            current_user_name,
                            playback_context_id,
                            device_feedback,
                        )
                    if authoritative and not strict_v2:
                        _broadcast_playback_context_state_v2(
                            current_user_name,
                            playback_context_id,
                        )
                    return

                playback_context_id = _resolve_playback_context_id(payload, current_client)
                if not isinstance(playback_context_id, str) or not playback_context_id:
                    raise ValueError("playback.update requires a non-empty playbackContextId")
                device_session_id = _resolve_device_session_id(payload, current_client)
                if not isinstance(device_session_id, str) or not device_session_id:
                    raise ValueError("playback.update requires a non-empty deviceSessionId")
                playback_payload["playbackContextId"] = playback_context_id
                playback_payload["deviceSessionId"] = device_session_id
                context = _get_or_restore_playback_context(playback_context_id)
                if context is not None:
                    _ensure_playback_context_for_user(context, current_user_name)
                legacy_playback_payload = state.update_playback_state(
                    device_session_id,
                    current_client.get("clientId"),
                    playback_payload,
                )
                authoritative_context, authoritative = state.apply_authority_playback_update(
                    playback_context_id,
                    device_session_id,
                    current_client.get("clientId"),
                    current_user_name,
                    playback_payload,
                )
                if context is None:
                    context = authoritative_context
                device_feedback = state.record_device_playback_state(
                    playback_context_id,
                    device_session_id,
                    current_client.get("clientId"),
                    current_user_name,
                    playback_payload,
                    is_authority=authoritative,
                )
                if authoritative:
                    _save_playback_context_snapshot(
                        current_user_name,
                        authoritative_context,
                    )
                _save_device_playback_state_snapshot(
                    current_user_name,
                    device_feedback,
                )
                savePlaybackState(
                    device_session_id,
                    current_user_name,
                    current_client.get("clientId"),
                    legacy_playback_payload,
                )
                _log_emo_event(
                    logging.INFO,
                    "playback_update",
                    result="authority" if authoritative else "device_feedback",
                    user=current_user_name,
                    client_request_id=request_id,
                    **_build_playback_summary(
                        device_session_id,
                        current_client.get("clientId"),
                        playback_payload,
                        playback_context_id=playback_context_id,
                    ),
                )
                ack_payload = {
                    "updated": True,
                    "playbackContextId": playback_context_id,
                    "authorityClientId": (
                        authoritative_context.get("authorityClientId")
                        if authoritative_context is not None
                        else None
                    ),
                    "authoritative": authoritative,
                }
                if not authoritative:
                    ack_payload["deviceFeedback"] = True
                    ack_payload["currentAuthorityClientId"] = (
                        authoritative_context.get("authorityClientId")
                        if authoritative_context is not None
                        else None
                    )
                _send_ack(request_id, ack_payload)
                _broadcast_playback_state(current_user_name, device_session_id)
                if authoritative:
                    _broadcast_playback_context_state(
                        current_user_name,
                        playback_context_id,
                    )
            elif action == "queue.context.sync":
                playback_context = _handle_queue_context_sync(
                    current_user_name,
                    current_client,
                    payload,
                    request_id,
                )
                _log_emo_event(
                    logging.INFO,
                    "queue_context_sync",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    source_client_id=None
                    if current_client is None
                    else current_client.get("clientId"),
                    playback_context_id=None
                    if playback_context is None
                    else playback_context.get("playbackContextId"),
                )
            elif action == "queue.local.get":
                if current_client is None:
                    raise PermissionError("Register the device before requesting local queue")
                session_id = payload.get("sessionId") or current_client.get("sessionId")
                client_id = payload.get("clientId") or current_client.get("clientId")
                local_queue = state.get_local_queue(session_id, client_id)
                if local_queue is None:
                    local_queue = getLocalQueueState(session_id, client_id)
                    if local_queue is not None:
                        local_queue = state.restore_local_queue(
                            session_id,
                            client_id,
                            local_queue,
                        )
                if local_queue is None:
                    _log_emo_event(
                        logging.INFO,
                        "queue_local_get",
                        result="miss",
                        user=current_user_name,
                        client_request_id=request_id,
                        session_id=session_id,
                        source_client_id=client_id,
                    )
                else:
                    _log_emo_event(
                        logging.INFO,
                        "queue_local_get",
                        result="hit",
                        user=current_user_name,
                        client_request_id=request_id,
                        **_build_queue_summary(
                            session_id,
                            client_id,
                            local_queue.get("queueSongIds") or [],
                            local_queue.get("currentIndex", 0),
                            local_queue.get("positionMs", 0),
                        ),
                    )
                _send_ack(request_id, {"found": local_queue is not None})
                if local_queue is not None:
                    _emit_message(_build_message("state", "queue.local.set", local_queue))
            elif action == "queue.local.set":
                session_id, owner_client_id = _resolve_local_queue_owner(
                    current_user_name,
                    current_client,
                    payload,
                )
                _ensure_not_follow_source_queue_update(
                    current_client,
                    session_id,
                    owner_client_id,
                )
                queue_song_ids = payload.get("queueSongIds")
                targetClientId = message.get("targetClientId")
                if "targetClientId" in message:
                    _validate_local_queue_target(current_user_name, targetClientId)
                if not isinstance(queue_song_ids, list):
                    raise ValueError("queueSongIds must be a list")
                if not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids):
                    raise ValueError("queueSongIds must contain non-empty strings")
                current_index = payload.get("currentIndex", 0)
                position_ms = payload.get("positionMs", 0)
                if not isinstance(current_index, int):
                    raise ValueError("currentIndex must be an integer")
                if not isinstance(position_ms, int):
                    raise ValueError("positionMs must be an integer")
                if queue_song_ids:
                    if current_index < 0 or current_index >= len(queue_song_ids):
                        raise ValueError("currentIndex is out of bounds")
                elif current_index != 0 or position_ms != 0:
                    raise ValueError("empty queue must use currentIndex=0 and positionMs=0")

                local_queue = state.update_local_queue(
                    session_id,
                    owner_client_id,
                    queue_song_ids,
                    current_index,
                    position_ms,
                )
                saveLocalQueueState(
                    session_id,
                    owner_client_id,
                    queue_song_ids,
                    current_index,
                    position_ms,
                )
                _log_emo_event(
                    logging.INFO,
                    "queue_local_set",
                    result="direct" if targetClientId is not None else "broadcast",
                    user=current_user_name,
                    client_request_id=request_id,
                    target_client_id=targetClientId or "-",
                    **_build_queue_summary(
                        session_id,
                        owner_client_id,
                        queue_song_ids,
                        current_index,
                        position_ms,
                    ),
                )
                _send_ack(request_id, {"updated": True})
                if targetClientId is not None:
                    logger.info("Broadcasting local queue update to specific client %s", targetClientId)
                    _broadcast_local_queue_to_client(
                        current_user_name,
                        targetClientId,
                        session_id,
                        owner_client_id,
                    )
                else:
                    logger.info("Broadcasting local queue update to all clients in session %s", session_id)
                    _broadcast_local_queue(
                        current_user_name,
                        session_id,
                        owner_client_id,
                    )
            elif action == "queue.session.sync":
                if current_client is None:
                    raise PermissionError("Register the device before syncing queue")
                playback_context_id = _resolve_playback_context_id(payload, current_client)
                if not isinstance(playback_context_id, str) or not playback_context_id:
                    raise ValueError("queue.session.sync requires a non-empty playbackContextId")
                device_session_id = _resolve_device_session_id(payload, current_client)
                if not isinstance(device_session_id, str) or not device_session_id:
                    raise ValueError("queue.session.sync requires a non-empty deviceSessionId")
                current_client_id = payload.get("clientId") or current_client.get("clientId")
                if not isinstance(current_client_id, str) or not current_client_id:
                    raise ValueError("queue.session.sync clientId must be a non-empty string")
                owner_client = current_client
                if payload.get("clientId"):
                    owner_client = state.get_client(
                        current_client_id,
                        user_name=current_user_name,
                    )
                    if owner_client is None:
                        raise LookupError("Queue owner client is offline")
                    if owner_client.get("userName") != current_user_name:
                        raise PermissionError("Cross-user queue sync is not allowed")
                if _device_session_id(owner_client) != device_session_id:
                    raise ValueError("queue.session.sync clientId must belong to deviceSessionId")
                _ensure_not_follow_source_queue_update(
                    current_client,
                    device_session_id,
                    current_client_id,
                )
                queue_song_ids = payload.get("queueSongIds")
                if not isinstance(queue_song_ids, list):
                    raise ValueError("queueSongIds must be a list")
                if not all(isinstance(song_id, str) and song_id for song_id in queue_song_ids):
                    raise ValueError("queueSongIds must contain non-empty strings")
                current_index = payload.get("currentIndex", 0)
                position_ms = payload.get("positionMs", 0)
                if not isinstance(current_index, int):
                    raise ValueError("currentIndex must be an integer")
                if not isinstance(position_ms, int):
                    raise ValueError("positionMs must be an integer")
                if queue_song_ids:
                    if current_index < 0 or current_index >= len(queue_song_ids):
                        raise ValueError("currentIndex is out of bounds")
                elif current_index != 0 or position_ms != 0:
                    raise ValueError("empty queue must use currentIndex=0 and positionMs=0")

                is_context_payload = (
                    "playbackContextId" in payload or "deviceSessionId" in payload
                )
                base_queue_revision = _get_base_queue_revision(payload)
                existing_playback_context = _get_or_restore_playback_context(
                    playback_context_id
                )
                previous_authority_device_session_id = None
                if existing_playback_context is not None:
                    _ensure_playback_context_for_user(
                        existing_playback_context,
                        current_user_name,
                    )
                    existing_authority_client_id = (
                        existing_playback_context.get("authorityClientId")
                    )
                    if (
                        is_context_payload
                        and existing_authority_client_id
                        and existing_authority_client_id != current_client_id
                    ):
                        raise PermissionError(
                            "Playback context authority mismatch"
                        )
                    previous_authority_device_session_id = (
                        existing_playback_context.get(
                            "authorityDeviceSessionId"
                        )
                    )
                try:
                    if is_context_payload:
                        playback_context = state.update_playback_context_queue(
                            playback_context_id,
                            device_session_id,
                            queue_song_ids,
                            current_index,
                            position_ms,
                            current_client_id,
                            user_name=current_user_name,
                            expected_queue_revision=base_queue_revision,
                        )
                        queue_state = state.update_queue(
                            playback_context_id,
                            queue_song_ids,
                            current_index,
                            position_ms,
                            current_client_id,
                        )
                    else:
                        queue_state = state.update_queue(
                            playback_context_id,
                            queue_song_ids,
                            current_index,
                            position_ms,
                            current_client_id,
                            expected_queue_revision=base_queue_revision,
                        )
                        playback_context = state.update_playback_context_queue(
                            playback_context_id,
                            device_session_id,
                            queue_song_ids,
                            current_index,
                            position_ms,
                            current_client_id,
                            user_name=current_user_name,
                        )
                except QueueRevisionMismatchError as exc:
                    raise QueueConflictError(
                        "Queue revision conflict",
                        current_queue_revision=exc.current_revision,
                    )
                supersede_timeline_id = (
                    playback_context.get("timelineId")
                    if is_context_payload
                    else queue_state.get("timelineId")
                )
                _supersede_prepares_for_timeline(
                    supersede_timeline_id
                    or _source_timeline_id(playback_context_id, current_client_id)
                )
                _save_playback_context_snapshot(current_user_name, playback_context)
                saveQueueState(
                    playback_context_id,
                    current_user_name,
                    current_client_id,
                    queue_song_ids,
                    current_index,
                    position_ms,
                )
                _log_emo_event(
                    logging.INFO,
                    "queue_session_sync",
                    result="success",
                    user=current_user_name,
                    client_request_id=request_id,
                    **_build_queue_summary(
                        playback_context_id,
                        current_client_id,
                        queue_song_ids,
                        current_index,
                        position_ms,
                        device_session_id=device_session_id,
                        playback_context_id=playback_context_id,
                    ),
                )
                ack_queue = playback_context if is_context_payload else queue_state
                _send_ack(request_id, {"updated": True, "queue": ack_queue})
                if is_context_payload:
                    _run_post_commit_push(
                        "queue.session.sync",
                        request_id,
                        lambda: _broadcast_playback_context_queue(
                            current_user_name,
                            playback_context_id,
                        ),
                    )
                    authority_client_id = playback_context.get(
                        "authorityClientId"
                    )
                    authority_device_session_id = playback_context.get(
                        "authorityDeviceSessionId"
                    )
                    if (
                        isinstance(authority_client_id, str)
                        and authority_client_id
                        and isinstance(authority_device_session_id, str)
                        and authority_device_session_id
                        and previous_authority_device_session_id
                        != authority_device_session_id
                    ):
                        affected_authority_pairs = {
                            (
                                current_user_name,
                                authority_client_id,
                                authority_device_session_id,
                            )
                        }
                        if (
                            isinstance(
                                previous_authority_device_session_id,
                                str,
                            )
                            and previous_authority_device_session_id
                        ):
                            affected_authority_pairs.add(
                                (
                                    current_user_name,
                                    authority_client_id,
                                    previous_authority_device_session_id,
                                )
                            )
                        _run_post_commit_push(
                            "queue.session.sync",
                            request_id,
                            lambda: _broadcast_playback_context_bindings_changed(
                                current_user_name,
                                affected_authority_pairs,
                            ),
                        )
                    _run_post_commit_push(
                        "queue.session.sync",
                        request_id,
                        lambda: _broadcast_context_queue_v2(
                            current_user_name,
                            playback_context_id,
                        ),
                    )
                else:
                    _broadcast_queue(current_user_name, playback_context_id)
            elif action == "queue.ready.complete":
                ready_payload = _build_ready_complete_payload(current_client, payload)
                _log_emo_event(
                    logging.INFO,
                    "queue_ready_complete",
                    result="broadcast",
                    user=current_user_name,
                    client_request_id=request_id,
                    session_id=ready_payload["sessionId"],
                    source_client_id=ready_payload["sourceClientId"],
                    queue_type=ready_payload["queueType"],
                    queue_size=len(ready_payload.get("queueSongIds") or []),
                    client_id=ready_payload.get("clientId") or "-",
                )
                _send_ack(request_id, {"synced": True})
                _broadcast_queue_ready_complete(
                    current_user_name,
                    ready_payload["sessionId"],
                    ready_payload,
                    exclude_sid=request.sid,
                )
            else:
                _log_emo_event(
                    logging.WARNING,
                    "unsupported_action",
                    result="not_supported",
                    user=current_user_name,
                    action=action,
                    client_request_id=request_id,
                    source_client_id=None if current_client is None else current_client.get("clientId"),
                )
                _send_error("not_supported", f"Unsupported action: {action}", request_id)
        except PlaybackContextStaleVersionError as exc:
            playback_context = exc.playback_context or {}
            fields = _live_context_cursor_fields(
                playback_context,
                current_user_name,
            )
            _send_error("stale_version", str(exc), request_id, **fields)
        except PlaybackContextRestoreInProgressError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "restore_in_progress",
                str(exc),
                request_id,
                **_closed_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except PlaybackContextClosedError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "context_closed",
                str(exc),
                request_id,
                **_closed_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except PlaybackContextCloseConflictError as exc:
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    exc.playback_context,
                    current_user_name,
                ),
            )
        except PlaybackContextIntentConflictError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except PlaybackContextEnsureConflictError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except PlaybackContextQueueRequiredError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "queue_required",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except PlaybackPassiveAppliedVersionConflictError as exc:
            playback_context_id = payload.get("playbackContextId")
            playback_context = (
                getPlaybackContextStateForUser(
                    playback_context_id,
                    current_user_name,
                )
                if isinstance(playback_context_id, str) and playback_context_id
                else None
            ) or {}
            _log_emo_event(
                logging.WARNING,
                _get_action_event_name(action) or "playback_update",
                result="conflict",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error(
                "conflict",
                str(exc),
                request_id,
                retryable=True,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except (
            PlaybackPrepareAlreadyActiveError,
            PlaybackPrepareTransactionConflictError,
            PlaybackHandoffTargetConflictError,
            PlaybackControlTransactionConflictError,
            PlaybackLocalIntentConflictError,
        ) as exc:
            playback_context_id = payload.get("playbackContextId")
            playback_context = (
                getPlaybackContextStateForUser(
                    playback_context_id,
                    current_user_name,
                )
                if isinstance(playback_context_id, str) and playback_context_id
                else None
            ) or {}
            _log_emo_event(
                logging.WARNING,
                _get_action_event_name(action) or "playback_update",
                result="conflict",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except BroadcastFeedbackSequenceConflictError as exc:
            _send_error(
                "client_sequence_conflict",
                str(exc),
                request_id,
                playbackContextId=payload.get("playbackContextId"),
                currentClientSeq=exc.current_seq,
            )
        except PlaybackClientSequenceConflictError as exc:
            _send_error(
                "client_sequence_conflict",
                str(exc),
                request_id,
                playbackContextId=payload.get("playbackContextId"),
                currentClientSeq=exc.current_client_seq,
            )
        except PlaybackContextAuthorityAmbiguousError as exc:
            playback_context = exc.playback_context or {}
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except QueueConflictError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="conflict",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            error_payload = {"code": "conflict", "message": str(exc)}
            if exc.current_queue_revision is not None:
                error_payload["currentQueueRevision"] = exc.current_queue_revision
            _emit_message(
                _build_message(
                    "system",
                    "system.error",
                    error_payload,
                    requestId=request_id,
                )
            )
        except ControlConflictError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="conflict",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            error_payload = {"code": "conflict", "message": str(exc)}
            if exc.playback_context_id is not None:
                error_payload["playbackContextId"] = exc.playback_context_id
            if exc.current_epoch is not None:
                error_payload["currentEpoch"] = exc.current_epoch
            if exc.current_version is not None:
                error_payload["currentVersion"] = exc.current_version
            if exc.current_queue_revision is not None:
                error_payload["currentQueueRevision"] = exc.current_queue_revision
            if exc.current_control_version is not None:
                error_payload["currentControlVersion"] = exc.current_control_version
            _emit_message(
                _build_message(
                    "system",
                    "system.error",
                    error_payload,
                    requestId=request_id,
                )
            )
        except FollowConflictError as exc:
            playback_context = (
                getPlaybackContextStateForUser(
                    exc.playback_context_id,
                    current_user_name,
                )
                if isinstance(exc.playback_context_id, str)
                and exc.playback_context_id
                else None
            ) or {}
            _send_error(
                "conflict",
                str(exc),
                request_id,
                **_live_context_cursor_fields(
                    playback_context,
                    current_user_name,
                ),
            )
        except FollowSafetyLeaseLimitError as exc:
            _send_error(
                "rate_limited",
                str(exc),
                request_id,
                retryAfterMs=1000,
            )
        except BroadcastConflictError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="conflict",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            error_payload = {"code": "conflict", "message": str(exc)}
            if exc.retryable:
                error_payload["retryable"] = True
            if exc.current_version is not None:
                error_payload["currentVersion"] = exc.current_version
            if exc.current_control_version is not None:
                error_payload["currentControlVersion"] = exc.current_control_version
            _emit_message(
                _build_message(
                    "system",
                    "system.error",
                    error_payload,
                    requestId=request_id,
                )
            )
        except BroadcastRateLimitedError as exc:
            _send_error(
                "rate_limited",
                str(exc),
                request_id,
                retryAfterMs=exc.retry_after_ms,
            )
        except ClientSeqStaleError as exc:
            strict_v2 = _is_strict_playback_context_v2(current_client)
            error_code = (
                "client_sequence_conflict" if strict_v2 else "stale_client_seq"
            )
            _log_emo_event(
                logging.WARNING,
                _get_action_event_name(action) or "bad_message",
                result=error_code,
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _emit_message(
                _build_message(
                    "system",
                    "system.error",
                    {
                        "code": error_code,
                        "message": str(exc),
                        "currentClientSeq": exc.current_seq,
                    },
                    requestId=request_id,
                )
            )
        except FollowControlForbiddenError as exc:
            _log_emo_event(
                logging.WARNING,
                "unauthorized_action",
                result="follow_control_forbidden",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error("follow_control_forbidden", str(exc), request_id)
        except PlaybackAuthorityOfflineError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="authority_offline",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error(
                "authority_offline",
                str(exc),
                request_id,
                playbackContextId=(
                    payload.get("playbackContextId")
                    or payload.get("sourcePlaybackContextId")
                ),
            )
        except CoreProfileNotReady as exc:
            _log_emo_event(
                logging.WARNING,
                "device_register",
                result="not_supported",
                reason=str(exc),
                action=action,
                client_request_id=request_id,
                sid=request.sid,
            )
            _send_error("not_supported", str(exc), request_id)
        except CapabilityRequiredError as exc:
            _send_error("capability_required", str(exc), request_id)
        except PermissionError as exc:
            _log_emo_event(
                logging.WARNING,
                "unauthorized_action",
                result="forbidden",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error("forbidden", str(exc), request_id)
        except LookupError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="not_found",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error("not_found", str(exc), request_id)
        except ValueError as exc:
            event_name = _get_action_event_name(action) or "bad_message"
            _log_emo_event(
                logging.WARNING,
                event_name,
                result="bad_request",
                reason=str(exc),
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error("bad_request", str(exc), request_id)
        except Exception as exc:
            _log_emo_event(
                logging.ERROR,
                _get_action_event_name(action) or "strict_v2_internal_error",
                result="internal_error",
                exception_type=type(exc).__name__,
                **_build_action_log_context(
                    action,
                    request_id,
                    current_user_name,
                    current_client,
                    payload,
                    message,
                ),
            )
            _send_error("internal_error", "Internal server error", request_id)
        finally:
            if strict_runtime_request:
                strict_v2_safety.finish_request()


socketio.on_namespace(EmoNamespace("/emo"))
