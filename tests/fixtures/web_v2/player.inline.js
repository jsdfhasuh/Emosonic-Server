// Frozen historical V2 fixture. Never served by the V3 Web application.

(() => {
  'use strict';
  const bootstrap = {{ emo_web_bootstrap | tojson }};
  const optionalProfiles = bootstrap.strictV2Profiles || {};
  const root = document.getElementById('strict-player-root');
  const audio = document.getElementById('strict-player-audio');
  const api = window.EmoStrictV2;
  const META_BATCH_SIZE = 50;
  const FOLLOW_LEASE_PHASES = new Set(['active', 'reconnectGrace', 'cleanupRequired']);
  const clientId = api.stableIdentity(localStorage, 'emosonic.webPlayer.clientId.v2', 'web-player-');
  const deviceSessionId = api.stableIdentity(localStorage, 'emosonic.webPlayer.deviceSessionId.v2', 'web-player-device:');
  const ownerToken = api.stableIdentity(sessionStorage, 'emosonic.webPlayer.ownerToken.v2', 'web-player-tab:');
  let persistedBroadcastRecovery = null;
  try {
    persistedBroadcastRecovery = JSON.parse(
      localStorage.getItem('emosonic.webPlayer.broadcastRecovery.v2') || 'null',
    );
  } catch (_error) {
    localStorage.removeItem('emosonic.webPlayer.broadcastRecovery.v2');
  }
  const lock = new api.PlayerOwnerLock({
    ownerToken,
    onLost() {
      revokePlayer();
      document.getElementById('strict-retry-connection').hidden = true;
      document.getElementById('strict-owner-warning').classList.remove('d-none');
      text('strict-connection-state', 'secondary tab');
    },
  });
  const state = {
    client: null,
    contextId: localStorage.getItem('emosonic.webPlayer.playbackContextId.v2'),
    queue: [],
    index: 0,
    playbackState: 'stopped',
    trackMeta: {},
    devices: [],
    devicesKnown: false,
    bindings: [],
    userGestureSeen: false,
    followingContextId: null,
    followLeasePhase: null,
    followLeaseKnown: false,
    followTimer: null,
    followPoll: null,
    followRecord: null,
    followDelivery: null,
    followExpiry: null,
    followRecoveryTimer: null,
    followLoadTimer: null,
    followStarting: false,
    followStop: null,
    followPlay: null,
    activeBroadcastId: persistedBroadcastRecovery?.broadcastId || null,
    broadcastContextId: persistedBroadcastRecovery?.playbackContextId || null,
    broadcastCursor: null,
    broadcastExecution: persistedBroadcastRecovery,
    broadcastPlay: null,
    pendingBroadcast: null,
    broadcastClockRefresh: null,
    broadcastRestorePending: Boolean(persistedBroadcastRecovery),
    pendingPrepare: null,
    handoffPlayPending: null,
    handoffRecord: null,
    releasedQueue: null,
    releasedQueueAccount: null,
    handoffRecovery: null,
    handoffNeedsRecovery: false,
    handoffClosing: false,
    checkingBinding: null,
    stoppedPositionMs: 0,
    handoffPrepareFingerprints: new Map(),
    processedCommands: new Set(),
    contextSnapshots: new Map(),
    localMediaHandshakeGeneration: null,
    offlineSelection: null,
    appliedControlVersions: new Map(),
    controlLeases: new Map(),
    controlTail: null,
    localSelection: null,
    queueMutation: Promise.resolve(),
    feedbackMutation: Promise.resolve(),
    queuedProgress: null,
    clockProbe: null,
    volumeMutation: Promise.resolve(),
    logLines: [],
  };

  const capabilities = {
    playbackContextV2: true,
    playbackPrepare: true,
    effectiveAtPlayback:
      optionalProfiles.handoff === true || optionalProfiles.broadcast === true || optionalProfiles.follow === true,
    canPlay: true,
    canPause: true,
    canSeek: true,
    canSetVolume: true,
    remoteVolumeControl: true,
    supportsFollow: optionalProfiles.follow === true,
    supportsBroadcast: optionalProfiles.broadcast === true,
  };

  function text(id, value) { document.getElementById(id).textContent = value; }
  function renderConnection(connection) {
    const label = document.getElementById('stage-network');
    const [en,zh] = connection === 'ready' ? ['','']
      : connection === 'protocol_error' ? ['Connection error','实时连接异常']
      : ['disconnected','offline'].includes(connection) ? ['Disconnected','实时连接已断开']
      : ['Connecting…','正在连接…'];
    label.dataset.i18nEn = en;
    label.dataset.i18nZh = zh;
    label.textContent = window.i18nText?.(en,zh) ?? en;
  }
  function formatMs(value) {
    const seconds = Math.max(0, Math.floor((Number(value) || 0) / 1000));
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
  }
  function currentPositionMs() { return Math.max(0, Math.floor((audio.currentTime || 0) * 1000)); }
  function durationMs() {
    if (Number.isFinite(audio.duration)) return Math.floor(audio.duration * 1000);
    return Number(state.trackMeta[state.queue[state.index]]?.durationMs) || 0;
  }
  function log(message, level = 'info') {
    state.logLines.unshift(`[${new Date().toLocaleTimeString()}] ${level}: ${message}`);
    state.logLines = state.logLines.slice(0, 20);
    document.getElementById('strict-player-log').textContent = state.logLines.join('\n');
  }
  function showError(message) {
    const element = document.getElementById('strict-player-error');
    log(message, 'error');
    const disconnected = message?.startsWith('Socket disconnected: ');
    // A background request lost with the socket must not replace an unresolved
    // queue, playback or protocol error. Keep its raw reason in diagnostics.
    if (disconnected && element.textContent && !element.dataset.disconnected) return;
    if (disconnected) element.dataset.disconnected = 'true';
    else delete element.dataset.disconnected;
    element.textContent = disconnected
      ? i18nText('Player disconnected. Waiting to reconnect.','播放器已断开，正在等待重连。')
      : message;
    element.classList.remove('d-none');
  }
  function clearError() {
    const error = document.getElementById('strict-player-error');
    delete error.dataset.disconnected;
    error.classList.add('d-none');
    error.textContent = '';
  }
  function updateCapabilityUi() {
    const ready = state.client && state.client.state === 'ready';
    const followEnabled = ready
      && state.followLeaseKnown
      && state.client.capability('supportsFollow');
    document.getElementById('strict-follow-start').disabled = !followEnabled || followBusy()
      || handoffBusy() || Boolean(state.activeBroadcastId) || Boolean(state.localSelection);
    document.getElementById('strict-follow-stop').disabled = !ready || !state.followingContextId
      || state.followStarting || Boolean(state.followStop);
    document.getElementById('strict-follow-source').disabled = followBusy();
    document.getElementById('strict-follow-refresh').disabled = !followEnabled || state.followStarting;
    for (const button of document.querySelectorAll?.('#strict-search-results button') || []) {
      button.disabled = followBusy() || Boolean(state.editing);
    }
  }
  function followBusy() {
    return state.followStarting || Boolean(state.followingContextId);
  }
  function cancelFollowDelivery() {
    if (state.followDelivery) for (const cancel of state.followDelivery.cleanups) cancel();
    state.followDelivery = null;
    clearTimeout(state.followExpiry);
    state.followExpiry = null;
  }
  function clearFollowTimers() {
    audio.removeEventListener('error', followMediaError);
    cancelFollowDelivery();
    clearInterval(state.followTimer);
    state.followTimer = null;
    state.followPoll = null;
    clearTimeout(state.followRecoveryTimer);
    state.followRecoveryTimer = null;
    clearTimeout(state.followLoadTimer);
    state.followLoadTimer = null;
  }
  function clearTransientFollow(reason) {
    const sourcePlaybackContextId = state.followingContextId;
    if (!sourcePlaybackContextId) return;
    if (state.client) state.client.forgetSubscription(sourcePlaybackContextId);
    state.followingContextId = null;
    state.followLeasePhase = null;
    clearFollowTimers();
    state.followRecord = null;
    localStorage.removeItem(handoffKey('follow'));
    text('strict-follow-state', reason ? `stopped: ${reason}` : 'solo');
    updateHandoffUi();
    renderQueue();
  }
  function suspendTransientFollow(reason) {
    const sourcePlaybackContextId = state.followingContextId;
    if (!sourcePlaybackContextId) return;
    if (state.client) state.client.forgetSubscription(sourcePlaybackContextId);
    clearFollowTimers();
    state.followLeasePhase = 'recovery';
    audio.pause();
    state.playbackState = 'paused';
    text('strict-follow-state', `recovery pending: ${reason || state.followLeasePhase || 'connection lost'}`);
    updateCapabilityUi();
  }
  function clearPendingPrepare(reason, deferRecovery = false) {
    if (!state.pendingPrepare) return;
    const prepared = state.pendingPrepare;
    const standbyContextId = prepared.standbyContextId;
    prepared.invalidated = true;
    for (const cleanup of prepared.cleanups || []) cleanup();
    const recover = prepared.saved && prepared.ownsMedia;
    const preserveProof = recover && prepared.proofSent && (deferRecovery || reason === 'connection lost');
    if (recover) state.handoffNeedsRecovery = true;
    if (prepared.ownsMedia && !preserveProof) audio.pause();
    state.pendingPrepare = null;
    if (prepared.ownsMedia && !preserveProof) state.playbackState = standbyContextId ? 'idle' : 'paused';
    if (prepared.ownsMedia && !preserveProof && (!state.contextId || standbyContextId)) {
      state.queue = [];
      state.index = 0;
      audio.removeAttribute('src');
      delete audio.dataset.trackId;
      audio.load();
      renderQueue();
    }
    text('strict-handoff-state', reason || 'no handoff');
    updateHandoffUi();
    if (recover && !deferRecovery && reason !== 'connection lost') {
      recoverHandoff(reason === 'source changed' ? 'unknown' : 'failed');
    }
  }
  function setContextId(value) {
    if (state.contextId !== (value || null)) {
      state.offlineSelection = null;
      state.controlLeases.clear();
      state.controlTail = null;
    }
    state.contextId = value || null;
    text('strict-context-id', state.contextId || '-');
    text('strict-context-state', state.contextId ? 'context active' : 'no context');
    if (state.contextId) localStorage.setItem('emosonic.webPlayer.playbackContextId.v2', state.contextId);
    else localStorage.removeItem('emosonic.webPlayer.playbackContextId.v2');
  }
  function activeFeedbackContextId() {
    if (followBusy() || state.broadcastExecution || state.broadcastPlay || handoffBusy()) return null;
    return state.contextId;
  }
  function alreadyProcessed(action, payload) {
    const signature = api.stableStringify({ action, payload });
    if (state.processedCommands.has(signature)) return true;
    state.processedCommands.add(signature);
    if (state.processedCommands.size > 200) {
      state.processedCommands.delete(state.processedCommands.values().next().value);
    }
    return false;
  }

  function renderQueue() {
    window.renderPlayer?.(state, {
      format: formatMs, busy: handoffBusy() || followBusy() || Boolean(state.activeBroadcastId),
      play(index) {
        state.userGestureSeen = true;
        runQueueMutation(() => playIndex(index, 0, true)).catch(error => showError(error.message));
      },
      edit: editQueue,
    });
  }

  async function ensureMeta(trackIds, isCurrent = () => true) {
    const missing = Array.from(new Set(trackIds.filter((id) => id && !state.trackMeta[id])));
    for (let offset = 0; offset < missing.length; offset += META_BATCH_SIZE) {
      const params = new URLSearchParams();
      missing.slice(offset, offset + META_BATCH_SIZE).forEach((id) => params.append('ids', id));
      const response = await fetch(`${root.dataset.metaUrl}?${params}`, { credentials: 'same-origin' });
      if (!isCurrent()) return;
      if (!response.ok) throw new Error(`曲目元数据加载失败 (${response.status})`);
      const metadata = await response.json();
      if (!isCurrent()) return;
      Object.assign(state.trackMeta, metadata);
    }
  }

  function loadCurrent(positionMs = 0, seekExisting = true, isCurrent = () => true) {
    const trackId = state.queue[state.index];
    const meta = state.trackMeta[trackId];
    if (!trackId || !meta?.streamUrl) return false;
    const trackChanged = audio.dataset.trackId !== trackId;
    if (trackChanged) {
      audio.src = meta.streamUrl;
      audio.dataset.trackId = trackId;
    }
    if (trackChanged || seekExisting) {
      const contextId = state.contextId;
      const setPosition = () => {
        if (!isCurrent() || state.contextId !== contextId || audio.dataset.trackId !== trackId || state.pendingPrepare) return;
        try { audio.currentTime = Math.max(0, positionMs) / 1000; } catch (error) { /* metadata not ready */ }
      };
      if (audio.readyState >= 1) setPosition();
      else audio.addEventListener('loadedmetadata', setPosition, { once: true });
    }
    renderQueue();
    return true;
  }

  function loadRequiredCurrent(positionMs = 0, seekExisting = true, isCurrent) {
    const trackId = state.queue[state.index];
    if (loadCurrent(positionMs, seekExisting, isCurrent) && audio.dataset.trackId === trackId) return;
    audio.pause();
    audio.removeAttribute('src');
    delete audio.dataset.trackId;
    audio.load();
    state.playbackState = 'paused';
    throw new Error(`media_unavailable: ${trackId || 'missing track'}`);
  }

  async function safePlay(reason) {
    if (!lock.acquired) return false;
    const expectedTrackId = state.queue[state.index];
    if (!expectedTrackId || audio.dataset.trackId !== expectedTrackId || !audio.getAttribute('src')) {
      state.playbackState = 'paused';
      showError(`media_unavailable: ${expectedTrackId || 'missing track'}`);
      await reportFeedback();
      if (state.followingContextId) await stopFollow('media_unavailable');
      return false;
    }
    try {
      await audio.play();
      if (!lock.acquired) { audio.pause(); return false; }
      state.playbackState = 'playing';
      clearError();
      return true;
    } catch (error) {
      state.playbackState = audio.paused ? 'paused' : 'playing';
      showError(`autoplay_blocked: ${reason || error.message}`);
      await reportFeedback();
      if (state.followingContextId) await stopFollow('autoplay_blocked');
      return false;
    }
  }

  function setLocalSelection(selection) {
    state.localSelection = selection;
    updateCapabilityUi();
  }

  async function playIndex(index, positionMs, autoplay, syncContext = true, sendUpdate = true) {
    if (handoffBusy() || followBusy()) return false;
    if (!state.queue.length) return false;
    const released = state.releasedQueue;
    if (released && !state.contextId && !state.followingContextId && !state.activeBroadcastId) {
      await ensureMeta([state.queue[index]]);
      if (handoffBusy() || state.releasedQueue !== released || state.contextId) return false;
    }
    state.index = Math.max(0, Math.min(index, state.queue.length - 1));
    const selection = syncContext && state.contextId && !state.activeBroadcastId
      ? localPlaybackSnapshot() : null;
    if (selection) setLocalSelection(selection);
    let playbackStarted;
    try {
      loadRequiredCurrent(positionMs);
      playbackStarted = !autoplay || await safePlay('需要用户播放手势');
      if (!autoplay) audio.pause();
      if (selection && state.localSelection !== selection) return false;
      if (released && released === state.releasedQueue && !state.contextId && autoplay && playbackStarted
        && !state.followingContextId && !state.broadcastExecution) {
        await createContext();
      } else if (syncContext && state.contextId && !state.followingContextId && !state.broadcastExecution) {
        if (selection && state.client.state !== 'ready') {
          state.offlineSelection = selection;
        } else {
          const generation = state.client.bootstrapGeneration;
          try {
            await syncAuthorityQueue();
          } catch (error) {
            if (!selection || state.localSelection !== selection
                || generation === state.client.bootstrapGeneration) throw error;
            // A lost status read is different from a selection not yet sent.
            // Verify it on reconnect, never issue the same write again.
            log(error.message,'warning');
            state.offlineSelection = {...selection, interrupted:true};
          }
        }
      }
    } finally {
      if (selection && state.localSelection === selection) setLocalSelection(null);
    }
    if (sendUpdate) await reportFeedback();
    return playbackStarted;
  }

  async function sendFeedback(playbackContextId = null, terminal = null, restoring = false) {
    if (state.followingContextId || (state.followStarting && !restoring)) return;
    if ((state.localSelection || state.offlineSelection) && !terminal && !restoring) return;
    if (terminal?.isCurrent && !terminal.isCurrent()) return;
    if (!restoring && handoffBusy()) return;
    if (typeof playbackContextId !== 'string') {
      playbackContextId = activeFeedbackContextId();
    }
    if (!playbackContextId || !state.client || state.client.state !== 'ready') return;
    const trackId = state.queue[state.index];
    const lastApplied = state.appliedControlVersions.get(playbackContextId);
    if (!Number.isInteger(lastApplied)) {
      log(`等待 ${playbackContextId} 的 appliedControlVersion 加载完成`, 'warning');
      return;
    }
    // A queue sync may arrive before the matching device state. Keep the last
    // confirmed version for command results, but do not send stale passive reports.
    if (!terminal && lastApplied < state.client.cursor(playbackContextId)?.controlVersion) return;
    const committed = terminal?.executionStatus === 'committed';
    const appliedControlVersion = committed
      ? terminal.commandControlVersion
      : lastApplied;
    const payload = {
      playbackContextId,
      deviceSessionId,
      origin: terminal ? 'remoteCommand' : 'passive',
      appliedControlVersion,
      state: trackId
        ? (audio.paused ? (state.playbackState === 'stopped' ? 'stopped' : 'paused') : 'playing')
        : 'idle',
      positionMs: trackId ? (state.playbackState === 'stopped' && !audio.dataset.trackId
        ? state.stoppedPositionMs : currentPositionMs()) : 0,
      positionSampledAtServerMs: Math.round(state.client.serverNowMs()),
      playbackRate: audio.playbackRate,
      clientSeq: state.client.nextClientSeq(),
      volume: Math.round(audio.volume * 100),
      muted: audio.muted,
    };
    if (trackId) payload.trackId = trackId;
    if (terminal) {
      payload.executionStatus = terminal.executionStatus;
      payload.commandControlVersion = terminal.commandControlVersion;
      if (terminal.executionStatus === 'failed') {
        payload.errorCode = terminal.errorCode || 'playback_failed';
        if (terminal.errorMessage) payload.errorMessage = terminal.errorMessage;
      }
    }
    return state.client.request('playback.update', payload).then((response) => {
      const canonicalApplied = response?.payload?.appliedControlVersion;
      if (Number.isInteger(canonicalApplied)) {
        state.appliedControlVersions.set(playbackContextId, canonicalApplied);
      }
      if (!terminal && !restoring && payload.state === 'playing' && response.payload.state === 'playing'
        && canonicalApplied === appliedControlVersion && response.payload.trackId === trackId) {
        checkFeedbackClock(payload, response.payload.serverUpdatedAtMs);
      }
      return canonicalApplied === appliedControlVersion && response.payload.state === payload.state
        && response.payload.trackId === payload.trackId;
    }).catch((error) => {
      if (restoring) throw error;
      if (error.code === 'client_sequence_conflict') showError(error.message);
      else log(error.message, 'error');
    });
  }

  function reportFeedback(playbackContextId = null, terminal = null) {
    // An explicit transition supersedes a timer tick still waiting to sample.
    state.queuedProgress = null;
    const operation = state.feedbackMutation
      .catch(() => {})
      .then(() => sendFeedback(playbackContextId, terminal));
    state.feedbackMutation = operation;
    return operation;
  }

  function reportProgress() {
    const id = activeFeedbackContextId();
    if (!id || state.queuedProgress || state.client.state !== 'ready'
      || audio.paused || state.playbackState !== 'playing') return;
    // Keep one unsampled tick behind an outstanding ACK. Sample the actual
    // media when it can be sent, never a backlog of old positions.
    const generation = state.client.bootstrapGeneration;
    const pending = state.feedbackMutation.catch(() => {}).then(() => {
      if (state.queuedProgress !== pending) return;
      state.queuedProgress = null;
      if (generation !== state.client.bootstrapGeneration || id !== activeFeedbackContextId()
        || audio.paused || state.playbackState !== 'playing') return;
      return sendFeedback(id);
    });
    state.queuedProgress = state.feedbackMutation = pending;
  }

  function checkFeedbackClock(sent, acceptedAt) {
    const client = state.client;
    // The matching ACK must fall between sampling and reception, within
    // clock uncertainty. Its timestamp can reveal a clock step, but cannot
    // substitute for a real pong or refresh the position already sent.
    if (!Number.isSafeInteger(acceptedAt) || state.clockProbe
      || (sent.positionSampledAtServerMs <= acceptedAt + 50 && acceptedAt <= client.serverNowMs() + 50)) return;
    const generation = client.bootstrapGeneration;
    const previousOffset = client.serverNowMs() - client.monotonicNow();
    const probe = client.request('system.ping', {});
    state.clockProbe = probe;
    probe.then(() => {
      if (generation !== client.bootstrapGeneration || client !== state.client
        || sent.playbackContextId !== activeFeedbackContextId() || sent.trackId !== state.queue[state.index]
        || sent.appliedControlVersion !== state.appliedControlVersions.get(sent.playbackContextId)
        || client.serverNowMs() + 50 < acceptedAt
        || Math.abs(client.serverNowMs() - client.monotonicNow() - previousOffset) <= 50) return;
      reportProgress();
    }).catch(error => log(error.message, 'warning')).finally(() => {
      if (state.clockProbe === probe) state.clockProbe = null;
    });
  }

  async function sendDeviceVolume() {
    if (!state.client || state.client.state !== 'ready') return;
    await state.client.request('device.volume.update', {
      deviceSessionId,
      volume: Math.round(audio.volume * 100),
      clientSeq: state.client.nextClientSeq(),
    }).catch((error) => {
      if (error.code === 'client_sequence_conflict') showError(error.message);
      else log(error.message, 'error');
    });
  }

  function reportDeviceVolume() {
    const operation = state.volumeMutation
      .catch(() => {})
      .then(sendDeviceVolume);
    state.volumeMutation = operation;
    return operation;
  }

  function keepLocalMediaDuringHandshake(context) {
    return state.localMediaHandshakeGeneration === state.client.bootstrapGeneration
      && context?.playbackContextId === state.contextId
      && context.authorityClientId === clientId
      && context.authorityDeviceSessionId === deviceSessionId
      && !state.followingContextId && !state.broadcastExecution
      && Boolean(audio.getAttribute('src'))
      && audio.dataset.trackId === state.queue[state.index];
  }

  async function createContext() {
    const queueSongIds = state.queue.slice();
    const payload = {
      deviceSessionId,
      queueSongIds,
      positionMs: queueSongIds.length ? currentPositionMs() : 0,
      state: queueSongIds.length
        ? (audio.paused ? 'paused' : 'playing')
        : 'idle',
    };
    if (queueSongIds.length) {
      api.validateQueue(queueSongIds, state.index);
      payload.currentIndex = state.index;
    }
    const response = await state.client.request('playback.context.ensure', payload);
    const playbackContextId = response.payload.playbackContextId;
    if (state.releasedQueue && !localAuthority(response.payload)) throw new Error('新任务未绑定到本机');
    const resumed = state.releasedQueue && !audio.paused && response.payload.state === 'playing'
      && sameQueue({ queueSongIds, currentIndex: state.index }, response.payload);
    if (state.releasedQueue) storeReleasedQueue(null);
    setContextId(playbackContextId);
    state.client.rememberSubscription(playbackContextId);
    state.appliedControlVersions.set(
      playbackContextId,
      response.payload.controlVersion,
    );
    if (state.followStarting && !await sendFeedback(playbackContextId, null, true)) {
      throw new Error('等待本机任务确认，请稍后重试');
    }
    else if (!resumed && !keepLocalMediaDuringHandshake(response.payload)) await applyContext(response.payload);
  }

  async function ensureContext() {
    if (!state.contextId) await createContext();
  }

  async function syncAuthorityQueue(retry = true, proposed = null) {
    if (!state.contextId) await ensureContext();
    if (!state.contextId) return;
    if (proposed && !currentTarget(proposed.guard)) throw new Error('Playback target changed');
    const queue = proposed?.queueSongIds || state.queue;
    const index = proposed?.currentIndex ?? state.index;
    api.validateQueue(queue, index);
    const cursor = state.client.cursor(state.contextId);
    if (!cursor?.queueRevision) {
      await state.client.refreshContext(state.contextId);
      if (proposed) throw new Error('Queue changed. Check the player.');
      return syncAuthorityQueue(retry);
    }
    const payload = {
      playbackContextId: state.contextId,
      deviceSessionId,
      queueSongIds: queue.slice(),
      currentIndex: index,
      positionMs: proposed?.restart ? 0 : currentPositionMs(),
      positionSampledAtServerMs: Math.round(state.client.serverNowMs()),
      baseQueueRevision: cursor.queueRevision,
    };
    if (cursor.controlVersion) payload.baseControlVersion = cursor.controlVersion;
    try {
      const selection = !proposed && state.localSelection;
      await state.client.request('queue.context.sync', payload);
      if (selection) selection.accepted = true;
      if (state.client.state !== 'ready') throw new Error('Connection lost after queue sync');
      return await state.client.refreshContext(payload.playbackContextId);
    } catch (error) {
      if (retry && error.code === 'stale_version') {
        await state.client.refreshContext(state.contextId);
        return syncAuthorityQueue(false);
      }
      throw error;
    }
  }

  async function closeContext(reset = false) {
    if (state.followingContextId || state.activeBroadcastId) {
      throw new Error('Follow/Broadcast 活动时不能关闭 authority Context');
    }
    if (!state.contextId) {
      if (state.releasedQueue) {
        storeReleasedQueue(null);
        audio.removeAttribute('src');
        delete audio.dataset.trackId;
        audio.load();
        state.playbackState = 'idle';
      }
      state.queue = [];
      state.index = 0;
      renderQueue();
      return;
    }
    const closingId = state.contextId;
    const cursor = state.client.cursor(closingId);
    if (!cursor || !Number.isInteger(cursor.epoch) || !Number.isInteger(cursor.version)) {
      throw new Error('PlaybackContext cursor is not ready for close');
    }
    const borrowed = state.handoffRecord?.borrowed === closingId;
    if (borrowed) {
      state.handoffClosing = reset ? 'reset' : 'closing';
      updateHandoffUi();
    }
    try {
      await state.client.request('playback.context.close', {
        playbackContextId: closingId,
        expectedEpoch: cursor.epoch,
        baseVersion: cursor.version,
      });
    } catch (error) {
      if (borrowed && error.code === 'stale_version') await state.client.refreshContext(closingId);
      throw error;
    } finally {
      if (borrowed) {
        state.handoffClosing = false;
        updateHandoffUi();
      }
    }
    if (state.contextId !== closingId) return;
    state.client.forgetSubscription(closingId);
    if (borrowed && !reset) return finishBorrowed(closingId);
    setContextId(null);
    state.queue = [];
    state.index = 0;
    audio.pause();
    audio.removeAttribute('src');
    delete audio.dataset.trackId;
    audio.load();
    state.playbackState = 'stopped';
    renderQueue();
  }

  async function reconcileLocalSelection(context, deviceStates) {
    const selected = state.offlineSelection;
    state.offlineSelection = null;
    // A disconnected player may advance locally. Never replay its selection
    // over another owner, a newer queue, or an intervening remote command.
    const generation = state.client.bootstrapGeneration;
    const canReconcile = snapshot => lock.acquired && state.client.state === 'ready'
      && state.client.bootstrapGeneration === generation && state.client.userName === bootstrap.userName
      && state.followLeaseKnown && !followBusy() && !state.handoffRecord && !handoffBusy()
      && !state.activeBroadcastId && !state.pendingBroadcast && !state.controlLeases.size
      && keepLocalMediaDuringHandshake(snapshot) && state.client.isCurrentContextSnapshot(snapshot);
    if (!canReconcile(context) || audio.error || !playbackMediaMatches(selected)) return;
    const id = context.playbackContextId;
    if (selected.interrupted) {
      if (!selected.accepted || selected.playbackContextId !== id || selected.epoch !== context.epoch
          || selected.queueRevision + 1 !== context.queueRevision || !sameQueue(selected,context)
          || selected.controlVersion + 1 !== context.controlVersion || context.trackId !== audio.dataset.trackId) {
        showError(i18nText('Queue not confirmed. Check the player.','队列结果待核对，请检查播放器。'));
        return;
      }
      state.appliedControlVersions.set(id,context.controlVersion);
      return reportFeedback(id);
    }
    if (selected.playbackContextId !== id || selected.epoch !== context.epoch
        || selected.queueRevision !== context.queueRevision || selected.controlVersion !== context.controlVersion
        || state.appliedControlVersions.get(id) !== context.controlVersion
        || api.stableStringify(selected.queueSongIds) !== api.stableStringify(context.queueSongIds)) {
      return applyContext(context, deviceStates);
    }
    if (!sameQueue(selected, context)) {
      setLocalSelection(selected);
      try {
        const response = await syncAuthorityQueue(false);
        const updated = response.payload.playbackContext;
        // The new connection has no device observation yet. Only acknowledge
        // our own accepted queue change, verified against the actual media.
        if (!canReconcile(updated) || updated.epoch !== selected.epoch
            || updated.queueRevision !== selected.queueRevision + 1 || !sameQueue(selected, updated)
            || updated.controlVersion !== selected.controlVersion + 1 || updated.playbackContextId !== id
            || state.localSelection !== selected
            || !playbackMediaMatches(updated) || audio.error || audio.dataset.trackId !== updated.trackId) return;
        state.appliedControlVersions.set(id, updated.controlVersion);
      } finally {
        if (state.localSelection === selected) setLocalSelection(null);
      }
    }
    await reportFeedback(id);
  }

  async function restoreContext() {
    if (!state.contextId) return;
    try {
      const response = await state.client.subscribe(state.contextId);
      const context = response.payload.playbackContext;
      if (context.playbackContextId === state.contextId && !state.followingContextId
        && !state.activeBroadcastId && transferredContext(context, state.contextId)) {
        releaseSource(state.contextId, context.authorityClientId);
        return false;
      }
      if (state.activeBroadcastId && !state.broadcastExecution && localAuthority(context)) {
        // Rebind the original source without loading the pre-restart snapshot.
        // Only a fresh report of the actual media can resume its mirrors.
        if (state.broadcastContextId === context.playbackContextId
            && lock.acquired && audio.getAttribute('src') && !audio.error
            && audio.dataset.trackId === state.queue[state.index]
            && state.appliedControlVersions.get(state.contextId) === context.controlVersion
            && state.client.isCurrentContextSnapshot(context)) await reportFeedback();
        return;
      }
      if (state.offlineSelection) return await reconcileLocalSelection(context, response.payload.deviceStates);
      if (!state.followingContextId && !keepLocalMediaDuringHandshake(context)) await applyContext(context);
    } catch (error) {
      if (['not_found', 'context_closed'].includes(error.code)) {
        setContextId(null);
        return;
      }
      throw error;
    }
  }

  function executingControl(context) {
    return Array.from(state.controlLeases.values()).some(lease => lease.executing
      && lease.contextId === context?.playbackContextId && lease.generation === state.client.bootstrapGeneration
      && (lease.replacing || context.controlVersion <= lease.version));
  }

  async function applyContext(context, deviceStates = []) {
    // The command echo carries the previous transport state until this
    // authority reports actual execution. Don't pause or reload that media.
    if (executingControl(context)) return;
    if (!lock.acquired || (state.editing && context?.playbackContextId === state.editing.id)) return;
    if (followBusy() || handoffBusy() || state.broadcastExecution || state.pendingBroadcast) return;
    if (!context || typeof context.playbackContextId !== 'string') return;
    const incomingCurrent = state.client.isCurrentContextSnapshot(context);
    const canonicalContext = state.client.cursor(context.playbackContextId);
    if (canonicalContext && Array.isArray(canonicalContext.queueSongIds)) {
      context = { ...context, ...canonicalContext };
    }
    if (context.authorityClientId && !localAuthority(context)) return;
    if (!Array.isArray(context.queueSongIds)) return;
    const expectedContextId = state.contextId;
    if (context.playbackContextId !== expectedContextId) return;
    const snapshot = Number.isInteger(context.epoch) && Number.isInteger(context.version)
      ? { epoch: context.epoch, version: context.version }
      : null;
    const appliedSnapshot = state.contextSnapshots.get(context.playbackContextId);
    if (
      !incomingCurrent
      && snapshot
      && appliedSnapshot
      && (
        appliedSnapshot.epoch > snapshot.epoch
        || (appliedSnapshot.epoch === snapshot.epoch && appliedSnapshot.version >= snapshot.version)
      )
    ) return;
    if (!incomingCurrent) deviceStates = [];
    if (
      snapshot
      && appliedSnapshot
      && (
        snapshot.epoch < appliedSnapshot.epoch
        || (snapshot.epoch === appliedSnapshot.epoch && snapshot.version < appliedSnapshot.version)
      )
    ) return;
    if (snapshot) state.contextSnapshots.set(context.playbackContextId, snapshot);
    // An authority queue echo still has the previous transport state. Keep the
    // user's local play and wait for the new device version before reporting it.
    const selection = state.localSelection;
    if (selection?.playbackContextId === expectedContextId && localAuthority(context)
      && context.epoch === selection.epoch && context.queueRevision === selection.queueRevision + 1
      && sameQueue(selection, context) && audio.dataset.trackId === context.trackId && !audio.paused) {
      const own = deviceStates.find((item) => item.clientId === clientId && item.deviceSessionId === deviceSessionId
        && item.appliedControlVersion === context.controlVersion && item.trackId === context.trackId);
      if (own) state.appliedControlVersions.set(expectedContextId, own.appliedControlVersion);
      return;
    }
    await ensureMeta(context.queueSongIds);
    if (!lock.acquired || state.editing || executingControl(context)
        || handoffBusy() || state.broadcastExecution || state.pendingBroadcast) return;
    if (followBusy() || state.contextId !== expectedContextId) return;
    if (snapshot) {
      const latestSnapshot = state.contextSnapshots.get(context.playbackContextId);
      if (
        !latestSnapshot
        || latestSnapshot.epoch !== snapshot.epoch
        || latestSnapshot.version !== snapshot.version
      ) return;
    }
    state.queue = context.queueSongIds.slice();
    const ownDeviceState = Array.isArray(deviceStates)
      ? deviceStates.find((item) => item.clientId === clientId)
      : null;
    if (Number.isInteger(ownDeviceState?.appliedControlVersion)) {
      state.appliedControlVersions.set(
        context.playbackContextId,
        ownDeviceState.appliedControlVersion,
      );
    }
    if (!state.queue.length) {
      state.index = 0;
      state.playbackState = 'idle';
      audio.pause();
      audio.removeAttribute('src');
      delete audio.dataset.trackId;
      audio.load();
      renderQueue();
      if (state.appliedControlVersions.has(context.playbackContextId)) {
        await reportFeedback(context.playbackContextId);
      }
      return;
    }
    const playback = context;
    const feedbackIndex = typeof playback.trackId === 'string'
      ? state.queue.indexOf(playback.trackId)
      : -1;
    const requestedIndex = feedbackIndex >= 0 ? feedbackIndex : (context.currentIndex || 0);
    state.index = Math.max(0, Math.min(requestedIndex, state.queue.length - 1));
    state.playbackState = playback.state || 'stopped';
    loadRequiredCurrent(context.positionMs || 0);
    if (playback.state === 'playing') {
      await safePlay('远程播放需要用户手势');
    } else if (playback.state === 'paused') audio.pause();
    else { audio.pause(); state.playbackState = 'stopped'; }
    renderQueue();
    await reportFeedback();
  }

  let bindingSequence = 0;
  async function refreshBindings() {
    const version = ++bindingSequence;
    const bindings = await state.client.fetchContextBindings();
    if (version !== bindingSequence) return;
    state.bindings = bindings;
    const onlinePlayers = new Set(state.devices.filter((device) => (
      device.clientId !== clientId && device.roles.includes('player')
    )).map((device) => `${device.clientId}\u0000${device.deviceSessionId}`));
    const options = state.bindings.filter((binding) => onlinePlayers.has(`${binding.clientId}\u0000${binding.deviceSessionId}`));
    if (
      state.followingContextId
      && !options.some((binding) => binding.playbackContextId === state.followingContextId)
    ) {
      followSourceUnavailable('source offline');
    }
    const select = document.getElementById('strict-follow-source');
    const key = JSON.stringify(options.map(b=>[b.clientId,b.deviceSessionId,b.playbackContextId]));
    if (state.followOptionKey === key) return;
    state.followOptionKey = key;
    const previous = select.value;
    const session = select.selectedOptions?.[0]?.dataset?.session;
    select.innerHTML = '<option value="">选择在线播放源</option>';
    options.forEach((binding) => {
      const option = document.createElement('option');
      option.value = binding.playbackContextId;
      if (option.dataset) option.dataset.session = binding.deviceSessionId;
      option.selected = previous === binding.playbackContextId && binding.deviceSessionId === session;
      option.textContent = `${binding.clientId} · ${binding.playbackContextId}`;
      select.append(option);
    });
  }

  async function restoreFollowLease() {
    const generation = state.client.bootstrapGeneration;
    const url = new URL(bootstrap.followLeaseUrl, window.location.origin);
    url.searchParams.set('clientId', clientId);
    url.searchParams.set('deviceSessionId', deviceSessionId);
    const response = await fetch(url, {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!response.ok) throw new Error(`Follow 状态恢复失败 (${response.status})`);
    const payload = await response.json();
    if (state.client.bootstrapGeneration !== generation || state.client.state !== 'ready') return;
    const lease = payload?.lease;
    if (lease === null) {
      state.followLeaseKnown = true;
      if (state.followingContextId) {
        // A lost stop ACK can leave a locally journaled task after the server released it.
        await stopFollow('server lease cleared', true);
        return { restored: true };
      } else updateCapabilityUi();
      return null;
    }
    if (
      !lease
      || typeof lease.sourcePlaybackContextId !== 'string'
      || !lease.sourcePlaybackContextId
      || typeof lease.suspendedPlaybackContextId !== 'string'
      || !lease.suspendedPlaybackContextId
      || !FOLLOW_LEASE_PHASES.has(lease.phase)
    ) throw new Error('Follow 状态响应无效');
    state.followLeaseKnown = true;
    if (state.followRecord?.sourcePlaybackContextId !== lease.sourcePlaybackContextId
      || state.followRecord?.suspendedPlaybackContextId !== lease.suspendedPlaybackContextId) {
      state.followRecord = lease; // Never replay a snapshot from another relationship.
    }
    state.followingContextId = lease.sourcePlaybackContextId;
    state.followLeasePhase = lease.phase;
    clearFollowTimers();
    audio.pause();
    state.playbackState = 'paused';
    const label = lease.phase === 'cleanupRequired'
      ? `cleanup required: ${lease.sourcePlaybackContextId}`
      : `recovery pending (${lease.phase}): ${lease.sourcePlaybackContextId}`;
    text('strict-follow-state', label);
    updateHandoffUi();
    renderQueue();
    return lease;
  }

  function saveFollowRecord(record) {
    localStorage.setItem(handoffKey('follow'), JSON.stringify(record));
    state.followRecord = record;
  }

  function followSourceUnavailable(reason) {
    if (state.followLeasePhase !== 'active') return;
    cancelFollowDelivery();
    clearTimeout(state.followLoadTimer);
    state.followLoadTimer = null;
    audio.pause();
    state.playbackState = 'paused';
    if (state.followRecoveryTimer) return;
    text('strict-follow-state', '等待跟播来源恢复');
    state.followRecoveryTimer = setTimeout(() => {
      stopFollow(reason).catch((error) => showError(error.message));
    }, 30000);
  }

  function followMediaError() {
    if (state.followLeasePhase === 'active' && audio.error) {
      stopFollow('media failed').catch((error) => showError(error.message));
    }
  }

  function nextFollowDelivery() {
    cancelFollowDelivery();
    const delivery = { cleanups: new Set() };
    state.followDelivery = delivery;
    const generation = state.client.bootstrapGeneration;
    delivery.current = () => state.followDelivery === delivery && lock.acquired
      && state.client.state === 'ready' && state.client.bootstrapGeneration === generation;
    return delivery;
  }

  function clearFollowMedia() {
    audio.pause();
    audio.removeAttribute('src');
    delete audio.dataset.trackId;
    audio.load();
    state.queue = [];
    state.index = 0;
    state.playbackState = 'idle';
    renderQueue();
  }

  async function applyFollowStatus(context, devices) {
    if (state.followLeasePhase !== 'active' || !state.client.isCurrentContextSnapshot(context)) return;
    if (state.devicesKnown && !state.devices.some((device) => device.clientId === context.authorityClientId
      && device.deviceSessionId === context.authorityDeviceSessionId && device.roles.includes('player'))) {
      followSourceUnavailable('source offline');
      return;
    }
    const idle = context.state === 'idle' && context.queueSongIds?.length === 0;
    const fact = devices?.find((item) => item.clientId === context.authorityClientId
      && item.deviceSessionId === context.authorityDeviceSessionId
      && item.appliedControlVersion === context.controlVersion);
    // An older poll may arrive after a newer server-confirmed progress event.
    const previous = state.followDelivery?.fact;
    if (!idle && previous && previous.clientId === fact?.clientId && previous.deviceSessionId === fact.deviceSessionId
      && previous.appliedControlVersion === fact.appliedControlVersion
      && previous.serverUpdatedAtMs > fact.serverUpdatedAtMs) return;
    const now = state.client.serverNowMs();
    const playing = fact?.state === 'playing';
    const sampled = Math.min(fact?.serverUpdatedAtMs, fact?.positionSampledAtServerMs);
    if (!idle && (!fact || !['playing', 'paused', 'stopped'].includes(fact.state)
      || !fact.trackId || fact.trackId !== context.queueSongIds?.[context.currentIndex]
      || fact.trackId !== context.trackId || !Number.isSafeInteger(fact.positionMs) || fact.positionMs < 0
      || !Number.isFinite(fact.playbackRate) || fact.playbackRate < 0.5 || fact.playbackRate > 2
      || (playing && (!Number.isSafeInteger(fact.serverUpdatedAtMs)
        || !Number.isSafeInteger(fact.positionSampledAtServerMs) || now - sampled > 2000)))) {
      followSourceUnavailable('source stale');
      return;
    }
    clearTimeout(state.followRecoveryTimer);
    state.followRecoveryTimer = null;
    text('strict-follow-state', `following ${state.followingContextId}`);
    if (state.followDelivery?.context && api.stableStringify([context, fact])
      === api.stableStringify([state.followDelivery.context, previous])) return;
    const delivery = nextFollowDelivery();
    const { current } = delivery;
    delivery.fact = fact;
    delivery.context = context;
    if (idle) {
      clearTimeout(state.followLoadTimer);
      state.followLoadTimer = null;
      clearFollowMedia();
      return;
    }
    // Fresh samples for the same source must not keep a failed media load alive indefinitely.
    if (!state.followLoadTimer) {
      state.followLoadTimer = setTimeout(() => {
        stopFollow('media timeout').catch((error) => showError(error.message));
      }, 8000);
    }
    if (playing) {
      state.followExpiry = setTimeout(() => {
        if (current()) followSourceUnavailable('source stale');
      }, Math.max(1, 2001 - (now - sampled)));
    }
    try {
      api.validateQueue(context.queueSongIds, context.currentIndex);
      if (!playing || audio.dataset.trackId !== fact.trackId) audio.pause();
      await ensureMeta(context.queueSongIds, current);
      if (!current()) return;
      state.queue = context.queueSongIds.slice();
      state.index = context.currentIndex;
      const elapsed = playing ? Math.max(0, state.client.serverNowMs() - fact.positionSampledAtServerMs) : 0;
      const position = fact.positionMs + Math.floor(elapsed * fact.playbackRate);
      const seek = !playing || audio.paused || Math.abs(currentPositionMs() - position) > 1500;
      loadRequiredCurrent(position, seek, current);
      await waitForMirrorMedia(delivery, current);
      if (!current()) return;
      if (!playbackMediaMatches(context) || audio.error || (seek && Math.abs(currentPositionMs() - position) > 1000)) {
        throw new Error('跟播曲目加载或定位失败');
      }
      audio.playbackRate = fact.playbackRate;
      if (audio.playbackRate !== fact.playbackRate) throw new Error('无法设置跟播倍速');
      const starting = playing && audio.paused;
      if (starting) {
        state.followPlay = delivery;
        try {
          await audio.play();
          if (!current()) {
            if (state.playbackState !== 'playing') audio.pause();
            return;
          }
        } finally {
          if (state.followPlay === delivery) state.followPlay = null;
        }
      }
      if (audio.paused === playing) throw new Error('跟播播放状态不符');
      clearTimeout(state.followLoadTimer);
      state.followLoadTimer = null;
      state.playbackState = fact.state;
      // Do not lose the first heartbeat while the mirror is decoding or starting.
      // If we joined just after a report, check once before the next regular poll.
      if (delivery.progress) followProgress(delivery.progress);
      else if (starting && state.client.serverNowMs() - sampled >= 1000) refreshFollowSource();
    } catch (error) {
      if (!current()) return;
      showError(error.message);
      await stopFollow('media failed');
    }
  }

  function followProgress(update) {
    // The source reports every second, independently of our 1 s fallback poll.
    // Only advance an established, playing mirror from a newer canonical event.
    // Queue, authority and transport changes still require the full snapshot.
    const delivery = state.followDelivery;
    if (state.followLeasePhase !== 'active' || !delivery?.current()) return;
    const { context, fact } = delivery;
    if (fact?.state !== 'playing' || update?.state !== 'playing' || update.origin !== 'passive'
      || update.playbackContextId !== state.followingContextId
      || update.sourceClientId !== context.authorityClientId
      || update.deviceSessionId !== context.authorityDeviceSessionId
      || update.trackId !== fact.trackId || update.controlVersion !== context.controlVersion
      || update.appliedControlVersion !== context.controlVersion
      || state.client.cursor(state.followingContextId)?.controlVersion !== context.controlVersion
      || !Number.isSafeInteger(update.clientSeq) || update.clientSeq <= fact.clientSeq
      || !Number.isSafeInteger(update.serverUpdatedAtMs) || update.serverUpdatedAtMs <= fact.serverUpdatedAtMs
      || !Number.isSafeInteger(update.positionSampledAtServerMs)
      || update.positionSampledAtServerMs <= fact.positionSampledAtServerMs) return;
    if (audio.paused || state.followPlay === delivery) {
      if (state.followLoadTimer && (!delivery.progress || update.clientSeq > delivery.progress.clientSeq)) {
        delivery.progress = update;
      }
      return;
    }
    applyFollowStatus(context, [{ ...update, clientId: update.sourceClientId }])
      .catch((error) => showError(error.message));
  }

  function refreshFollowSource() {
    const record = state.followRecord;
    if (state.followLeasePhase !== 'active' || state.followPoll) return;
    const delivery = state.followDelivery;
    const poll = state.client.refreshContext(record.sourcePlaybackContextId);
    state.followPoll = poll;
    poll.catch((error) => {
      if (state.followRecord !== record || state.followLeasePhase !== 'active') return;
      if (['not_found', 'context_closed'].includes(error.code)) {
        stopFollow('source closed').catch((failure) => showError(failure.message));
      } else {
        // A transient poll failure is superseded by a newer canonical delivery.
        // Protocol and authorization failures must still fence playback.
        if (delivery !== state.followDelivery && !(error instanceof api.StrictProtocolError)
          && (!error.code || error.code === 'unavailable')) return;
        followSourceUnavailable('status unavailable');
      }
    }).finally(() => {
      if (state.followPoll === poll) state.followPoll = null;
    });
  }

  async function startFollow() {
    if (!state.client.capability('supportsFollow')) throw new Error('capability_required: supportsFollow');
    if (followBusy() || handoffBusy() || state.activeBroadcastId || !state.followLeaseKnown) return;
    if (state.localSelection) throw new Error('正在切换歌曲，请稍后再试');
    const sourcePlaybackContextId = document.getElementById('strict-follow-source').value;
    if (!sourcePlaybackContextId) throw new Error('请选择 Follow 播放源');
    state.followStarting = true;
    updateHandoffUi();
    renderQueue();
    const generation = state.client.bootstrapGeneration;
    const current = () => lock.acquired && state.client.bootstrapGeneration === generation
      && state.client.state === 'ready';
    let requested = false;
    try {
      await state.queueMutation;
      await state.feedbackMutation;
      if (!current()) return;
      await ensureContext();
      if (!current()) return;
      const id = state.contextId;
      if (!id || id === sourcePlaybackContextId) throw new Error('请先确认本机任务与跟播来源');
      const response = await state.client.refreshContext(id);
      if (!current()) return;
      const context = response.payload.playbackContext;
      const original = localPlaybackSnapshot();
      if (handoffBusy() || state.activeBroadcastId || state.controlLeases.size || state.contextId !== id
        || !localAuthority(context) || context.playbackContextId !== id || !sameQueue(original, context)
        || !state.client.isCurrentContextSnapshot(context)
        || state.appliedControlVersions.get(id) !== context.controlVersion
        || (original.queueSongIds.length && original.state !== 'stopped'
          && (!playbackMediaMatches(original) || audio.seeking || audio.ended))) {
        throw new Error('本机播放状态仍在同步，请稍后重试');
      }
      const baseline = {
        action: 'follow.start', status: 'active', sourcePlaybackContextId,
        suspendedPlaybackContextId: id, suspendedAuthorityClientId: clientId,
        suspendedAuthorityDeviceSessionId: deviceSessionId, suspendedEpoch: context.epoch,
        suspendedVersion: context.version, suspendedQueueRevision: context.queueRevision,
        suspendedControlVersion: context.controlVersion, suspendedAppliedControlVersion: context.controlVersion,
      };
      saveFollowRecord({ sourcePlaybackContextId, suspendedPlaybackContextId: id, original, version: context.version });
      requested = true;
      const ack = await state.client.request('follow.start', { sourcePlaybackContextId, deviceSessionId });
      if (!current()) return;
      state.followingContextId = sourcePlaybackContextId;
      if (api.stableStringify(ack.payload) !== api.stableStringify(baseline)) {
        throw new Error('跟播确认与本机原任务不符');
      }
      state.followLeasePhase = 'active';
      audio.addEventListener('error', followMediaError);
      audio.pause();
      state.playbackState = 'paused';
      state.client.rememberSubscription(sourcePlaybackContextId);
      text('strict-follow-state', `following ${sourcePlaybackContextId}`);
      state.followTimer = setInterval(refreshFollowSource, 1000);
      refreshFollowSource();
    } catch (error) {
      if (requested && current()) {
        if (error.code && !state.followingContextId) {
          state.followRecord = null;
          localStorage.removeItem(handoffKey('follow'));
        } else {
          // An unknown or mismatched ACK must never select the source media.
          state.followingContextId = sourcePlaybackContextId;
          await stopFollow('start failed', false, true);
        }
      }
      throw error;
    } finally {
      state.followStarting = false;
      updateHandoffUi();
      renderQueue();
    }
  }

  async function restoreFollowTask(delivery) {
    const record = state.followRecord;
    const id = record.suspendedPlaybackContextId;
    const { current } = delivery;
    let response;
    try {
      response = await state.client.refreshContext(id);
    } catch (error) {
      if (!current()) return;
      if (!['not_found', 'context_closed'].includes(error.code) || error.payload?.playbackContextId !== id) throw error;
    }
    if (!current()) return;
    const context = response?.payload.playbackContext;
    if (context && (context.playbackContextId !== id || !state.client.isCurrentContextSnapshot(context))) {
      throw new Error('原播放任务已更新，请重试');
    }
    if (response && (!context?.authorityClientId || !context.authorityDeviceSessionId)) {
      throw new Error('无法确认原播放任务归属');
    }
    if (!context || !localAuthority(context)) {
      clearFollowMedia();
      state.client.forgetSubscription(id);
      if (state.contextId === id) setContextId(null);
      return;
    }
    const original = record.original;
    const unchanged = original?.playbackContextId === id && sameQueue(original, context)
      && original.epoch === context.epoch && record.version === context.version
      && original.queueRevision === context.queueRevision && original.controlVersion === context.controlVersion;
    const device = response.payload.deviceStates?.find((item) => item.clientId === clientId
      && item.deviceSessionId === deviceSessionId && item.appliedControlVersion === context.controlVersion
      && item.trackId === context.trackId && Number.isInteger(item.positionMs) && item.state);
    const playback = unchanged ? original : device || context;
    const valid = () => localAuthority(state.client.cursor(id)) && state.client.isCurrentContextSnapshot(context)
      && state.client.cursor(id).controlVersion === context.controlVersion;
    await restoreLocalPlayback(delivery, current, valid, context, playback, playback.playbackRate ?? 1);
  }

  function stopFollow(reason, released = false, untouched = false) {
    if (state.followStop) return state.followStop;
    if (!state.followingContextId) return Promise.resolve();
    const pending = finishFollow(reason, released, untouched).finally(() => {
      if (state.followStop === pending) state.followStop = null;
      updateCapabilityUi();
    });
    state.followStop = pending;
    updateCapabilityUi();
    return pending;
  }

  async function finishFollow(reason, released, untouched) {
    const sourcePlaybackContextId = state.followingContextId;
    clearFollowTimers();
    const delivery = nextFollowDelivery();
    const { current } = delivery;
    state.followLeasePhase = 'restoring';
    try {
      if (!untouched) {
        audio.pause();
        state.playbackState = 'paused';
        await restoreFollowTask(delivery);
        if (!current()) return;
      }
      if (!released) {
        state.followLeasePhase = 'stopPending';
        const ack = await state.client.request('follow.stop', { sourcePlaybackContextId });
        if (!current()) return;
        if (ack.payload?.action !== 'follow.stop') throw new Error('无法确认已停止跟播');
      }
    } catch (error) {
      if (!current()) return;
      suspendTransientFollow('stop failed');
      throw error;
    }
    if (state.handoffRecord?.borrowed === state.contextId) state.handoffNeedsRecovery = false;
    clearTransientFollow(reason);
    if (state.handoffRecord && !state.contextId) await recoverHandoff();
    else if (!untouched && state.contextId) await reportFeedback();
  }

  async function applyControl(message) {
    if (alreadyProcessed(message.action, message.payload)) return;
    const payload = message.payload || {};
    if (message.action === 'device.setVolume') {
      audio.volume = Math.max(0, Math.min(100, payload.volume)) / 100;
      document.getElementById('strict-volume').value = String(Math.round(audio.volume * 100));
      await reportDeviceVolume();
      if (activeFeedbackContextId()) await reportFeedback();
      return;
    }
    if (followBusy()) return;
    const handoffCommit = message.action === 'player.play' && payload.handoffId;
    if (
      !handoffCommit
      && payload.playbackContextId !== state.contextId
      && payload.playbackContextId !== state.followingContextId
    ) return;
    if (handoffCommit) {
      await commitHandoff(payload);
      return;
    }
    if (handoffBusy()) return;
    const commandControlVersion = payload.controlVersion;
    const leaseKey = `${payload.playbackContextId}\u0000${commandControlVersion}`;
    const client = state.client;
    const generation = client.bootstrapGeneration;
    const receivedAt = client.monotonicNow();
    const previous = state.controlTail;
    const lease = { generation, contextId: payload.playbackContextId, version: commandControlVersion };
    let release;
    lease.done = new Promise((resolve) => { release = resolve; });
    state.controlTail = lease;
    state.controlLeases.set(leaseKey, lease);
    const isCurrent = () => state.controlLeases.get(leaseKey) === lease
      && state.client === client && client.bootstrapGeneration === generation
      && client.state === 'ready' && client.socket?.connected
      && activeFeedbackContextId() === payload.playbackContextId;
    try {
      if (previous?.generation === generation && previous.contextId === lease.contextId) {
        await previous.done;
      }
      if (!isCurrent()) return;
      if (payload.dependsOnControlVersion !== undefined
        && (state.appliedControlVersions.get(lease.contextId) ?? 0) < payload.dependsOnControlVersion) {
        return; // The service settles successors of an uncommitted prerequisite.
      }
      let positionMs = message.action === 'queue.playItem' ? 0 : payload.positionMs;
      const scheduled = payload.effectiveAtServerMs !== undefined || payload.serverTimeMs !== undefined;
      if (scheduled) {
        if (!Number.isSafeInteger(payload.serverTimeMs) || payload.serverTimeMs < 0
          || !Number.isSafeInteger(payload.effectiveAtServerMs)
          || payload.effectiveAtServerMs - payload.serverTimeMs < 250) return;
        while (isCurrent() && client.isClockSynchronized() && client.serverNowMs() < payload.effectiveAtServerMs) {
          const delay = Math.ceil(payload.effectiveAtServerMs - client.serverNowMs());
          await new Promise((resolve) => setTimeout(resolve, delay));
        }
        if (!isCurrent()) return;
        if (!client.isClockSynchronized()) {
          // Without an offset bound, even a failure must not settle before eligibility.
          const remaining = receivedAt + payload.effectiveAtServerMs - payload.serverTimeMs - client.monotonicNow();
          if (remaining > 0) await new Promise((resolve) => setTimeout(resolve, Math.ceil(remaining)));
          if (!isCurrent()) return;
          throw new Error('clock_unsynchronized');
        }
      }
      if (message.action === 'queue.playItem') {
        await ensureMeta(payload.queueSongIds || [], isCurrent);
        if (!isCurrent()) return;
      }
      if (scheduled) {
        const lateMs = Math.max(0, client.serverNowMs() - payload.effectiveAtServerMs);
        if (lateMs > 1000) throw new Error('effective_at_missed');
        if (!client.isClockSynchronized()) throw new Error('clock_unsynchronized');
        const playingTarget = message.action === 'player.play' || message.action === 'queue.playItem'
          || (message.action === 'player.seek' && !audio.paused && !audio.ended);
        if (playingTarget && Number.isInteger(positionMs)) {
          positionMs += Math.floor(lateMs * audio.playbackRate);
        }
      }
      lease.executing = true;
      if (message.action === 'queue.playItem') {
        lease.replacing = true;
        state.queue = payload.queueSongIds.slice();
        if (!await playIndex(payload.queueIndex, positionMs, true, false, false)) {
          throw new Error('track_load_failed');
        }
      } else if (message.action === 'player.play') {
        if (Number.isInteger(positionMs)) loadCurrent(positionMs);
        else if (state.playbackState === 'stopped' && !audio.dataset.trackId) loadRequiredCurrent(state.stoppedPositionMs);
        if (!await safePlay('远程播放被浏览器阻止')) {
          throw new Error('playback_failed');
        }
      } else if (message.action === 'player.pause') {
        if (Number.isInteger(positionMs)) loadCurrent(positionMs);
        audio.pause();
        state.playbackState = 'paused';
      } else if (message.action === 'player.seek') {
        loadCurrent(positionMs);
      } else if (message.action === 'player.next') {
        if (!await playIndex((state.index + 1) % state.queue.length, 0, true, false, false)) {
          throw new Error('track_load_failed');
        }
      } else if (message.action === 'player.prev') {
        if (!await playIndex((state.index - 1 + state.queue.length) % state.queue.length, 0, true, false, false)) {
          throw new Error('track_load_failed');
        }
      }
      if (!isCurrent()) return;
      await reportFeedback(payload.playbackContextId, {
        executionStatus: 'committed', commandControlVersion, isCurrent,
      });
    } catch (error) {
      if (!isCurrent()) return;
      const errorCode = ['effective_at_missed', 'clock_unsynchronized', 'track_load_failed'].includes(error.message)
        ? error.message : (message.action === 'player.seek' ? 'seek_failed' : 'playback_failed');
      await reportFeedback(payload.playbackContextId, {
        executionStatus: 'failed',
        commandControlVersion,
        isCurrent,
        errorCode,
        errorMessage: error.message,
      });
      if (lease.replacing && isCurrent()) {
        lease.replacing = false;
        await restoreContext();
      }
      throw error;
    } finally {
      if (state.controlLeases.get(leaseKey) === lease) state.controlLeases.delete(leaseKey);
      if (state.controlTail === lease) state.controlTail = null;
      release();
    }
  }

  async function handleContextPrepare(payload) {
    if (alreadyProcessed('playback.context.prepare', payload)) return;
    if (payload.playbackContextId !== state.contextId) return;
    let queueSongIds = Array.isArray(payload.initialQueueSongIds)
      ? payload.initialQueueSongIds.slice()
      : state.queue.slice();
    if (followBusy() || handoffBusy() || !queueSongIds.length) {
      await state.client.request('playback.context.prepared', {
        playbackContextId: payload.playbackContextId,
        deviceSessionId,
        intentId: payload.intentId,
        ready: false,
        errorCode: followBusy() || handoffBusy() ? 'restore_in_progress' : 'queue_required',
      });
      return;
    }
    const currentIndex = Number.isInteger(payload.currentIndex)
      ? payload.currentIndex
      : Math.max(0, Math.min(state.index, queueSongIds.length - 1));
    const positionMs = Number.isInteger(payload.positionMs)
      ? payload.positionMs
      : 0;
    try {
      api.validateQueue(queueSongIds, currentIndex);
      await ensureMeta(queueSongIds);
      if (followBusy() || handoffBusy() || payload.playbackContextId !== state.contextId) throw new Error('Context changed');
      state.queue = queueSongIds;
      state.index = currentIndex;
      loadRequiredCurrent(positionMs);
      audio.pause();
      state.playbackState = 'paused';
      const cursor = state.client.cursor(payload.playbackContextId);
      if (!cursor) throw new Error('Context cursor is not hydrated');
      await state.client.request('queue.context.sync', {
        playbackContextId: payload.playbackContextId,
        deviceSessionId,
        queueSongIds: state.queue.slice(),
        currentIndex: state.index,
        positionMs,
        positionSampledAtServerMs: Math.round(state.client.serverNowMs()),
        baseQueueRevision: cursor.queueRevision,
        baseControlVersion: cursor.controlVersion,
      });
      await state.client.request('playback.context.prepared', {
        playbackContextId: payload.playbackContextId,
        deviceSessionId,
        intentId: payload.intentId,
        ready: true,
      });
      renderQueue();
    } catch (error) {
      await state.client.request('playback.context.prepared', {
        playbackContextId: payload.playbackContextId,
        deviceSessionId,
        intentId: payload.intentId,
        ready: false,
        errorCode: 'restore_failed',
        errorMessage: error.message,
      }).catch(() => {});
      throw error;
    }
  }

  function handoffBusy() {
    return Boolean(state.pendingPrepare || state.handoffPlayPending || state.handoffRecovery
      || state.handoffNeedsRecovery || state.handoffClosing);
  }

  function supportsHandoffRestore() {
    if (!optionalProfiles.handoff) return false;
    const key = 'emosonic.webPlayer.handoffProbe.v1';
    try {
      localStorage.setItem(key, '1');
      localStorage.removeItem(key);
      return true;
    } catch (_error) { return false; }
  }

  function handoffKey(kind = 'handoff') {
    // localStorage is origin-scoped. Only persist IDs and playback values, never media URLs.
    if (!state.client.userName) throw new Error('缺少接管记录的账号信息');
    return `emosonic.webPlayer.${kind}.v1.` + JSON.stringify([state.client.userName, clientId, deviceSessionId]);
  }

  function storeReleasedQueue(queue) {
    state.releasedQueue = queue;
    state.releasedQueueAccount = queue ? state.client.userName : null;
    try {
      const key = handoffKey('releasedQueue');
      if (queue) localStorage.setItem(key, JSON.stringify(queue));
      else localStorage.removeItem(key);
    } catch (_error) { log('无法持久保存已转交的本地队列', 'warning'); }
  }

  async function showReleasedQueue() {
    const saved = state.releasedQueue;
    state.queue = saved.queueSongIds.slice();
    state.index = saved.currentIndex;
    state.playbackState = !state.queue.length ? 'idle' : saved.stopped ? 'stopped' : 'paused';
    renderQueue();
    if (saved.stopped) {
      state.stoppedPositionMs = saved.positionMs;
      audio.playbackRate = saved.playbackRate;
      return;
    }
    if (!state.queue.length || audio.dataset.trackId === state.queue[state.index]) return;
    const current = () => state.releasedQueue === saved && !state.contextId && !state.pendingPrepare
      && !state.followingContextId && !state.activeBroadcastId && lock.acquired;
    await ensureMeta(state.queue, current);
    if (!current()) return;
    loadRequiredCurrent(saved.positionMs);
    audio.playbackRate = saved.playbackRate;
  }

  function storeHandoff(record) {
    if (record) localStorage.setItem(handoffKey(), JSON.stringify(record));
    else localStorage.removeItem(handoffKey());
    state.handoffRecord = record;
  }

  function localAuthority(context) {
    return context?.authorityClientId === clientId && context.authorityDeviceSessionId === deviceSessionId;
  }

  function sameQueue(snapshot, context) {
    return snapshot.currentIndex === (context.currentIndex ?? 0)
      && api.stableStringify(snapshot.queueSongIds) === api.stableStringify(context.queueSongIds);
  }

  function localPlaybackSnapshot() {
    const id = state.contextId;
    const cursor = id && state.client.cursor(id);
    const trackId = state.queue[state.index];
    const stopped = state.playbackState === 'stopped';
    return {
      playbackContextId: id, queueSongIds: state.queue.slice(), currentIndex: state.index,
      state: !trackId ? 'idle' : stopped ? 'stopped' : audio.paused ? 'paused' : 'playing',
      positionMs: !trackId ? 0 : stopped && !audio.dataset.trackId
        ? cursor?.positionMs ?? state.stoppedPositionMs : currentPositionMs(),
      playbackRate: audio.playbackRate, epoch: cursor?.epoch,
      queueRevision: cursor?.queueRevision, controlVersion: cursor?.controlVersion,
      ...(!id && state.releasedQueue ? { released: true } : {}),
    };
  }

  function saveHandoff(prepared) {
    const saved = localPlaybackSnapshot();
    const id = saved.playbackContextId;
    const cursor = id && state.client.cursor(id);
    const trackId = saved.queueSongIds[saved.currentIndex];
    const stopped = saved.state === 'stopped';
    const prior = state.handoffRecord;
    if ((prior && prior.borrowed !== id) || id === prepared.playbackContextId
      || (id && (!localAuthority(cursor) || !sameQueue(saved, cursor)
        || !Number.isInteger(cursor.controlVersion) || !Number.isInteger(cursor.epoch)
        || !Number.isInteger(cursor.queueRevision)
        || (trackId && (state.appliedControlVersions.get(id) !== cursor.controlVersion
          || (cursor.trackId && cursor.trackId !== trackId)))))
      || (trackId && ((!id && (!state.releasedQueue || !audio.paused))
        || (!stopped && (!playbackMediaMatches(saved) || audio.ended || audio.seeking))))
      || (!trackId && (state.queue.length || audio.dataset.trackId))
      || state.controlLeases.size) return false;
    storeHandoff({
      original: prior?.original || saved, borrowed: prepared.playbackContextId,
      receiving: { clientId: prepared.authorityClientId, deviceSessionId: prepared.authorityDeviceSessionId,
        epoch: prepared.sourceEpoch },
      ...(prior ? { rollback: saved } : {}),
    });
    prepared.saved = true;
    prepared.standbyContextId = id;
    return true;
  }

  function finishBorrowed(id) {
    if (state.handoffRecord?.borrowed !== id || state.pendingPrepare || state.contextId !== id) return;
    state.handoffNeedsRecovery = true;
    setContextId(null);
    audio.pause();
    return recoverHandoff('closed');
  }

  function releaseSource(id, newAuthority) {
    // Keep a local, paused queue without retaining any authority over the transferred task.
    const original = state.handoffRecord?.borrowed === id ? state.handoffRecord.original : null;
    const saved = original || { queueSongIds: state.queue, currentIndex: state.index,
      positionMs: currentPositionMs(), playbackRate: audio.playbackRate };
    state.handoffNeedsRecovery = false;
    state.client.forgetSubscription(id);
    setContextId(null);
    if (!audio.paused) audio.pause();
    storeReleasedQueue({ queueSongIds: saved.queueSongIds.slice(), currentIndex: saved.currentIndex,
      positionMs: saved.positionMs, playbackRate: saved.playbackRate, stopped: saved.state === 'stopped' });
    if (original) {
      storeHandoff(null);
      audio.removeAttribute('src');
      delete audio.dataset.trackId;
      audio.load();
    }
    showReleasedQueue().catch((error) => showError(error.message));
    text('strict-handoff-state', newAuthority ? `released to ${newAuthority}` : 'no handoff');
    updateHandoffUi();
  }

  function transferredContext(context, id) {
    return context?.playbackContextId === id && context.authorityClientId && context.authorityDeviceSessionId
      && !localAuthority(context) && Number.isInteger(context.epoch) && Number.isInteger(context.version)
      && Number.isInteger(context.controlVersion) && state.client.isCurrentContextSnapshot(context)
      && context.controlVersion > (state.appliedControlVersions.get(id) ?? state.handoffRecord?.controlVersion ?? 0);
  }

  async function checkSourceBinding() {
    const id = state.contextId;
    if (!id || state.checkingBinding || state.client.state !== 'ready' || handoffBusy()
      || state.followingContextId || state.activeBroadcastId) return;
    const check = { id, generation: state.client.bootstrapGeneration };
    state.checkingBinding = check;
    const current = () => state.checkingBinding === check && state.contextId === id && !handoffBusy()
      && state.client.bootstrapGeneration === check.generation && state.client.state === 'ready'
      && !state.followingContextId && !state.activeBroadcastId;
    try {
      const response = await state.client.refreshContext(id);
      const context = response.payload.playbackContext;
      if (current() && transferredContext(context, id)) releaseSource(id, context.authorityClientId);
    } catch (error) {
      if (!current()) return;
      if (error.code === 'context_closed' && error.payload?.playbackContextId === id && state.handoffRecord?.borrowed === id) {
        finishBorrowed(id);
      } else throw error;
    } finally {
      if (state.checkingBinding === check) state.checkingBinding = null;
    }
  }

  function handleSourceRelease(release) {
    const id = release.playbackContextId;
    const cursor = state.client.cursor(id);
    const borrowed = state.handoffRecord?.borrowed === id ? state.handoffRecord : null;
    if (!id || id !== state.contextId || state.pendingPrepare || state.handoffPlayPending
      || (state.handoffRecord && !borrowed)
      || state.followingContextId || state.activeBroadcastId || !release.handoffId
      || !release.newAuthorityClientId || !release.newAuthorityDeviceSessionId
      || release.newAuthorityClientId === clientId || !Number.isInteger(release.controlVersion)
      || release.controlVersion <= (state.appliedControlVersions.get(id) ?? borrowed?.controlVersion ?? 0)
      || release.controlVersion < cursor?.controlVersion
      || (release.controlVersion === cursor?.controlVersion
        && (cursor.authorityClientId !== release.newAuthorityClientId
          || cursor.authorityDeviceSessionId !== release.newAuthorityDeviceSessionId))
      || (audio.dataset.trackId && audio.dataset.trackId !== state.queue[state.index])) return;
    if (state.handoffRecovery) {
      for (const cleanup of state.handoffRecovery.cleanups) cleanup();
      state.handoffRecovery = null;
    }
    releaseSource(id, release.newAuthorityClientId);
  }

  function recoverHandoff(outcome = 'unknown') {
    if (state.handoffRecovery) return state.handoffRecovery.promise;
    if (!state.handoffRecord || !lock.acquired || state.client.state !== 'ready'
      || state.followingContextId || state.activeBroadcastId || state.pendingPrepare) return;
    const generation = state.client.bootstrapGeneration;
    const recovery = { cleanups: new Set(), outcome };
    state.handoffRecovery = recovery;
    state.handoffNeedsRecovery = true;
    updateHandoffUi();
    const current = () => state.handoffRecovery === recovery && lock.acquired
      && state.client.state === 'ready' && state.client.bootstrapGeneration === generation;
    recovery.promise = reconcileHandoff(recovery, current).catch((error) => {
      if (current()) showError('接管状态恢复失败，请点击播放重试。' + error.message);
    }).finally(() => {
      if (state.handoffRecovery !== recovery) return;
      state.handoffRecovery = null;
      updateHandoffUi();
      renderQueue();
    });
    return recovery.promise;
  }

  async function reconcileHandoff(recovery, current) {
    let record = state.handoffRecord;
    const original = record.original;
    await state.handoffPlayPending;
    if (!current()) return;
    const bindings = await state.client.fetchContextBindings();
    if (!current()) return;
    const own = bindings.filter((item) => item.clientId === clientId && item.deviceSessionId === deviceSessionId);
    if (own.length > 1) throw new Error('设备绑定不唯一');
    let context;
    let device;
    let boundId = own[0]?.playbackContextId;
    if (!boundId && !record.restoring && recovery.outcome !== 'closed') {
      // A missing local binding also occurs after an outgoing transfer. Only a
      // matching closed response or a known failed prepare allows restoration.
      try {
        const response = await state.client.refreshContext(record.borrowed);
        if (!current()) return;
        const actual = response.payload.playbackContext;
        if (actual?.playbackContextId !== record.borrowed || !actual.authorityClientId
          || !actual.authorityDeviceSessionId || !state.client.isCurrentContextSnapshot(actual)) {
          throw new Error('无法确认接管任务归属');
        }
        if (localAuthority(actual)) boundId = record.borrowed;
        else if (record.receiving && actual.epoch === record.receiving.epoch
          && actual.authorityClientId === record.receiving.clientId
          && actual.authorityDeviceSessionId === record.receiving.deviceSessionId) {
          if (recovery.outcome !== 'failed') throw new Error('交接结果仍未确认');
        } else if (transferredContext(actual, record.borrowed)) {
          releaseSource(record.borrowed, actual.authorityClientId);
          return;
        } else throw new Error('无法确认接管任务归属');
      } catch (error) {
        if (!current()) return;
        if (error.code !== 'context_closed' || error.payload?.playbackContextId !== record.borrowed) throw error;
      }
    }
    if (!boundId && original.released) {
      releaseSource(record.borrowed, null);
      return;
    }
    if (boundId) {
      const response = await state.client.subscribe(boundId);
      if (!current()) return;
      context = response.payload.playbackContext;
      if (boundId === record.borrowed && transferredContext(context, boundId)
        && (!record.receiving || context.epoch > record.receiving.epoch)) {
        releaseSource(boundId, context.authorityClientId);
        return;
      }
      device = response.payload.deviceStates?.find((item) => item.clientId === clientId
        && item.deviceSessionId === deviceSessionId && item.appliedControlVersion === context.controlVersion);
    } else {
      // Persist the intent first so a crash between ensure and feedback can be retried.
      record = { ...record, restoring: true };
      storeHandoff(record);
      const response = await state.client.request('playback.context.ensure', {
        deviceSessionId, queueSongIds: original.queueSongIds,
        state: original.state, positionMs: original.positionMs,
        ...(original.queueSongIds.length ? { currentIndex: original.currentIndex } : {}),
      });
      if (!current()) return;
      context = response.payload;
    }
    const id = context.playbackContextId;
    const valid = () => localAuthority(context) && state.client.isCurrentContextSnapshot(context)
      && state.client.cursor(id)?.controlVersion === context.controlVersion;
    if (!valid()) throw new Error('任务归属已更新');
    const rollback = record.rollback?.playbackContextId === id;
    const borrowed = id === record.borrowed || rollback;
    const saved = rollback ? record.rollback : original;
    const useSaved = sameQueue(saved, context) && ((saved.playbackContextId === id
      && saved.epoch === context.epoch && saved.queueRevision === context.queueRevision
      && saved.controlVersion === context.controlVersion)
      || (!borrowed && record.restoring && context.state === saved.state
        && context.positionMs === saved.positionMs && context.controlVersion === 1));
    const freshDevice = device && (!context.trackId || device.trackId === context.trackId)
      && ['playing', 'paused', 'stopped'].includes(device.state) && Number.isInteger(device.positionMs);
    const playback = useSaved ? saved : freshDevice ? device : context;
    const rate = useSaved ? saved.playbackRate : device?.playbackRate ?? 1;
    const preserve = !useSaved && id === record.borrowed && !audio.paused && !audio.ended
      && playback.state === 'playing' && playbackMediaMatches(context);
    await restoreLocalPlayback(recovery, current, valid, context, playback, rate, preserve);
    if (!current()) return;
    if (!await sendFeedback(id, null, true)) throw new Error('未确认恢复结果');
    if (!current()) return;
    storeHandoff(borrowed ? { original, borrowed: id, controlVersion: context.controlVersion } : null);
    if (state.releasedQueue) storeReleasedQueue(null);
    state.handoffNeedsRecovery = false;
    text('strict-handoff-state', borrowed ? 'completed' : 'no handoff');
    clearError();
  }

  async function restoreLocalPlayback(recovery, current, valid, context, playback, rate, preserve = false) {
    const id = context.playbackContextId;
    const index = context.currentIndex ?? 0;
    const track = context.queueSongIds[index];
    if (!preserve) audio.pause();
    if (track && playback.state !== 'stopped') await ensureMeta(context.queueSongIds, current);
    if (!current()) return;
    if (!valid()) throw new Error('恢复时任务已更新');
    if (state.contextId && state.contextId !== id) state.client.forgetSubscription(state.contextId);
    setContextId(id);
    state.client.rememberSubscription(id);
    state.appliedControlVersions.set(id, context.controlVersion);
    state.queue = context.queueSongIds.slice();
    state.index = index;
    if (!track || playback.state === 'stopped') {
      audio.removeAttribute('src');
      delete audio.dataset.trackId;
      audio.load();
      state.stoppedPositionMs = playback.positionMs;
      audio.playbackRate = rate;
    } else if (!preserve) {
      loadRequiredCurrent(playback.positionMs, true, current);
      audio.playbackRate = rate;
      if (audio.readyState < 2) await waitForPlayback(recovery, 8000, 'canplay');
      if (!current()) return;
      if (audio.seeking) await waitForPlayback(recovery, 8000, 'seeked');
      if (!current()) return;
      if (!valid() || !playbackMediaMatches(context) || audio.seeking
        || Math.abs(currentPositionMs() - playback.positionMs) > 1000) throw new Error('曲目或进度未恢复');
      if (playback.state === 'playing') await audio.play();
      if (!current()) return;
    }
    state.playbackState = playback.state;
    if (!valid() || audio.paused === (playback.state === 'playing') || audio.ended
      || (!preserve && audio.playbackRate !== rate)) throw new Error('播放状态未恢复');
  }

  function currentHandoff(prepared) {
    return state.pendingPrepare === prepared && !prepared.invalidated
      && state.client.state === 'ready' && state.client.socket?.connected
      && state.client.socket === prepared.socket
      && state.client.bootstrapGeneration === prepared.generation
      && state.client.connectionNonce === prepared.nonce
      && state.client.connectionEpoch === prepared.connectionEpoch
      && state.client.registration.clientId === clientId
      && state.client.registration.deviceSessionId === prepared.deviceSessionId;
  }

  function updateHandoffUi() {
    text('strict-clear-queue', state.handoffRecord?.borrowed === state.contextId ? '结束播放任务' : (window.i18nText?.('Clear','清空') || '清空'));
    for (const id of ['strict-play', 'strict-pause', 'strict-next', 'strict-prev',
      'strict-progress', 'strict-clear-queue', 'strict-follow-start', 'strict-reset-device']) {
      document.getElementById(id).disabled = handoffBusy() || followBusy();
    }
    updateCapabilityUi();
    if (!followBusy() && state.handoffNeedsRecovery && !state.handoffRecovery && state.client.state === 'ready') {
      document.getElementById('strict-play').disabled = false;
    }
  }

  function handoffReadyPayload(prepared, ready, errorCode) {
    if (prepared.deviceSessionId !== deviceSessionId
      || state.client.registration.deviceSessionId !== deviceSessionId) {
      throw new api.StrictProtocolError('playback.prepare target identity mismatch');
    }
    return {
      playbackContextId: prepared.playbackContextId, prepareId: prepared.prepareId,
      handoffId: prepared.handoffId, deviceSessionId, ready,
      ...(ready ? {} : { errorCode }),
    };
  }

  async function sendHandoffReady(prepared, ready, errorCode) {
    if (!currentHandoff(prepared)) return;
    if (prepared.readySent === ready) return;
    prepared.readySent = ready;
    log(`handoff_ready handoffId=${prepared.handoffId} ready=${ready} code=${errorCode || 'none'}`);
    return state.client.request('playback.ready', handoffReadyPayload(prepared, ready, errorCode));
  }

  async function waitForMirrorMedia(delivery, current) {
    // Firefox can fire seeked before decoded data is available at the new
    // position. A canplay event from before the seek isn't proof either.
    const deadline = state.client.monotonicNow() + 8000;
    while (current() && (audio.seeking || audio.readyState < 2)) {
      const remaining = deadline - state.client.monotonicNow();
      if (audio.error || remaining <= 0) throw new Error('media_load_failed');
      await waitForPlayback(delivery, remaining, audio.seeking ? 'seeked' : 'canplay');
    }
  }

  function waitForPlayback(prepared, delay, mediaEvent = null) {
    return new Promise((resolve, reject) => {
      const finish = (error) => {
        clearTimeout(timer);
        if (mediaEvent) {
          audio.removeEventListener(mediaEvent, onMedia);
          audio.removeEventListener('error', onError);
        }
        prepared.cleanups.delete(cancel);
        if (error) reject(error); else resolve();
      };
      const cancel = () => finish();
      const onMedia = () => {
        if (mediaEvent !== 'seeked' || !audio.seeking) finish();
      };
      const onError = () => finish(new Error('media_load_failed'));
      const timer = setTimeout(() => {
        if (mediaEvent === 'seeked') finish(new Error('seek_timeout'));
        else if (mediaEvent) onError();
        else finish();
      }, delay);
      prepared.cleanups.add(cancel);
      if (mediaEvent) {
        audio.addEventListener(mediaEvent, onMedia);
        audio.addEventListener('error', onError);
      }
    });
  }

  async function failHandoffCommit(prepared) {
    if (!currentHandoff(prepared)) return;
    clearPendingPrepare('commit_failed', true);
    log(`handoff_commit_failed handoffId=${prepared.handoffId}`, 'warning');
    const cancelled = await state.client.request('playback.handoff.cancel', {
      playbackContextId: prepared.playbackContextId, handoffId: prepared.handoffId,
      reason: 'commit_failed', errorCode: 'commit_failed',
      errorMessage: 'Target could not apply the prepared playback.',
    }).catch(() => log(`handoff_cleanup_unconfirmed handoffId=${prepared.handoffId}`, 'warning'));
    if (prepared.saved && state.handoffNeedsRecovery) recoverHandoff(cancelled ? 'failed' : 'unknown');
  }

  async function failHandoffPrepare(prepared, errorCode) {
    if (!currentHandoff(prepared)) return;
    const sent = sendHandoffReady(prepared, false, errorCode);
    clearPendingPrepare(errorCode, true);
    const rejected = await sent.catch(() => log(`handoff_ready_unconfirmed handoffId=${prepared.handoffId}`, 'warning'));
    if (prepared.saved && state.handoffNeedsRecovery) {
      const failed = ['failed', 'cancelled', 'timedOut'].includes(rejected?.payload?.status);
      recoverHandoff(failed ? 'failed' : 'unknown');
    }
  }

  function playbackMediaMatches(prepared) {
    const trackId = prepared.queueSongIds[prepared.currentIndex];
    const expectedUrl = state.trackMeta[trackId]?.streamUrl;
    return state.index === prepared.currentIndex
      && api.stableStringify(state.queue) === api.stableStringify(prepared.queueSongIds)
      && audio.dataset.trackId === trackId && audio.readyState >= 2
      && expectedUrl && audio.currentSrc === new URL(expectedUrl, window.location.href).href;
  }

  function handoffSourceMatches(prepared) {
    const context = state.client.cursor(prepared.playbackContextId);
    if (!context) return true;
    const expected = {
      epoch: prepared.sourceEpoch, version: prepared.sourceVersion,
      queueRevision: prepared.sourceQueueRevision, controlVersion: prepared.controlVersion,
      authorityClientId: prepared.sourceClientId,
    };
    return Object.entries(expected).every(([key, value]) => context[key] === undefined || context[key] === value);
  }

  async function handlePrepare(payload) {
    if (!state.client.capability('playbackPrepare') || !state.client.capability('effectiveAtPlayback')) return;
    handoffReadyPayload(payload, true);
    if (!Array.isArray(payload.queueSongIds) || !payload.queueSongIds.length
      || new Set(payload.queueSongIds).size !== payload.queueSongIds.length
      || !Number.isInteger(payload.currentIndex) || payload.currentIndex < 0
      || payload.currentIndex >= payload.queueSongIds.length
      || (payload.trackId && payload.trackId !== payload.queueSongIds[payload.currentIndex])
      || payload.sourceClientId !== payload.authorityClientId
      || !['controlVersion', 'sourceEpoch', 'sourceVersion', 'sourceQueueRevision'].every((key) => Number.isInteger(payload[key]) && payload[key] > 0)) {
      throw new api.StrictProtocolError('Invalid frozen Handoff prepare');
    }
    const key = `${payload.playbackContextId}\u0000${payload.handoffId}`;
    const fingerprint = api.stableStringify(payload);
    const previous = state.handoffPrepareFingerprints.get(key);
    if (previous) {
      if (previous !== fingerprint) throw new api.StrictProtocolError('Conflicting frozen Handoff prepare');
      return;
    }
    state.handoffPrepareFingerprints.set(key, fingerprint);
    if (state.handoffPrepareFingerprints.size > 200) {
      state.handoffPrepareFingerprints.delete(state.handoffPrepareFingerprints.keys().next().value);
    }
    const restore = state.client.handoffRestoreVersion === 1;
    if (state.handoffNeedsRecovery || state.handoffClosing || state.handoffRecovery
      || (restore && state.pendingPrepare) || (!restore && state.handoffRecord)) {
      await state.client.request('playback.ready', handoffReadyPayload(payload, false, 'restore_in_progress'));
      return;
    }
    if (state.pendingPrepare) clearPendingPrepare('replaced');
    const hasIdleStandby = Boolean(
      state.contextId
      && state.contextId !== payload.playbackContextId
      && state.queue.length === 0
      && state.playbackState === 'idle'
      && currentPositionMs() === 0
      && !audio.dataset.trackId
    );
    const prepared = {
      ...payload, queueSongIds: payload.queueSongIds.slice(), standbyContextId: hasIdleStandby ? state.contextId : null,
      socket: state.client.socket, nonce: state.client.connectionNonce,
      connectionEpoch: state.client.connectionEpoch, generation: state.client.bootstrapGeneration,
      cleanups: new Set(), readySent: null, phase: 'preparing',
    };
    state.pendingPrepare = prepared;
    updateHandoffUi();
    if (state.broadcastRestorePending) {
      await failHandoffPrepare(prepared, 'restore_in_progress');
      return;
    }
    if (
      followBusy()
      || state.activeBroadcastId
      || (
        state.contextId
        && state.contextId !== payload.playbackContextId
        && !hasIdleStandby
        && !restore
      )
    ) {
      await failHandoffPrepare(prepared, 'target_busy');
      return;
    }
    const canSchedule = state.userGestureSeen && document.visibilityState === 'visible';
    if (!canSchedule) {
      await failHandoffPrepare(prepared, state.userGestureSeen ? 'page_hidden' : 'autoplay_blocked');
      return;
    }
    if (!state.client.isClockSynchronized()) {
      await failHandoffPrepare(prepared, 'clock_unsynchronized');
      return;
    }
    try {
      const deadline = setTimeout(() => {
        failHandoffPrepare(prepared, 'media_load_failed');
      }, 8000);
      prepared.cleanups.add(() => clearTimeout(deadline));
      if (state.handoffPlayPending) await state.handoffPlayPending;
      if (!currentHandoff(prepared)) return;
      await ensureMeta(payload.queueSongIds, () => currentHandoff(prepared));
      if (!currentHandoff(prepared)) return;
      if (state.broadcastRestorePending) { await failHandoffPrepare(prepared, 'restore_in_progress'); return; }
      if (restore) {
        if (state.contextId) await state.client.refreshContext(state.contextId);
        if (!currentHandoff(prepared)) return;
        try {
          if (!saveHandoff(prepared)) { await failHandoffPrepare(prepared, 'target_busy'); return; }
        } catch (_error) {
          await failHandoffPrepare(prepared, 'restore_failed');
          return;
        }
      }
      prepared.ownsMedia = true;
      state.queue = payload.queueSongIds.slice();
      state.index = payload.currentIndex;
      const trackId = state.queue[state.index];
      if (!state.trackMeta[trackId]?.streamUrl) throw new Error('media_load_failed');
      audio.pause();
      audio.src = state.trackMeta[trackId].streamUrl;
      audio.dataset.trackId = trackId;
      if (!playbackMediaMatches(prepared)) await waitForPlayback(prepared, 8000, 'canplay');
      if (!currentHandoff(prepared)) return;
      if (!playbackMediaMatches(prepared)) throw new Error('media_load_failed');
      if (!state.client.isClockSynchronized()) {
        await failHandoffPrepare(prepared, 'clock_unsynchronized');
        return;
      }
      audio.currentTime = payload.positionMs / 1000;
      audio.playbackRate = payload.playbackRate;
      if (audio.playbackRate !== payload.playbackRate) throw new Error('media_load_failed');
      clearTimeout(deadline);
      prepared.phase = 'ready';
      renderQueue();
      await sendHandoffReady(prepared, true);
      if (currentHandoff(prepared) && prepared.phase === 'ready') text('strict-handoff-state', 'ready');
    } catch (error) {
      if (prepared.readySent === true) {
        if (prepared.saved) await failHandoffCommit(prepared);
        else if (currentHandoff(prepared)) clearPendingPrepare('ready unconfirmed');
      } else await failHandoffPrepare(prepared, 'media_load_failed');
    }
  }

  async function commitHandoff(payload) {
    const prepared = state.pendingPrepare;
    if (!prepared || !currentHandoff(prepared)
      || prepared.playbackContextId !== payload.playbackContextId
      || prepared.handoffId !== payload.handoffId) return;
    if (prepared.commit) {
      if (api.stableStringify(prepared.commit) !== api.stableStringify(payload)) await failHandoffCommit(prepared);
      return;
    }
    try {
      if (prepared.phase !== 'ready' || prepared.readySent !== true
        || prepared.sourceClientId !== payload.sourceClientId
        || payload.controlVersion !== prepared.controlVersion + 1
        || payload.playbackRate !== prepared.playbackRate
        || !Number.isFinite(payload.playbackRate) || payload.playbackRate < .5 || payload.playbackRate > 2
        || !['serverTimeMs', 'effectiveAtServerMs', 'positionMs'].every((key) => Number.isInteger(payload[key]) && payload[key] >= 0)
        || payload.effectiveAtServerMs - payload.serverTimeMs < 250
        || payload.serverTimeMs > state.client.serverNowMs() + 50
        || !state.client.isClockSynchronized() || !handoffSourceMatches(prepared)) throw new Error('invalid_commit');
      prepared.commit = { ...payload };
      prepared.phase = 'committing';
      const deadline = setTimeout(() => { failHandoffCommit(prepared); }, 5000);
      prepared.cleanups.add(() => clearTimeout(deadline));
      while (currentHandoff(prepared) && state.client.serverNowMs() < payload.effectiveAtServerMs) {
        await waitForPlayback(prepared, Math.ceil(payload.effectiveAtServerMs - state.client.serverNowMs()));
      }
      if (!currentHandoff(prepared)) return;
      if (state.broadcastRestorePending || document.visibilityState !== 'visible'
        || !state.userGestureSeen || !state.client.isClockSynchronized()
        || !playbackMediaMatches(prepared) || !handoffSourceMatches(prepared)) throw new Error('execution_unavailable');
      const lateMs = Math.max(0, state.client.serverNowMs() - payload.effectiveAtServerMs);
      const positionMs = payload.positionMs + Math.floor(lateMs * payload.playbackRate);
      if (lateMs > 1000 || (durationMs() > 0 && positionMs >= durationMs())) throw new Error('effective_at_missed');
      audio.currentTime = positionMs / 1000;
      audio.playbackRate = payload.playbackRate;
      // Keep a pending play isolated until it settles, even after cancellation.
      const playing = audio.play().finally(() => {
        if (!currentHandoff(prepared)) audio.pause();
      });
      state.handoffPlayPending = playing.catch(() => {});
      try { await playing; } finally { state.handoffPlayPending = null; updateHandoffUi(); }
      if (!currentHandoff(prepared)) return;
      // Firefox may resolve play() while the commanded seek is still in flight.
      if (audio.seeking) {
        const remaining = payload.effectiveAtServerMs + 1000 - state.client.serverNowMs();
        if (remaining <= 0) throw new Error('seek_timeout');
        await waitForPlayback(prepared, Math.ceil(remaining), 'seeked');
        if (!currentHandoff(prepared)) return;
      }
      const sampledPositionMs = currentPositionMs();
      const sampledAt = Math.round(state.client.serverNowMs());
      const actualRate = audio.playbackRate;
      const expectedPosition = payload.positionMs + Math.floor(Math.max(0, sampledAt - payload.effectiveAtServerMs) * actualRate);
      if (state.broadcastRestorePending || document.visibilityState !== 'visible'
        || !playbackMediaMatches(prepared) || !handoffSourceMatches(prepared) || audio.paused || audio.ended || audio.seeking
        || actualRate !== payload.playbackRate || !state.client.isClockSynchronized()
        || sampledAt < payload.effectiveAtServerMs || sampledAt - payload.effectiveAtServerMs > 1000
        || Math.abs(sampledPositionMs - Math.min(expectedPosition, durationMs() || Infinity)) > 1000
        || (durationMs() > 0 && sampledPositionMs >= durationMs())) throw new Error('invalid_actual_proof');
      prepared.proofSent = true;
      state.playbackState = 'playing';
      const clientSeq = state.client.nextClientSeq();
      log(`handoff_complete_proof handoffId=${payload.handoffId} deviceSessionId=${deviceSessionId} queueIndex=${state.index} trackId=${audio.dataset.trackId} positionMs=${sampledPositionMs} sampledAt=${sampledAt} rate=${actualRate} provisional=${payload.controlVersion} clientSeq=${clientSeq}`);
      if (window.__emoStrictV2Acceptance) window.__emoStrictV2Acceptance.handoffSamples.push({
        handoffId: payload.handoffId, effectiveAtServerMs: payload.effectiveAtServerMs,
        actualStartServerMs: sampledAt, absoluteErrorMs: Math.abs(sampledAt - payload.effectiveAtServerMs),
      });
      await state.client.request('playback.handoff.complete', {
        playbackContextId: payload.playbackContextId, handoffId: payload.handoffId, deviceSessionId,
        queueIndex: state.index, trackId: audio.dataset.trackId, state: 'playing',
        positionMs: sampledPositionMs, positionSampledAtServerMs: sampledAt, playbackRate: actualRate,
        appliedControlVersion: payload.controlVersion, clientSeq,
      });
      // Confirmation is applied only by onEvent's canonical identity checks.
    } catch (error) {
      if (currentHandoff(prepared)) {
        const internalReasons = ['invalid_commit', 'execution_unavailable', 'effective_at_missed', 'invalid_actual_proof',
          'media_load_failed', 'seek_timeout'];
        const mediaErrors = ['NotAllowedError', 'AbortError', 'NotSupportedError', 'InvalidStateError'];
        const reason = internalReasons.includes(error?.message) ? error.message
          : mediaErrors.includes(error?.name) ? error.name
          : prepared.proofSent ? 'complete_request_failed' : 'playback_failed';
        const cursor = state.client.cursor(prepared.playbackContextId);
        log('handoff_commit_diagnostic ' + JSON.stringify({
          reason, phase: prepared.phase, clockSynchronized: state.client.isClockSynchronized(),
          lateMs: Math.round(state.client.serverNowMs() - payload.effectiveAtServerMs),
          sourceMatches: handoffSourceMatches(prepared), mediaMatches: Boolean(playbackMediaMatches(prepared)),
          sourceVersion: prepared.sourceVersion, cachedVersion: cursor?.version,
          sourceControlVersion: prepared.controlVersion, cachedControlVersion: cursor?.controlVersion,
          visible: document.visibilityState === 'visible', userGestureSeen: state.userGestureSeen,
          restorePending: state.broadcastRestorePending, paused: audio.paused, ended: audio.ended,
          seeking: audio.seeking, readyState: audio.readyState, positionMs: currentPositionMs(),
          targetMs: payload.positionMs, durationMs: durationMs(), rate: audio.playbackRate,
        }), 'warning');
      }
      await failHandoffCommit(prepared);
    }
  }

  function confirmHandoff(prepared) {
    if (!currentHandoff(prepared) || !prepared.proofSent) return;
    for (const cleanup of prepared.cleanups) cleanup();
    state.pendingPrepare = null;
    state.appliedControlVersions.set(prepared.playbackContextId, prepared.commit.controlVersion);
    if (prepared.standbyContextId) state.client.forgetSubscription(prepared.standbyContextId);
    if (prepared.saved) {
      if (state.releasedQueue) storeReleasedQueue(null);
      try {
        storeHandoff({ original: state.handoffRecord.original, borrowed: prepared.playbackContextId,
          controlVersion: prepared.commit.controlVersion });
      } catch (_error) { log('接管记录将在重新连接时复核', 'warning'); }
    }
    setContextId(prepared.playbackContextId);
    state.client.rememberSubscription(prepared.playbackContextId);
    text('strict-handoff-state', 'completed');
    log(`handoff_completed handoffId=${prepared.handoffId}`);
    updateHandoffUi();
    renderQueue();
  }

  function saveBroadcastRecovery() {
    const key = handoffKey('broadcastRecovery');
    if (state.broadcastExecution) localStorage.setItem(key, JSON.stringify(state.broadcastExecution));
    else localStorage.removeItem(key);
    localStorage.removeItem('emosonic.webPlayer.broadcastRecovery.v2');
    persistedBroadcastRecovery = null;
  }

  function clearBroadcast() {
    state.broadcastExecution = null;
    state.broadcastClockRefresh = null;
    state.broadcastRestorePending = false;
    state.activeBroadcastId = null;
    state.broadcastContextId = null;
    text('strict-broadcast-state', 'no broadcast');
    saveBroadcastRecovery();
  }

  async function refreshBroadcastStatus() {
    const broadcastId = state.activeBroadcastId;
    const playbackContextId = state.broadcastContextId;
    if (!broadcastId || !playbackContextId) return;
    const cursor = state.broadcastCursor;
    const generation = state.client.bootstrapGeneration;
    const current = () => state.activeBroadcastId === broadcastId && state.broadcastCursor === cursor
      && state.client.bootstrapGeneration === generation && state.client.state === 'ready' && lock.acquired;
    try {
      const { payload } = await state.client.request('broadcast.status', { playbackContextId, broadcastId });
      if (!current()) return;
      if (payload.recovery) await applyBroadcast({ action: 'broadcast.restore', payload: payload.recovery });
      else if (payload.broadcast) await applyBroadcast({ action: 'broadcast.status', payload: payload.broadcast });
    } catch (error) {
      if (!current()) return;
      if (error.code !== 'not_found') throw error;
      if (state.broadcastExecution) {
        // Never use the visible mirror as input for a new local Context.
        const recovery = cursor || { cleanups: new Set() };
        await restoreBroadcast({}, recovery, current);
        if (!current()) return;
      }
      clearBroadcast();
    }
  }

  async function sendBroadcastFeedback(snapshot, terminal, failure = null) {
    const recovery = state.broadcastExecution;
    const revision = snapshot.broadcastRevision ?? snapshot.terminalBroadcastRevision;
    const payload = {
      playbackContextId: snapshot.playbackContextId,
      broadcastId: snapshot.broadcastId,
      deviceSessionId,
      deliveryId: snapshot.deliveryId,
      executionStatus: failure ? 'failed' : 'applied',
      clientSeq: state.client.nextClientSeq(),
    };
    if (failure) {
      payload.failedBroadcastRevision = revision;
      payload.lastAppliedBroadcastRevision = recovery.lastAppliedBroadcastRevision || 0;
      payload.errorCode = failure;
    } else {
      Object.assign(payload, {
        appliedBroadcastRevision: revision,
        queueIndex: snapshot.currentIndex ?? snapshot.queueIndex,
        trackId: snapshot.trackId,
        state: terminal ? 'stopped' : snapshot.state,
        positionMs: terminal ? snapshot.positionMs : currentPositionMs(),
        playbackRate: terminal ? snapshot.playbackRate : audio.playbackRate,
      });
      if (terminal) payload.restoreCompleted = true;
    }
    try {
      const response = await state.client.request('broadcast.feedback', payload, {
        allowBeforeReady: true,
        requireRegistration: true,
      });
      if (response.action !== 'broadcast.feedback') return false;
      if (!failure && !terminal && state.broadcastExecution === recovery
        && revision > (recovery.lastAppliedBroadcastRevision || 0)) {
        recovery.lastAppliedBroadcastRevision = revision;
        saveBroadcastRecovery();
      }
      return true;
    } catch (error) {
      if (error.code === 'client_sequence_conflict') showError(error.message);
      else log(error.message, 'error');
      return false;
    }
  }

  async function restoreBroadcast(snapshot, delivery, current) {
    audio.pause();
    state.playbackState = 'stopped';
    const recovery = state.broadcastExecution;
    await api.restoreBroadcastParticipantContext({
      snapshot, recovery, currentContextId: state.contextId,
      refreshContext: (id) => state.client.refreshContext(id),
      selectContext: (id) => { if (current()) setContextId(id); },
      clearContext(id) {
        if (!current()) return;
        state.client.forgetSubscription(id);
        if (state.contextId === id) setContextId(null);
        state.queue = [];
        state.index = 0;
        audio.removeAttribute('src');
        delete audio.dataset.trackId;
        audio.load();
      },
      async applyContext(context, devices) {
        if (!current()) return;
        const valid = () => localAuthority(context) && state.client.isCurrentContextSnapshot(context)
          && context.playbackContextId === state.contextId;
        if (!valid()) throw new Error('原任务已转交');
        const original = recovery.original;
        const matched = original?.playbackContextId === context.playbackContextId
          && original.epoch === context.epoch && original.queueRevision === context.queueRevision
          && original.controlVersion === context.controlVersion && sameQueue(original, context);
        const device = devices.find((item) => item.clientId === clientId
          && item.deviceSessionId === deviceSessionId && item.appliedControlVersion === context.controlVersion
          && item.trackId === context.trackId && Number.isInteger(item.positionMs) && item.state);
        const playback = matched ? original : device || context;
        await restoreLocalPlayback(delivery, current, valid, context, playback, playback.playbackRate ?? 1);
      },
    });
    if (current()) renderQueue();
  }

  async function applyBroadcast(message) {
    if (state.followingContextId) return;
    if (['broadcast.feedback', 'broadcast.feedback.rejected'].includes(message.action)) return;
    const snapshot = message.payload;
    if (!snapshot.broadcastId) return;
    if (message.action === 'broadcast.resync' && !state.broadcastClockRefresh) {
      // One rolling sample window per reconnect. Newer deliveries share the remaining budget.
      state.broadcastClockRefresh = { broadcastId: snapshot.broadcastId, remaining: 5 };
    }
    const executesAudio = typeof snapshot.deliveryId === 'string';
    if (executesAudio && state.client.state !== 'ready') {
      // Registration can replay a delivery before clock sampling and subscriptions finish.
      state.pendingBroadcast = message;
      return;
    }
    const terminal = message.action === 'broadcast.stop' || message.action === 'broadcast.restore'
      || snapshot.lifecycleState === 'stopped';
    if (!state.client.capability('supportsBroadcast') && !terminal) return;
    const revision = snapshot.broadcastRevision ?? snapshot.terminalBroadcastRevision;
    const previous = state.broadcastCursor;
    if (previous?.broadcastId === snapshot.broadcastId
      && (revision < previous.revision || (previous.terminal && !terminal))) return;
    if (!executesAudio) {
      if (state.broadcastExecution) return; // Status cannot supersede a participant delivery.
      state.activeBroadcastId = terminal ? null : snapshot.broadcastId;
      state.broadcastContextId = terminal ? null : snapshot.playbackContextId;
      text('strict-broadcast-state', terminal ? 'no broadcast' : `${snapshot.state} · ${snapshot.broadcastId}`);
      return;
    }
    if (state.broadcastExecution && state.broadcastExecution.broadcastId !== snapshot.broadcastId
      && (terminal || !previous?.terminal)) return;
    if (alreadyProcessed(message.action, snapshot)) return;
    if (previous) for (const cancel of previous.cleanups) cancel();
    // The same revision can be redelivered with a new deliveryId after reconnect.
    const delivery = { broadcastId: snapshot.broadcastId, revision, terminal, cleanups: new Set() };
    state.broadcastCursor = delivery;
    const generation = state.client.bootstrapGeneration;
    const current = () => state.broadcastCursor === delivery && state.activeBroadcastId === snapshot.broadcastId
      && lock.acquired
      && state.client.bootstrapGeneration === generation && state.client.state === 'ready';
    if (state.broadcastExecution?.broadcastId !== snapshot.broadcastId) {
      state.broadcastExecution = {
        broadcastId: snapshot.broadcastId,
        playbackContextId: snapshot.playbackContextId,
        suspendedPlaybackContextId: snapshot.suspendedPlaybackContextId || state.contextId,
        lastAppliedBroadcastRevision: snapshot.lastAppliedBroadcastRevision || 0,
        original: terminal ? null : localPlaybackSnapshot(),
      };
    }
    state.activeBroadcastId = snapshot.broadcastId;
    state.broadcastContextId = snapshot.playbackContextId;
    state.broadcastRestorePending = terminal;
    let failure = terminal ? 'restore_failed' : 'queue_apply_failed';
    try {
      saveBroadcastRecovery();
      if (terminal) {
        if (state.pendingPrepare) {
          const prepared = state.pendingPrepare;
          if (prepared.phase === 'committing') await failHandoffCommit(prepared);
          else await failHandoffPrepare(prepared, 'restore_in_progress');
          if (!current()) return;
        }
        await restoreBroadcast(snapshot, delivery, current);
        if (!current()) return;
        const confirmed = await sendBroadcastFeedback(snapshot, true);
        if (!confirmed || !current()) return;
        clearBroadcast();
        if (state.handoffRecord?.borrowed === state.contextId) state.handoffNeedsRecovery = false;
        updateHandoffUi();
        return;
      }

      const scheduled = Number.isInteger(snapshot.effectiveAtServerMs);
      if (scheduled) {
        const clock = state.broadcastClockRefresh;
        if (clock?.broadcastId === snapshot.broadcastId) {
          while (current() && clock.remaining > 0 && !state.client.isClockSynchronized()) {
            const budget = snapshot.effectiveAtServerMs + 1000 - state.client.serverNowMs();
            if (budget <= 0) break;
            clock.remaining -= 1;
            try {
              await state.client.request('system.ping', {}, { timeoutMs: Math.min(500, budget) });
            } catch (_error) {
              break; // The usual clock and lateness checks still decide this delivery.
            }
          }
          if (!current()) return;
          if (state.client.isClockSynchronized()) clock.remaining = 0;
        }
        while (current() && state.client.serverNowMs() < snapshot.effectiveAtServerMs) {
          await waitForPlayback(delivery, Math.ceil(snapshot.effectiveAtServerMs - state.client.serverNowMs()));
        }
        if (!current()) return;
      }
      text('strict-broadcast-state', `${snapshot.state} · ${snapshot.broadcastId}`);
      api.validateQueue(snapshot.queueSongIds, snapshot.currentIndex);
      if (snapshot.queueSongIds[snapshot.currentIndex] !== snapshot.trackId) throw new Error('群播曲目与队列不一致');
      failure = 'track_load_failed';
      await ensureMeta(snapshot.queueSongIds, current);
      if (!current()) return;
      const checkClock = () => {
        if (scheduled && !state.client.isClockSynchronized()) {
          failure = 'clock_unsynchronized';
          throw new Error('群播时钟未同步');
        }
        if (scheduled && state.client.serverNowMs() - snapshot.effectiveAtServerMs > 1000) {
          failure = 'effective_at_missed';
          throw new Error('已错过群播执行时间');
        }
      };
      checkClock();
      const playing = snapshot.state === 'playing';
      const elapsed = playing ? Math.max(0, state.client.serverNowMs() - snapshot.serverUpdatedAtMs) : 0;
      const position = snapshot.positionMs + Math.floor(elapsed * snapshot.playbackRate);
      state.queue = snapshot.queueSongIds.slice();
      state.index = snapshot.currentIndex;
      if (!playing) audio.pause();
      loadRequiredCurrent(position, true, current);
      await waitForMirrorMedia(delivery, current);
      if (!current()) return;
      checkClock();
      if (!playbackMediaMatches(snapshot) || audio.error) throw new Error('群播媒体未就绪');
      failure = 'rate_unsupported';
      audio.playbackRate = snapshot.playbackRate;
      if (audio.playbackRate !== snapshot.playbackRate) throw new Error('浏览器不支持群播倍速');
      failure = 'execution_failed';
      if (playing && audio.paused) {
        state.broadcastPlay = delivery;
        try {
          await audio.play();
          if (!current()) {
            if (state.playbackState !== 'playing') audio.pause();
            return;
          }
        } finally {
          if (state.broadcastPlay === delivery) state.broadcastPlay = null;
        }
      }
      checkClock();
      if (audio.paused === playing || audio.ended || audio.playbackRate !== snapshot.playbackRate
        || !playbackMediaMatches(snapshot)) throw new Error('未能应用群播状态');
      state.playbackState = snapshot.state;
      renderQueue();
      clearError();
      await sendBroadcastFeedback(snapshot, false);
    } catch (_error) {
      if (!current()) return;
      state.processedCommands.delete(api.stableStringify({ action: message.action, payload: snapshot }));
      if (state.broadcastExecution && audio.dataset.trackId === snapshot.trackId) audio.pause();
      showError(terminal ? '群播结束后未能恢复原任务' : '群播执行失败 · ' + failure);
      if (state.broadcastExecution?.lastAppliedBroadcastRevision >= revision) {
        // The failed shape requires lastApplied < failed. Never invent a lower revision.
        await refreshBroadcastStatus();
      } else if (state.broadcastExecution) await sendBroadcastFeedback(snapshot, terminal, failure);
    }
  }

  function onEvent(message) {
    const action = message.action;
    if (action === 'device.list') {
      state.devices = message.payload.devices;
      state.devicesKnown = true;
      refreshBindings().catch((error) => showError(error.message));
    } else if (action === 'playback.context.bindings.changed' && localAuthority(message.payload)) {
      checkSourceBinding().catch((error) => showError(error.message));
    } else if (action === 'playback.update') {
      followProgress(message.payload);
    } else if (action === 'playback.context.status') {
      const context = message.payload.playbackContext;
      if (state.handoffNeedsRecovery || state.handoffRecovery || state.handoffClosing) return;
      if (message.requestId && state.checkingBinding?.id === context.playbackContextId) return;
      const prepared = state.pendingPrepare;
      if (prepared && context.playbackContextId === prepared.playbackContextId) {
        if (prepared.proofSent && context.authorityClientId === clientId
          && context.authorityDeviceSessionId === deviceSessionId
          && context.epoch === prepared.sourceEpoch + 1
          && context.version === prepared.sourceVersion + 1
          && context.queueRevision === prepared.sourceQueueRevision
          && context.controlVersion === prepared.commit.controlVersion) {
          confirmHandoff(prepared);
          return;
        } else {
          if (!handoffSourceMatches(prepared)
            || context.authorityDeviceSessionId !== prepared.authorityDeviceSessionId) clearPendingPrepare('source changed');
          return;
        }
      }
      if (context.playbackContextId === state.followingContextId) applyFollowStatus(context, message.payload.deviceStates).catch((error) => showError(error.message));
      else if (
        !state.followingContextId
        && !state.activeBroadcastId
        && context.playbackContextId === state.contextId
        && (!context.authorityClientId || localAuthority(context))
        && !(state.handoffRecord?.borrowed === state.contextId && context.state === 'playing'
          && !audio.paused && playbackMediaMatches(context)
          && state.appliedControlVersions.get(state.contextId) === context.controlVersion)
        && (!message.requestId || !keepLocalMediaDuringHandshake(context))
      ) applyContext(context, message.payload.deviceStates).catch((error) => showError(error.message));
    } else if (
      action === 'queue.context.sync'
      && !state.followingContextId
      && !state.activeBroadcastId
      && message.payload.playbackContextId === state.contextId
    ) {
      applyContext(message.payload).catch((error) => showError(error.message));
    } else if (['device.setVolume', 'player.play', 'player.pause', 'player.seek', 'player.next', 'player.prev', 'queue.playItem'].includes(action)) {
      applyControl(message).catch((error) => showError(error.message));
    } else if (
      action === 'device.volume.update'
      && message.payload.sourceClientId === clientId
    ) {
      document.getElementById('strict-volume').value = String(message.payload.volume);
    } else if (action === 'playback.prepare') {
      handlePrepare(message.payload).catch((error) => showError(error.message));
    } else if (action === 'playback.context.prepare') {
      handleContextPrepare(message.payload).catch((error) => showError(error.message));
    } else if (action === 'playback.control.settled') {
      if (message.payload.playbackContextId !== state.contextId
        && message.payload.playbackContextId !== state.followingContextId) return;
      const leaseKey = `${message.payload.playbackContextId}\u0000${message.payload.commandControlVersion}`;
      state.controlLeases.delete(leaseKey);
      showError(`远程操作未完成：${message.payload.errorCode}`);
      state.client.refreshContext(message.payload.playbackContextId)
        .then((response) => applyContext(
          response.payload.playbackContext,
          response.payload.deviceStates,
        ))
        .catch((error) => showError(error.message));
    } else if (action === 'playback.handoff.release') {
      if (message.payload.instruction === 'pause') handleSourceRelease(message.payload);
    } else if (action === 'playback.handoff.status') {
      const prepared = state.pendingPrepare;
      const status = message.payload;
      if (status.status === 'completed' && status.sourceClientId === clientId) {
        handleSourceRelease(status);
      } else if (prepared && prepared.handoffId === status.handoffId
        && prepared.playbackContextId === status.playbackContextId) {
        if (status.status === 'completed') {
          if (status.newAuthorityClientId === clientId
            && status.newAuthorityDeviceSessionId === deviceSessionId
            && status.controlVersion === prepared.commit?.controlVersion) confirmHandoff(prepared);
        } else if (['failed', 'cancelled', 'timedOut'].includes(status.status)) {
          clearPendingPrepare(status.status);
        } else text('strict-handoff-state', status.status);
      }
    } else if (action === 'playback.handoff.cancel') {
      if (state.pendingPrepare?.handoffId === message.payload.handoffId
        && state.pendingPrepare.playbackContextId === message.payload.playbackContextId) clearPendingPrepare(message.payload.reason);
    } else if (action === 'playback.context.closed') {
      if (state.followingContextId && message.payload.playbackContextId === state.contextId) {
        stopFollow('original closed').catch((error) => showError(error.message));
        return;
      }
      if (state.pendingPrepare?.playbackContextId === message.payload.playbackContextId) clearPendingPrepare('context closed');
      state.client.forgetSubscription(message.payload.playbackContextId);
      if (state.pendingPrepare?.standbyContextId === message.payload.playbackContextId) return;
      if (message.payload.playbackContextId === state.contextId && state.handoffRecord?.borrowed === state.contextId) {
        if (state.handoffClosing === 'reset') return;
        finishBorrowed(state.contextId);
        return;
      }
      if (message.payload.playbackContextId === state.contextId) setContextId(null);
      if (message.payload.playbackContextId === state.followingContextId) {
        stopFollow('source closed').catch((error) => showError(error.message));
      }
    } else if (action.startsWith('broadcast.')) {
      applyBroadcast(message).catch((error) => showError(error.message));
    } else if (action === 'system.error') {
      showError(`${message.payload.code}: ${message.payload.message}`);
    }
  }

  function revokePlayer() {
    state.restored = null;
    state.client?.disconnect();
    audio.pause();
    audio.removeAttribute('src');
    delete audio.dataset.trackId;
    audio.load();
    root.inert = true;
    window.dispatchEvent?.(new Event('emosonic:owner'));
  }

  function ownerReady() {
    return lock.acquired && state.client?.state === 'ready'
      && state.restored === state.client.bootstrapGeneration
      && state.client.userName === bootstrap.userName && state.followLeaseKnown;
  }

  function captureTarget() {
    const id = state.contextId;
    const cursor = id && state.client?.cursor(id);
    return {id, generation:state.client?.bootstrapGeneration, epoch:cursor?.epoch,
      queue:cursor?.queueRevision, control:cursor?.controlVersion, index:state.index};
  }

  function currentTarget(guard) {
    const now = captureTarget();
    return ownerReady() && !followBusy() && !handoffBusy() && !state.controlLeases.size
      && !state.pendingBroadcast && !state.activeBroadcastId && !state.broadcastExecution
      && (!now.id || localAuthority(state.client.cursor(now.id)))
      && Object.keys(guard).every(k => now[k] === guard[k]);
  }

  async function commitQueue(ids, index, restart, autoplay, guard) {
    if (!currentTarget(guard)) throw new Error(i18nText('Player changed or busy.','播放设备已变化或正在协同。'));
    if (!ids.length) {
      try { await closeContext(); }
      catch (error) {
        if (guard.id && currentTarget(guard)) await restoreContext();
        throw error;
      }
      return {queued:true};
    }
    api.validateQueue(ids,index);
    if (!guard.id) {
      await ensureContext();
      if (!ownerReady() || guard.generation !== state.client.bootstrapGeneration || state.queue.length) {
        throw new Error(i18nText('Check the current queue.','请核对当前队列。'));
      }
      guard = captureTarget();
    }
    const proposed = {queueSongIds:ids, currentIndex:index, restart, guard};
    state.editing = guard;
    updateCapabilityUi();
    try {
      const result = await syncAuthorityQueue(false, proposed);
      const context = result?.payload?.playbackContext || state.client.cursor(guard.id);
      if (!ownerReady() || guard.generation !== state.client.bootstrapGeneration
        || state.contextId !== guard.id || !localAuthority(context) || guard.epoch !== context.epoch
        || !sameQueue(proposed,context) || !state.client.isCurrentContextSnapshot(context)
        || followBusy() || handoffBusy() || state.activeBroadcastId || state.controlLeases.size) {
        throw new Error('Authority changed');
      }
      state.queue = ids;
      state.index = index;
      state.appliedControlVersions.set(guard.id, context.controlVersion);
      renderQueue();
      if (!restart) return {queued:true};
      state.userGestureSeen = true;
      const played = await playIndex(index,0,autoplay,false);
      if (!played) showError(i18nText('Queued. Press Play to continue.','已入队，点击播放。'));
      return {blocked:!played,queued:!autoplay};
    } catch (error) {
      state.editing = null;
      log(error.message,'error');
      if (state.contextId === guard.id && ownerReady()) {
        try { await restoreContext(); } catch (refreshError) { log(refreshError.message,'error'); }
      }
      throw new Error(i18nText('Queue not confirmed. Check the original player.','队列结果待核对，请查看原播放器。'));
    } finally { state.editing = null; updateCapabilityUi(); }
  }

  function submitTracks(tracks, append, guard = captureTarget(), selected = 0) {
    return runQueueMutation(() => {
      if (!currentTarget(guard)) throw new Error(i18nText('Cannot play this selection.','当前选择不可播放。'));
      window.emoMusic.validateTracks(tracks);
      if (!tracks[selected]) throw new Error(i18nText('Cannot play this selection.','当前选择不可播放。'));
      const ids = Array.from(new Set([...(append ? state.queue : []), ...tracks.map(t => t.id)]));
      if (ids.length > 1000) throw new Error(i18nText('Queue limited to 1000 tracks.','队列上限为 1000 首。'));
      if (append && ids.length === state.queue.length) throw new Error(i18nText('Already queued.','已在播放队列中。'));
      tracks.forEach(t => state.trackMeta[t.id] = t);
      const index = append && state.queue.length ? state.index : ids.indexOf(tracks[selected].id);
      return commitQueue(ids,index,!append || !state.queue.length,!append,guard);
    });
  }

  function editQueue(position, action) {
    const guard = captureTarget();
    runQueueMutation(() => {
      const ids = state.queue.slice(), current = ids[state.index];
      if (!ids[position]) throw new Error('Invalid queue position');
      const removed = action === 'remove' && position === state.index;
      if (action === 'remove') ids.splice(position,1);
      else {
        const dest = position + (action === 'up' ? -1 : 1);
        if (!ids[dest]) throw new Error('Invalid queue position');
        [ids[position],ids[dest]] = [ids[dest],ids[position]];
      }
      return commitQueue(ids,removed ? Math.min(position,ids.length-1) : ids.indexOf(current),
        removed,!audio.paused,guard);
    }).catch(error => showError(error.message));
  }

  window.emoPlayer = {
    orderedReplacement: () => currentTarget(captureTarget()) && state.contextId
      ? {clientId,deviceSessionId,contextId:state.contextId} : null,
    ready:ownerReady, current:currentTarget, capture:captureTarget, commit:submitTracks,
    revoke:revokePlayer, render:renderQueue,
    append:tracks => submitTracks(tracks,true).catch(error => showError(error.message)),
  };

  async function resetDevice() {
    if (state.activeBroadcastId) throw new Error('请先退出活动 Broadcast 再重置设备');
    if (handoffBusy()) throw new Error('Handoff 准备期间不能重置设备');
    if (state.followingContextId) await stopFollow('device reset');
    if (state.contextId) {
      if (!state.client || state.client.state !== 'ready') {
        throw new Error('必须先重新连接，关闭活动 Context 后才能重置设备');
      }
      try {
        await closeContext(true);
      } catch (error) {
        if (!['not_found', 'context_closed'].includes(error.code)) throw error;
        setContextId(null);
      }
    }
    if (state.handoffRecord) storeHandoff(null);
    if (state.releasedQueue) storeReleasedQueue(null);
    ['emosonic.webPlayer.clientId.v2', 'emosonic.webPlayer.deviceSessionId.v2', 'emosonic.webPlayer.playbackContextId.v2'].forEach((key) => localStorage.removeItem(key));
    lock.release();
    if (state.client) state.client.disconnect();
    location.reload();
  }

  function runQueueMutation(operation) {
    if (followBusy()) return Promise.reject(new Error('请先停止跟播'));
    if (handoffBusy()) return Promise.reject(new Error('Handoff in progress'));
    const execute = () => {
      if (!lock.acquired || followBusy()) throw new Error('Player unavailable');
      if (handoffBusy()) throw new Error('Handoff in progress');
      return operation();
    };
    const pending = state.queueMutation.then(execute, execute);
    state.queueMutation = pending.catch(() => {});
    return pending;
  }

  let searchSequence = 0;
  async function search() {
    const sequence = ++searchSequence;
    const query = document.getElementById('strict-search').value.trim();
    const response = await fetch(`${root.dataset.searchUrl}?q=${encodeURIComponent(query)}&limit=30`, { credentials: 'same-origin' });
    if (!response.ok) throw new Error(`搜索失败 (${response.status})`);
    const payload = await response.json();
    if (sequence !== searchSequence || query !== document.getElementById('strict-search').value.trim()) return;
    const list = document.getElementById('strict-search-results');
    list.innerHTML = '';
    payload.tracks.forEach((track) => {
      const item = document.createElement('li');
      item.append(document.createTextNode(track.label));
      const add = document.createElement('button');
      add.disabled = followBusy();
      add.className = 'btn btn-sm btn-outline-dark';
      add.textContent = i18nText('Enqueue','加入');
      add.addEventListener('click', () => {
        window.emoPlayer.append([track]);
      });
      item.append(add);
      list.append(item);
    });
  }

  function bindUi() {
    document.getElementById('strict-retry-connection').addEventListener('click', () => {
      if (lock.acquired && state.client?.canRetryConnection) {
        clearError();
        try { state.client.retryConnection(); } catch (error) { showError(error.message); }
      }
    });
    text('strict-client-id', clientId);
    text('strict-device-id', deviceSessionId);
    text('strict-context-id', state.contextId || '-');
    document.getElementById('strict-search-button').addEventListener('click', () => search().catch((error) => showError(error.message)));
    document.getElementById('strict-search').addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.isComposing) search().catch((error) => showError(error.message));
    });
    document.getElementById('strict-play').addEventListener('click', () => {
      if (followBusy()) return;
      state.userGestureSeen = true;
      if (state.handoffNeedsRecovery) { recoverHandoff(); return; }
      if (handoffBusy()) return;
      const currentTrackId = state.queue[state.index];
      if (!currentTrackId) {
        showError('media_unavailable: missing track');
        return;
      }
      const positionMs = audio.dataset.trackId === currentTrackId ? currentPositionMs()
        : state.releasedQueue?.positionMs ?? (state.playbackState === 'stopped' ? state.stoppedPositionMs : 0);
      runQueueMutation(() => playIndex(state.index, positionMs, true, false))
        .catch((error) => showError(error.message));
    });
    document.getElementById('strict-pause').addEventListener('click', () => { if (followBusy() || handoffBusy()) return; audio.pause(); state.playbackState = 'paused'; reportFeedback(); });
    document.getElementById('strict-next').addEventListener('click', () => {
      if (handoffBusy()) return;
      state.userGestureSeen = true;
      playIndex((state.index + 1) % state.queue.length, 0, true).catch((error) => showError(error.message));
    });
    document.getElementById('strict-prev').addEventListener('click', () => {
      if (handoffBusy()) return;
      state.userGestureSeen = true;
      playIndex((state.index - 1 + state.queue.length) % state.queue.length, 0, true).catch((error) => showError(error.message));
    });
    document.getElementById('strict-volume').addEventListener('input', (event) => {
      audio.volume = Number(event.target.value) / 100;
    });
    document.getElementById('strict-volume').addEventListener('change', () => {
      reportDeviceVolume();
      if (activeFeedbackContextId()) reportFeedback();
    });
    const progress = document.getElementById('strict-progress');
    progress.addEventListener('input', () => state.seeking = true);
    progress.addEventListener('pointercancel', () => state.seeking = false);
    progress.addEventListener('blur', () => state.seeking = false);
    progress.addEventListener('change', (event) => {
      state.seeking = false;
      if (followBusy() || handoffBusy()) return;
      const target = (Number(event.target.value) / 1000) * durationMs();
      try { audio.currentTime = target / 1000; } catch (error) { /* ignored */ }
      reportFeedback();
    });
    document.getElementById('strict-clear-queue').addEventListener('click', () => {
      if (state.handoffRecord?.borrowed && state.handoffRecord.borrowed === state.contextId) {
        runQueueMutation(closeContext).catch(error => showError(error.message));
        return;
      }
      const guard = captureTarget();
      runQueueMutation(() => commitQueue([],0,false,false,guard)).catch((error) => showError(error.message));
    });
    document.getElementById('strict-follow-start').addEventListener('click', () => {
      state.userGestureSeen = true;
      startFollow().catch((error) => showError(error.message));
    });
    document.getElementById('strict-follow-stop').addEventListener('click', () => stopFollow('user').catch((error) => showError(error.message)));
    document.getElementById('strict-follow-refresh').addEventListener('click', () => {
      state.client.request('device.list', {})
        .then(refreshBindings)
        .catch((error) => showError(error.message));
    });
    document.getElementById('strict-reset-device').addEventListener('click', () => {
      if (window.confirm && !window.confirm(i18nText('Reset this player and stop playback?', '重置此播放器并停止播放？'))) return;
      runQueueMutation(resetDevice).catch((error) => showError(error.message));
    });
    audio.volume = .7;
    audio.addEventListener('play', () => {
      if (!lock.acquired) { audio.pause(); return; }
      if (followBusy() || state.followPlay) return;
      if (!handoffBusy() && !state.broadcastExecution && !state.broadcastPlay) {
        state.playbackState = 'playing';
        reportFeedback();
      }
    });
    audio.addEventListener('pause', () => {
      if (followBusy() || state.followPlay) return;
      if (!handoffBusy() && !state.broadcastExecution && !state.broadcastPlay
        && !audio.ended && audio.paused && audio.dataset.trackId) {
        state.playbackState = 'paused';
        reportFeedback();
      }
    });
    audio.addEventListener('ended', () => {
      if (followBusy()) return;
      if (!audio.ended || audio.error) return;
      if (state.pendingPrepare) {
        if (!state.pendingPrepare.ownsMedia || !playbackMediaMatches(state.pendingPrepare)) return;
        if (state.pendingPrepare.phase === 'committing') failHandoffCommit(state.pendingPrepare);
        else failHandoffPrepare(state.pendingPrepare, 'media_load_failed');
        return;
      }
      if (handoffBusy() || state.broadcastExecution || (state.releasedQueue && !state.contextId)) return;
      if (state.handoffRecord?.borrowed === state.contextId && !state.followingContextId && !state.activeBroadcastId) {
        const id = state.contextId;
        const cursor = state.client.cursor(id);
        if (state.playbackState !== 'playing' || !localAuthority(cursor) || !playbackMediaMatches(cursor)
          || state.controlLeases.size || cursor.controlVersion !== state.appliedControlVersions.get(id)) return;
        if (state.index === state.queue.length - 1) {
          closeContext().catch((error) => showError('结束接管失败，请点击结束播放任务重试。' + error.message));
          return;
        }
      }
      playIndex((state.index + 1) % state.queue.length, 0, true).catch((error) => showError(error.message));
    });
    audio.addEventListener('timeupdate', () => {
      if (state.seeking) return;
      const total = durationMs();
      document.getElementById('strict-progress').value = total ? Math.floor(currentPositionMs() / total * 1000) : 0;
      text('strict-position', `${formatMs(currentPositionMs())} / ${formatMs(total)}`);
    });
  }

  async function start() {
    bindUi();
    renderQueue();
    const acquired = await lock.acquire();
    if (!acquired) {
      document.getElementById('strict-owner-warning').classList.remove('d-none');
      text('strict-connection-state', 'secondary tab');
      return;
    }
    window.addEventListener('pagehide', () => { revokePlayer(); lock.release(); });
    window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
    state.client = new api.StrictV2Client({
      ioFactory: window.io,
      socketUrl: window.location.origin + '/emo',
      socketPath: '/emo/ws',
      authPasswordUrl: bootstrap.authPasswordUrl,
      contextBindingsUrl: bootstrap.contextBindingsUrl,
      csrfToken: bootstrap.csrfToken,
      registration: {
        clientId,
        deviceSessionId,
        deviceName: 'Web Player',
        alias: '网页播放器',
        roles: ['player'],
        capabilities,
        ...(supportsHandoffRestore() ? { handoffRestoreVersion: 1 } : {}),
      },
      onState(connectionState, detail) {
        document.getElementById('strict-retry-connection').hidden = !lock.acquired || !state.client.canRetryConnection;
        const unavailable = document.getElementById('strict-core-unavailable');
        if (unavailable && connectionState === 'ready') unavailable.hidden = true;
        text('strict-connection-state', connectionState);
        renderConnection(connectionState);
        if (connectionState !== 'ready') {
          state.restored = null;
          window.dispatchEvent?.(new Event('emosonic:owner'));
        }
        if (connectionState === 'connected') {
          state.localMediaHandshakeGeneration = audio.getAttribute('src')
            ? state.client.bootstrapGeneration : null;
        }
        if (['disconnected', 'offline', 'protocol_error'].includes(connectionState)) {
          state.devicesKnown = false;
          state.pendingBroadcast = null;
          state.broadcastClockRefresh = null;
          if (state.broadcastCursor) for (const cancel of state.broadcastCursor.cleanups) cancel();
          state.broadcastCursor = null;
          state.checkingBinding = null;
          if (state.handoffRecovery) {
            for (const cleanup of state.handoffRecovery.cleanups) cleanup();
            state.handoffRecovery = null;
          }
          if (state.handoffRecord) state.handoffNeedsRecovery = true;
          state.followLeaseKnown = false;
          suspendTransientFollow('connection lost');
          state.followStop = null;
          clearPendingPrepare('connection lost');
          state.processedCommands.clear();
          state.handoffPrepareFingerprints.clear();
          if (state.broadcastExecution) {
            audio.pause();
            state.playbackState = 'paused';
          }
        }
        if (connectionState === 'registered' && detail) {
          const follow = JSON.parse(localStorage.getItem(handoffKey('follow')) || 'null');
          state.followRecord = follow;
          state.followingContextId = follow?.sourcePlaybackContextId || null;
          state.followLeasePhase = follow ? 'recovery' : null;
          const stored = localStorage.getItem(handoffKey('broadcastRecovery'));
          const recovery = stored ? JSON.parse(stored) : persistedBroadcastRecovery;
          if (state.broadcastExecution || recovery) {
            state.broadcastExecution = recovery;
            state.broadcastRestorePending = Boolean(recovery);
            state.activeBroadcastId = recovery?.broadcastId || null;
            state.broadcastContextId = recovery?.playbackContextId || null;
          }
          state.handoffRecord = JSON.parse(localStorage.getItem(handoffKey()) || 'null');
          if (state.releasedQueueAccount !== state.client.userName) {
            if (state.releasedQueue && !state.contextId) {
              state.queue = [];
              state.trackMeta = {};
              state.index = 0;
              audio.removeAttribute('src');
              delete audio.dataset.trackId;
              audio.load();
              renderQueue();
            }
            state.releasedQueue = JSON.parse(localStorage.getItem(handoffKey('releasedQueue')) || 'null');
            state.releasedQueueAccount = state.releasedQueue ? state.client.userName : null;
          }
          state.handoffNeedsRecovery = Boolean(state.handoffRecord);
          updateHandoffUi();
          const metadata = detail.metadata;
          text('strict-protocol', metadata.protocolVersion);
          text('strict-schema', metadata.schemaHash);
          text('strict-build', metadata.serverBuildCommit);
          text('strict-capabilities', JSON.stringify(detail.negotiatedCapabilities));
        }
        if (connectionState === 'ready' && state.pendingBroadcast) {
          const pending = state.pendingBroadcast;
          state.pendingBroadcast = null;
          onEvent(pending);
        }
        updateCapabilityUi();
      },
      onEvent,
      onDebug(summary) { log(JSON.stringify(summary), 'debug'); },
      onReady() {
        const generation = state.client.bootstrapGeneration;
        restoreFollowLease()
          .catch((error) => {
            state.followLeaseKnown = false;
            updateCapabilityUi();
            showError(error.message);
            return null;
          })
          .then(async (follow) => {
            if (state.client.bootstrapGeneration !== generation || state.broadcastExecution
              || state.followingContextId || follow?.restored) return;
            if (state.handoffRecord) return recoverHandoff();
            if (state.releasedQueue && !state.contextId && !state.followingContextId && !state.activeBroadcastId) {
              const bindings = await state.client.fetchContextBindings();
              if (state.client.bootstrapGeneration !== generation || state.contextId || handoffBusy()) return;
              const own = bindings.find((item) => item.clientId === clientId && item.deviceSessionId === deviceSessionId);
              if (!own) return showReleasedQueue();
              setContextId(own.playbackContextId);
              state.localMediaHandshakeGeneration = null;
              storeReleasedQueue(null);
            }
            if (await restoreContext() === false) return;
            if (state.client.bootstrapGeneration === generation && !state.releasedQueue) await ensureContext();
          })
          .finally(() => {
            if (state.localMediaHandshakeGeneration === generation) state.localMediaHandshakeGeneration = null;
          })
          .then(refreshBindings)
          .then(reportDeviceVolume)
          .then(refreshBroadcastStatus)
          .then(() => {
            if (generation !== state.client.bootstrapGeneration || !lock.acquired) return;
            state.restored = generation;
            if (ownerReady() && document.getElementById('strict-player-error').dataset.disconnected) clearError();
            renderQueue();
            window.dispatchEvent?.(new Event('emosonic:owner'));
          })
          .catch((error) => showError(error.message));
      },
      onBootstrapError(error) { showError(`strict-v2 bootstrap failed: ${error.message}`); },
      onProtocolError(error) { showError(`protocol error: ${error.message}`); },
    });
    if (bootstrap.acceptanceMode) {
      window.__emoStrictV2Acceptance = {
        clientId,
        deviceSessionId,
        handoffSamples: [],
        async refreshClock() {
          await state.client.request('system.ping', {});
          return state.client.isClockSynchronized();
        },
        snapshot() {
          return {
            connectionState: state.client.state,
            contextId: state.contextId,
            followingContextId: state.followingContextId,
            followLeasePhase: state.followLeasePhase,
            followLeaseKnown: state.followLeaseKnown,
            activeBroadcastId: state.activeBroadcastId,
            playbackState: state.playbackState,
            userGestureSeen: state.userGestureSeen,
            pendingPrepareId: state.pendingPrepare?.prepareId || null,
            pendingPrepareHandoffId: state.pendingPrepare?.handoffId || null,
          };
        },
        forceProtocolError(message = 'acceptance injected protocol failure') {
          state.client._protocolError(new api.StrictProtocolError(message));
        },
        disconnectTransport() {
          state.client.disconnect();
        },
        reconnectTransport() {
          state.client.connect();
        },
      };
    }
    state.client.connect();
    updateCapabilityUi();
    setInterval(() => {
      if (state.client.state === 'ready') refreshBindings().catch(() => {});
    }, 10000);
    setInterval(reportProgress, 1000);
  }

  start().catch((error) => showError(error.message));
})();
