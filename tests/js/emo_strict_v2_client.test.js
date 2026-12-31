'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const {
  ACTION_TYPES,
  PlayerOwnerLock,
  StrictProtocolError,
  StrictV2Client,
  containsForbiddenSessionField,
  restoreBroadcastParticipantContext,
  stableStringify,
  validateQueue,
} = require('../../supysonic/static/js/emo_strict_v2_client.js');

const WEB_FIXTURES = JSON.parse(fs.readFileSync(
  path.join(__dirname, '..', 'fixtures', 'emo_web_strict_v2', 'requests.json'),
  'utf8',
));

const PLAYER_CAPABILITIES = {
  playbackContextV2: true,
  playbackPrepare: false,
  effectiveAtPlayback: false,
  canPlay: true,
  canPause: true,
  canSeek: true,
  canSetVolume: true,
  supportsFollow: false,
  supportsBroadcast: false,
  remoteVolumeControl: false,
};
const HANDOFF_CAPABILITIES = {
  ...PLAYER_CAPABILITIES,
  playbackPrepare: true,
  effectiveAtPlayback: true,
};
const REMOTE_VOLUME_CAPABILITIES = {
  ...PLAYER_CAPABILITIES,
  remoteVolumeControl: true,
};
const SCHEMA_HASH = 'a'.repeat(64);
const BUILD_COMMIT = 'b'.repeat(40);

class FakeSocket {
  constructor() {
    this.handlers = new Map();
    this.sent = [];
    this.connected = false;
    this.disconnectCount = 0;
  }

  on(name, handler) {
    if (!this.handlers.has(name)) this.handlers.set(name, []);
    this.handlers.get(name).push(handler);
  }

  trigger(name, value) {
    for (const handler of this.handlers.get(name) || []) handler(value);
  }

  connect() {
    this.connected = true;
    this.trigger('connect');
  }

  disconnect() {
    const wasConnected = this.connected;
    this.connected = false;
    this.disconnectCount += 1;
    if (wasConnected) this.trigger('disconnect', 'client disconnect');
  }

  emit(name, value) {
    assert.equal(name, 'message');
    this.sent.push(JSON.parse(JSON.stringify(value)));
  }
}

function readyClient(options = {}) {
  const socket = new FakeSocket();
  socket.connected = true;
  const client = new StrictV2Client({
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
    },
    ...options,
  });
  client.socket = socket;
  client.state = 'ready';
  client.connectionNonce = 'nonce-1';
  client.connectionEpoch = 1;
  return { client, socket };
}

test('effective-at clock uses current physical ping RTT and bounded fresh samples', async (t) => {
  let now = 1000;
  const { client, socket } = readyClient({ monotonicNow: () => now });
  t.after(() => client._onDisconnect('test'));
  async function ping(rtt = 20, drift = 0) {
    const midpoint = now + rtt / 2;
    const promise = client.request('system.ping', {});
    const request = socket.sent.at(-1);
    now += rtt;
    client._onMessage({ type: 'system', action: 'system.pong', requestId: request.requestId,
      payload: { serverTimeMs: 1780000000000 + midpoint + drift },
      connectionNonce: 'nonce-1', connectionEpoch: 1 });
    await promise;
  }
  assert.equal(client.isClockSynchronized(), false);
  await ping(); await ping(); assert.equal(client.isClockSynchronized(), false);
  await ping(); assert.equal(client.isClockSynchronized(), true);
  assert.equal(client.serverNowMs(), 1780000000000 + now);
  await ping(102); assert.equal(client.isClockSynchronized(), false);
  // A real pong after 1100 ms of outbound queuing must not move the
  // playback sample into the future and block the next follow.start.
  await ping(1100, 550);
  assert.equal(client.serverNowMs(), 1780000000000 + now);
  assert.equal(client.isClockSynchronized(), false);
  await ping(1100, -550);
  assert.equal(client.serverNowMs(), 1780000000000 + now);
  assert.equal(client.isClockSynchronized(), false);
  const anchor = client.serverClockSample;
  for (let i = 0; i < 6; i += 1) {
    now += 6880;
    await ping(1120, 560);
    assert.equal(client.serverClockSample, anchor);
    assert.equal(client.serverNowMs(), 1780000000000 + now);
    assert.equal(client.isClockSynchronized(), false);
  }
  for (let i = 0; i < 6; i += 1) await ping();
  assert.equal(client.clockSamples.length, 5); assert.equal(client.isClockSynchronized(), true);
  await ping(20, 51); assert.equal(client.isClockSynchronized(), false);
  for (let i = 0; i < 5; i += 1) await ping();
  now += 15001; assert.equal(client.isClockSynchronized(), false);
  await ping(220, 900);
  assert.equal(client.serverNowMs(), 1780000000000 + now + 790);
  client._onDisconnect('new generation');
  assert.equal(client.clockSamples.length, 0); assert.equal(client.isClockSynchronized(), false);
});

function ack(request, extra = {}) {
  return {
    type: 'system',
    action: 'system.ack',
    requestId: request.requestId,
    payload: { action: request.action, ...extra },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  };
}

function requestError(request, code, nonce = 'nonce-1') {
  return {
    type: 'system',
    action: 'system.error',
    requestId: request.requestId,
    payload: {
      action: request.action,
      code,
      message: `request failed: ${code}`,
      retryable: false,
    },
    timestamp: 1,
    connectionNonce: nonce,
    connectionEpoch: 1,
  };
}

function contextStatus(request, version = 1, epoch = 1) {
  return {
    type: 'state',
    action: 'playback.context.status',
    requestId: request.requestId,
    payload: {
      playbackContext: {
        playbackContextId: request.payload.playbackContextId,
        authorityClientId: 'web-player-1',
        queueSongIds: ['track-1'],
        currentIndex: 0,
        state: 'paused',
        positionMs: version * 100,
        queueRevision: version,
        controlVersion: version,
        version,
        epoch,
        serverUpdatedAtMs: version * 100,
      },
      deviceStates: [],
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  };
}

async function waitFor(predicate, message = 'condition') {
  for (let attempt = 0; attempt < 100; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  throw new Error(`Timed out waiting for ${message}`);
}

test('helpers reject forbidden nested session fields and duplicate queues', () => {
  assert.equal(containsForbiddenSessionField({ nested: [{ sessionId: 'legacy' }] }), true);
  assert.equal(containsForbiddenSessionField({ deviceSessionId: 'strict-device' }), false);
  assert.throws(() => validateQueue(['track-1', 'track-1'], 0), /duplicate/);
  assert.throws(() => validateQueue([], 0), /must not be empty/);
  assert.doesNotThrow(() => validateQueue(['track-1', 'track-2'], 1));
  assert.equal(
    stableStringify({ b: 2, a: { d: 4, c: 3 } }),
    stableStringify({ a: { c: 3, d: 4 }, b: 2 }),
  );
});

test('shared client action inventory matches the authoritative web fixtures', () => {
  const fixtureActions = new Set(WEB_FIXTURES.requests.map((item) => item.message.action));
  assert.deepEqual(new Set(Object.keys(ACTION_TYPES)), fixtureActions);
  for (const action of WEB_FIXTURES.forbiddenActions) {
    assert.equal(Object.prototype.hasOwnProperty.call(ACTION_TYPES, action), false);
  }
});

test('business requests are gated until transport bootstrap is ready', async () => {
  const socket = new FakeSocket();
  socket.connected = true;
  const client = new StrictV2Client();
  client.socket = socket;
  client.state = 'registered';
  await assert.rejects(
    client.request('player.play', { playbackContextId: 'ctx-1', baseControlVersion: 1 }),
    /forbidden before ready/,
  );
  assert.equal(socket.sent.length, 0);
});

test('registered replay feedback can settle while bootstrap is synchronizing', async () => {
  const { client, socket } = readyClient();
  client.state = 'synchronizing';
  client.negotiatedCapabilities = { ...PLAYER_CAPABILITIES, supportsBroadcast: true };
  const payload = {
    playbackContextId: 'ctx-source',
    broadcastId: 'broadcast-1',
    deviceSessionId: 'web-player-device:1',
    deliveryId: 'delivery-1',
    executionStatus: 'failed',
    failedBroadcastRevision: 2,
    lastAppliedBroadcastRevision: 1,
    errorCode: 'restore_failed',
    clientSeq: 1,
  };

  const pending = client.request('broadcast.feedback', payload, {
    allowBeforeReady: true,
    requireRegistration: true,
  });
  assert.equal(socket.sent.length, 1);
  client._onMessage({
    type: 'event',
    action: 'broadcast.feedback',
    payload: {
      ...payload,
      sourceClientId: 'web-player-1',
      serverUpdatedAtMs: 1000,
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  assert.equal((await pending).action, 'broadcast.feedback');
});

test('early replay feedback still requires registration provenance', async () => {
  const { client, socket } = readyClient();
  client.state = 'registering';
  client.connectionNonce = null;
  client.connectionEpoch = null;
  client.negotiatedCapabilities = null;
  await assert.rejects(
    client.request('broadcast.feedback', {}, {
      allowBeforeReady: true,
      requireRegistration: true,
    }),
    /requires completed registration/,
  );
  assert.equal(socket.sent.length, 0);
});

test('broadcast terminal restore uses the suspended Context and reports completion only after apply', async () => {
  const calls = [];
  const result = await restoreBroadcastParticipantContext({
    snapshot: { suspendedPlaybackContextId: 'ctx-snapshot' },
    recovery: { suspendedPlaybackContextId: 'ctx-recovery' },
    currentContextId: 'ctx-current',
    async refreshContext(contextId) {
      calls.push(['refresh', contextId]);
      return {
        payload: {
          playbackContext: { playbackContextId: contextId, queueSongIds: ['track-1'] },
        },
      };
    },
    selectContext(contextId) { calls.push(['select', contextId]); },
    clearContext(contextId) { calls.push(['clear', contextId]); },
    async applyContext(context) { calls.push(['apply', context.playbackContextId]); },
  });

  assert.deepEqual(result, { contextId: 'ctx-snapshot', contextClosed: false });
  assert.deepEqual(calls, [
    ['refresh', 'ctx-snapshot'],
    ['select', 'ctx-snapshot'],
    ['apply', 'ctx-snapshot'],
  ]);
});

test('broadcast terminal restore resolves closed Context but preserves transient failures', async () => {
  const cleared = [];
  const closed = new Error('closed');
  closed.code = 'context_closed';
  const closedResult = await restoreBroadcastParticipantContext({
    snapshot: {},
    recovery: { suspendedPlaybackContextId: 'ctx-recovery' },
    currentContextId: 'ctx-current',
    async refreshContext() { throw closed; },
    selectContext() { throw new Error('must not select a closed Context'); },
    clearContext(contextId) { cleared.push(contextId); },
    async applyContext() { throw new Error('must not apply a closed Context'); },
  });
  assert.deepEqual(closedResult, {
    contextId: 'ctx-recovery',
    contextClosed: true,
  });
  assert.deepEqual(cleared, ['ctx-recovery']);

  const transient = new Error('temporary database failure');
  await assert.rejects(
    restoreBroadcastParticipantContext({
      snapshot: {},
      recovery: { suspendedPlaybackContextId: 'ctx-recovery' },
      currentContextId: 'ctx-current',
      async refreshContext() { throw transient; },
      selectContext() {},
      clearContext() {},
      async applyContext() {},
    }),
    transient,
  );
});

test('request retry reuses the byte-equivalent envelope and fingerprint', async () => {
  const { client, socket } = readyClient();
  const first = client.request(
    'player.play',
    { playbackContextId: 'ctx-1', baseControlVersion: 1 },
    { requestId: 'retry-1' },
  );
  const second = client.request(
    'player.play',
    { playbackContextId: 'ctx-1', baseControlVersion: 1 },
    { requestId: 'retry-1' },
  );
  assert.deepEqual(socket.sent[1], socket.sent[0]);
  await assert.rejects(
    client.request(
      'player.play',
      { playbackContextId: 'ctx-1', baseControlVersion: 2 },
      { requestId: 'retry-1' },
    ),
    /fingerprint changed/,
  );
  client._onMessage(ack(socket.sent[0]));
  assert.deepEqual(await first, await second);
});

test('ACK action mismatch closes strict mode without fallback', async () => {
  let protocolError = null;
  const { client, socket } = readyClient({
    onProtocolError(error) { protocolError = error; },
  });
  const pending = client.request(
    'player.pause',
    { playbackContextId: 'ctx-1', baseControlVersion: 2 },
    { requestId: 'mismatch-1' },
  );
  client._onMessage({
    ...ack(socket.sent[0]),
    payload: { action: 'player.play' },
  });
  await assert.rejects(pending, /Settlement action mismatch/);
  assert.ok(protocolError instanceof StrictProtocolError);
  assert.equal(client.state, 'protocol_error');
  assert.equal(socket.disconnectCount, 1);
});

test('conflicting settlement, bad provenance, and inbound session fields are fatal', async () => {
  for (const invalidMessage of [
    {
      type: 'state',
      action: 'device.list',
      payload: { devices: [], nested: { sessionId: 'legacy' } },
      timestamp: 1,
      connectionNonce: 'nonce-1',
      connectionEpoch: 1,
    },
    {
      type: 'state',
      action: 'device.list',
      payload: { devices: [] },
      timestamp: 1,
      connectionNonce: 'wrong-nonce',
      connectionEpoch: 1,
    },
  ]) {
    const { client, socket } = readyClient();
    client._onMessage(invalidMessage);
    assert.equal(client.state, 'protocol_error');
    assert.equal(socket.disconnectCount, 1);
  }

  const { client, socket } = readyClient();
  const pending = client.request(
    'player.play',
    { playbackContextId: 'ctx-1', baseControlVersion: 1 },
    { requestId: 'settlement-1' },
  );
  const firstAck = ack(socket.sent[0]);
  client._onMessage(firstAck);
  await pending;
  client._onMessage({ ...firstAck, timestamp: 2 });
  assert.equal(client.state, 'protocol_error');
});

test('event-confirmed playback feedback settles by context and clientSeq', async () => {
  const { client, socket } = readyClient();
  const pending = client.request('playback.update', {
    playbackContextId: 'ctx-1',
    deviceSessionId: 'web-player-device:1',
    state: 'playing',
    positionMs: 1200,
    clientSeq: 1,
    trackId: 'track-1',
    volume: 70,
    muted: false,
  });
  const request = socket.sent[0];
  assert.equal(request.type, 'event');
  assert.equal(containsForbiddenSessionField(request), false);
  client._onMessage({
    type: 'event',
    action: 'playback.update',
    payload: {
      playbackContextId: 'ctx-1',
      sourceClientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      state: 'playing',
      positionMs: 1200,
      clientSeq: 1,
      trackId: 'track-1',
      volume: 70,
      muted: false,
      serverUpdatedAtMs: 1000,
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  const response = await pending;
  assert.equal(response.action, 'playback.update');
});

test('broadcast feedback settles on confirmation or canonical rejection', async () => {
  for (const action of ['broadcast.feedback', 'broadcast.feedback.rejected']) {
    const { client, socket } = readyClient();
    const pending = client.request('broadcast.feedback', {
      playbackContextId: 'ctx-source',
      broadcastId: 'broadcast-1',
      deviceSessionId: 'web-player-device:1',
      deliveryId: 'delivery-1',
      executionStatus: 'applied',
      clientSeq: 1,
      appliedBroadcastRevision: 2,
      queueIndex: 0,
      trackId: 'track-1',
      state: 'playing',
      positionMs: 1200,
      playbackRate: 1,
    });
    assert.equal(socket.sent[0].type, 'event');
    client._onMessage({
      type: 'event',
      action,
      payload: action === 'broadcast.feedback'
        ? {
          ...socket.sent[0].payload,
          sourceClientId: 'web-player-1',
          serverUpdatedAtMs: 1780000000000,
        }
        : {
          playbackContextId: 'ctx-source',
          broadcastId: 'broadcast-1',
          deviceSessionId: 'web-player-device:1',
          deliveryId: 'delivery-1',
          clientSeq: 1,
          rejectedBroadcastRevision: 2,
          currentBroadcastRevision: 1,
          minimumRetainedBroadcastRevision: 1,
          errorCode: 'revision_ahead',
          serverUpdatedAtMs: 1780000000000,
        },
      timestamp: 1780000000,
      connectionNonce: 'nonce-1',
      connectionEpoch: 1,
    });
    const response = await pending;
    assert.equal(response.action, action);
  }
});

test('device volume commands and event confirmation use device identity', async () => {
  const { client, socket } = readyClient({
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      capabilities: REMOTE_VOLUME_CAPABILITIES,
    },
  });
  const command = client.request('device.setVolume', {
    targetClientId: 'web-player-1',
    targetDeviceSessionId: 'web-player-device:1',
    volume: 65,
  });
  assert.equal(socket.sent[0].type, 'command');
  client._onMessage(ack(socket.sent[0]));
  await command;

  const feedback = client.request('device.volume.update', {
    deviceSessionId: 'web-player-device:1',
    volume: 64,
    clientSeq: 1,
  });
  assert.equal(socket.sent[1].type, 'event');
  client._onMessage({
    type: 'event',
    action: 'device.volume.update',
    payload: {
      sourceClientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      volume: 64,
      clientSeq: 1,
      serverUpdatedAtMs: 1000,
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  const response = await feedback;
  assert.equal(response.payload.volume, 64);
});

test('playback feedback settles only for the sending player identity', async () => {
  const { client } = readyClient();
  const pending = client.request('playback.update', {
    playbackContextId: 'ctx-1',
    deviceSessionId: 'web-player-device:1',
    state: 'playing',
    positionMs: 1200,
    clientSeq: 1,
    trackId: 'track-1',
    volume: 70,
    muted: false,
  });
  let settled = false;
  pending.then(() => { settled = true; });
  const feedback = {
    type: 'event',
    action: 'playback.update',
    payload: {
      playbackContextId: 'ctx-1',
      sourceClientId: 'other-player',
      deviceSessionId: 'other-device',
      state: 'playing',
      positionMs: 1200,
      clientSeq: 1,
      trackId: 'track-1',
      volume: 70,
      muted: false,
      serverUpdatedAtMs: 1000,
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  };
  client._onMessage(feedback);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(settled, false);

  feedback.payload.sourceClientId = 'web-player-1';
  feedback.payload.deviceSessionId = 'web-player-device:1';
  client._onMessage(feedback);
  const response = await pending;
  assert.equal(response.payload.sourceClientId, 'web-player-1');
});

test('late valid settlements after timeout are tolerated and settlement history is bounded', async () => {
  const { client, socket } = readyClient({ settledLimit: 2 });
  const timedOut = client.request(
    'device.list',
    {},
    { requestId: 'late-device-list', timeoutMs: 1 },
  );
  await assert.rejects(timedOut, /timed out/);
  client._onMessage({
    type: 'state',
    action: 'device.list',
    requestId: 'late-device-list',
    payload: { devices: [] },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  assert.equal(client.state, 'ready');

  for (const requestIdValue of ['bounded-1', 'bounded-2']) {
    const pending = client.request('device.list', {}, { requestId: requestIdValue });
    const request = socket.sent.at(-1);
    client._onMessage({
      type: 'state',
      action: 'device.list',
      requestId: request.requestId,
      payload: { devices: [] },
      timestamp: 1,
      connectionNonce: 'nonce-1',
      connectionEpoch: 1,
    });
    await pending;
  }
  assert.equal(client.settled.size, 2);
  assert.equal(client.settled.has('late-device-list'), false);
});

test('failed Context subscribe and status do not leave stale reconnect subscriptions', async () => {
  {
    const { client, socket } = readyClient();
    const pending = client.subscribe('ctx-closed');
    client._onMessage(requestError(socket.sent[0], 'context_closed'));
    await assert.rejects(pending, (error) => error.code === 'context_closed');
    assert.equal(client.subscriptions.has('ctx-closed'), false);
  }

  {
    const { client, socket } = readyClient();
    const pending = client.subscribe('ctx-status-failed');
    client._onMessage(ack(socket.sent[0]));
    await waitFor(() => socket.sent.length === 2, 'Context status request');
    client._onMessage(requestError(socket.sent[1], 'not_found'));
    await waitFor(() => socket.sent.length === 3, 'subscribe rollback');
    assert.equal(socket.sent[2].action, 'playback.context.unsubscribe');
    client._onMessage(ack(socket.sent[2]));
    await assert.rejects(pending, (error) => error.code === 'not_found');
    assert.equal(client.subscriptions.has('ctx-status-failed'), false);
  }
});

test('concurrent Context subscribes serialize and transient refresh failure keeps subscription', async () => {
  const { client, socket } = readyClient();
  const first = client.subscribe('ctx-1');
  const second = client.subscribe('ctx-1');

  assert.equal(socket.sent.length, 1);
  assert.equal(socket.sent[0].action, 'playback.context.subscribe');
  client._onMessage(ack(socket.sent[0]));
  await waitFor(() => socket.sent.length === 2, 'first Context status');
  client._onMessage(contextStatus(socket.sent[1]));
  await waitFor(() => socket.sent.length === 3, 'serialized Context refresh');
  assert.equal(socket.sent[2].action, 'playback.context.status');
  client._onMessage(requestError(socket.sent[2], 'internal_error'));

  await first;
  await assert.rejects(second, (error) => error.code === 'internal_error');
  assert.equal(client.subscriptions.has('ctx-1'), true);
  assert.deepEqual(
    socket.sent.map((request) => request.action),
    [
      'playback.context.subscribe',
      'playback.context.status',
      'playback.context.status',
    ],
  );
});

test('Context subscribe and unsubscribe crossover is serialized with unsubscribe winning', async () => {
  const { client, socket } = readyClient();
  const subscribing = client.subscribe('ctx-1');
  const unsubscribing = client.unsubscribe('ctx-1');

  assert.equal(socket.sent.length, 1);
  client._onMessage(ack(socket.sent[0]));
  await waitFor(() => socket.sent.length === 2, 'Context status before unsubscribe');
  client._onMessage(contextStatus(socket.sent[1]));
  await waitFor(() => socket.sent.length === 3, 'serialized Context unsubscribe');
  assert.equal(socket.sent[2].action, 'playback.context.unsubscribe');
  client._onMessage(ack(socket.sent[2]));

  await subscribing;
  await unsubscribing;
  assert.equal(client.subscriptions.has('ctx-1'), false);
});

test('closed clears subscriptions while player validates late release before removal', async () => {
  const { client, socket } = readyClient();
  client.rememberSubscription('ctx-unsubscribe');
  const pending = client.unsubscribe('ctx-unsubscribe');
  client._onMessage(requestError(socket.sent[0], 'context_closed'));
  await assert.rejects(pending, (error) => error.code === 'context_closed');
  assert.equal(client.subscriptions.has('ctx-unsubscribe'), false);

  client.rememberSubscription('ctx-closed-event');
  client._onMessage({
    type: 'event',
    action: 'playback.context.closed',
    payload: { playbackContextId: 'ctx-closed-event' },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  assert.equal(client.subscriptions.has('ctx-closed-event'), false);

  client.rememberSubscription('ctx-released');
  client._onMessage({
    type: 'event',
    action: 'playback.handoff.release',
    payload: {
      playbackContextId: 'ctx-released',
      newAuthorityClientId: 'web-player-2',
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  assert.equal(client.subscriptions.has('ctx-released'), true);
});

test('restore opt-in requires a paired 2.12.0 ACK, player role and actual negotiated capabilities', () => {
  const registration = { clientId: 'web-player-1', deviceSessionId: 'web-player-device:1',
    roles: ['player'], handoffRestoreVersion: 1, capabilities: HANDOFF_CAPABILITIES };
  const client = new StrictV2Client({ registration });
  const ack = { action: 'system.ack', connectionNonce: 'nonce-1', connectionEpoch: 1,
    payload: { action: 'device.register', clientId: registration.clientId,
      deviceSessionId: registration.deviceSessionId, negotiatedCapabilities: HANDOFF_CAPABILITIES,
      handoffRestoreVersion: 1, strictV2: { protocolVersion: '2.12.0', serverBuildCommit: BUILD_COMMIT,
        connectionNonce: 'nonce-1', connectionEpoch: 1 } } };
  client._acceptRegistration(ack);
  assert.equal(client.handoffRestoreVersion, 1);
  for (const change of [
    (payload) => { payload.handoffRestoreVersion = true; },
    (payload) => { payload.negotiatedCapabilities.playbackPrepare = false; },
    (payload) => { payload.negotiatedCapabilities.effectiveAtPlayback = false; },
  ]) {
    const invalid = structuredClone(ack);
    change(invalid.payload);
    assert.throws(() => client._acceptRegistration(invalid), /restore negotiation/);
  }
  assert.throws(() => client._acceptRegistration(ack, { ...registration, roles: ['controller'] }), /restore negotiation/);
  assert.throws(() => client._acceptRegistration(ack, { ...registration, handoffRestoreVersion: undefined }), /restore negotiation/);
  const fallback = structuredClone(ack);
  delete fallback.payload.handoffRestoreVersion;
  client._acceptRegistration(fallback);
  assert.equal(client.handoffRestoreVersion, null);
  for (const version of ['2.9.0', '2.10.0', '2.11.0', '2.13.0']) {
    fallback.payload.strictV2.protocolVersion = version;
    assert.throws(() => client._acceptRegistration(fallback), /Unsupported strict-v2/);
  }
});

test('registration metadata uses r22 and treats schemaHash as optional observation', () => {
  const client = new StrictV2Client({
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      capabilities: HANDOFF_CAPABILITIES,
    },
  });
  const message = {
    action: 'system.ack',
    payload: {
      action: 'device.register',
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      negotiatedCapabilities: HANDOFF_CAPABILITIES,
      strictV2: {
        protocolVersion: '2.12.0',
        schemaHash: SCHEMA_HASH,
        serverBuildCommit: BUILD_COMMIT,
        connectionNonce: 'nonce-1',
        connectionEpoch: 1,
      },
    },
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  };
  assert.doesNotThrow(() => client._acceptRegistration(message));
  const unpaired = JSON.parse(JSON.stringify(message));
  unpaired.payload.negotiatedCapabilities.effectiveAtPlayback = false;
  assert.doesNotThrow(() => client._acceptRegistration(unpaired));
  const lowerMinor = JSON.parse(JSON.stringify(message));
  lowerMinor.payload.strictV2.protocolVersion = '2.8.0';
  assert.throws(() => client._acceptRegistration(lowerMinor), /Unsupported/);
  const wrongMajor = JSON.parse(JSON.stringify(message));
  wrongMajor.payload.strictV2.protocolVersion = '3.0.0';
  assert.throws(() => client._acceptRegistration(wrongMajor), /Unsupported/);
  const openMetadata = JSON.parse(JSON.stringify(message));
  openMetadata.payload.strictV2.extra = true;
  assert.throws(() => client._acceptRegistration(openMetadata), /shape is not closed/);
  const badSchemaHash = JSON.parse(JSON.stringify(message));
  badSchemaHash.payload.strictV2.schemaHash = 'schema';
  assert.doesNotThrow(() => client._acceptRegistration(badSchemaHash));
  const missingSchemaHash = JSON.parse(JSON.stringify(message));
  delete missingSchemaHash.payload.strictV2.schemaHash;
  assert.doesNotThrow(() => client._acceptRegistration(missingSchemaHash));
  const typedSchemaHash = JSON.parse(JSON.stringify(message));
  typedSchemaHash.payload.strictV2.schemaHash = { changed: true };
  assert.doesNotThrow(() => client._acceptRegistration(typedSchemaHash));
  const badBuildCommit = JSON.parse(JSON.stringify(message));
  badBuildCommit.payload.strictV2.serverBuildCommit = 'build';
  assert.throws(() => client._acceptRegistration(badBuildCommit), /serverBuildCommit is invalid/);
  const elevated = JSON.parse(JSON.stringify(message));
  elevated.payload.negotiatedCapabilities.supportsBroadcast = true;
  elevated.payload.negotiatedCapabilities.playbackPrepare = false;
  elevated.payload.negotiatedCapabilities.effectiveAtPlayback = false;
  assert.throws(() => client._acceptRegistration(elevated), /elevated unrequested capability/);
});

test('registration requires the fixed remote volume capability field', () => {
  const extendedClient = new StrictV2Client({
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      capabilities: REMOTE_VOLUME_CAPABILITIES,
    },
  });
  const message = {
    action: 'system.ack',
    payload: {
      action: 'device.register',
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      negotiatedCapabilities: REMOTE_VOLUME_CAPABILITIES,
      strictV2: {
        protocolVersion: '2.12.0',
        schemaHash: SCHEMA_HASH,
        serverBuildCommit: BUILD_COMMIT,
        connectionNonce: 'nonce-1',
        connectionEpoch: 1,
      },
    },
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  };

  assert.doesNotThrow(() => extendedClient._acceptRegistration(message));

  const baseClient = new StrictV2Client({
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      capabilities: PLAYER_CAPABILITIES,
    },
  });
  assert.throws(
    () => baseClient._acceptRegistration(message),
    /elevated unrequested capability/,
  );
});

test('r22 registration does not retry bad_request without the extension', async () => {
  const socket = new FakeSocket();
  const client = new StrictV2Client({ ioFactory: () => socket,
    fetchFn: async () => ({ ok: true, json: async () => ({ userName: 'alice', oneTimePassword: 'browser-otp:test' }) }),
    registration: { clientId: 'web-player-1', deviceSessionId: 'web-player-device:1',
      roles: ['player'], capabilities: HANDOFF_CAPABILITIES, handoffRestoreVersion: 1 } });
  client.connect();
  await waitFor(() => socket.sent.length === 1, 'auth request');
  client._onMessage({ action: 'system.ack', requestId: socket.sent[0].requestId,
    payload: { action: 'auth.login', authenticated: true, userName: 'alice' } });
  await waitFor(() => socket.sent.length === 2, 'first registration');
  assert.equal(socket.sent[1].payload.handoffRestoreVersion, 1);
  client._onMessage({ action: 'system.error', requestId: socket.sent[1].requestId,
    payload: { action: 'device.register', code: 'bad_request' } });
  await waitFor(() => client.state !== 'registering', 'registration failed');
  assert.equal(socket.sent[1].payload.protocolVersion, '2.12.0');
  assert.equal(client.registration.handoffRestoreVersion, 1);
  assert.equal(client.handoffRestoreVersion, null);
  assert.equal(socket.sent.length, 2);
});

async function verifyBootstrapReconnect(reconnect) {
  const socket = new FakeSocket();
  let credentialCalls = 0;
  const states = [];
  const debug = [];
  const client = new StrictV2Client({
    ioFactory: () => socket,
    fetchFn: async () => ({
      ok: true,
      async json() {
        credentialCalls += 1;
        return {
          userName: 'alice',
          oneTimePassword: `browser-otp:credential-${credentialCalls}`,
          expiresAtMs: Date.now() + 60000,
        };
      },
    }),
    socketUrl: 'http://localhost/emo',
    authPasswordUrl: '/emo/browser-auth-password',
    contextBindingsUrl: '/emo/web-context-bindings',
    csrfToken: 'csrf',
    registration: {
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      deviceName: 'Web Player',
      roles: ['player'],
      capabilities: PLAYER_CAPABILITIES,
    },
    onState(state) { states.push(state); },
    onDebug(summary) { debug.push(summary); },
  });
  client.connect();
  await waitFor(() => socket.sent.length === 1, 'auth request');
  const authRequest = socket.sent[0];
  assert.deepEqual(authRequest.payload, {
    u: 'alice',
    p: 'browser-otp:credential-1',
  });
  client._onMessage({
    type: 'system',
    action: 'system.ack',
    requestId: authRequest.requestId,
    payload: { action: 'auth.login', authenticated: true, userName: 'alice' },
    timestamp: 1,
  });
  await waitFor(() => socket.sent.length === 2, 'registration request');
  const registrationRequest = socket.sent[1];
  assert.deepEqual(registrationRequest.payload.capabilities, PLAYER_CAPABILITIES);
  assert.equal(containsForbiddenSessionField(registrationRequest), false);
  client._onMessage({
    type: 'system',
    action: 'system.ack',
    requestId: registrationRequest.requestId,
    payload: {
      action: 'device.register',
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      negotiatedCapabilities: PLAYER_CAPABILITIES,
      strictV2: {
        protocolVersion: '2.12.0',
        schemaHash: SCHEMA_HASH,
        serverBuildCommit: BUILD_COMMIT,
        connectionNonce: 'nonce-1',
        connectionEpoch: 1,
      },
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  client._onMessage({
    type: 'state',
    action: 'device.list',
    payload: { devices: [] },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  await waitFor(() => socket.sent.length === 3, 'device list request');
  const listRequest = socket.sent[2];
  client._onMessage({
    type: 'state',
    action: 'device.list',
    requestId: listRequest.requestId,
    payload: { devices: [] },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });
  for (let index = 0; index < 3; index += 1) {
    await waitFor(() => socket.sent.length === 4 + index, 'clock ping');
    const ping = socket.sent[3 + index];
    assert.equal(ping.action, 'system.ping');
    client._onMessage({
      type: 'system',
      action: 'system.pong',
      requestId: ping.requestId,
      payload: { serverTimeMs: 1000 + index },
      timestamp: 1,
      connectionNonce: 'nonce-1',
      connectionEpoch: 1,
    });
  }
  await waitFor(() => client.state === 'ready', 'ready state');
  assert.deepEqual(states.slice(0, 8), [
    'connected',
    'authenticating',
    'authenticated',
    'registering',
    'registered',
    'synchronizing',
    'ready',
  ]);
  assert.equal(credentialCalls, 1);
  client.rememberSubscription('ctx-closed');
  client.rememberSubscription('ctx-1');
  assert.equal(client.nextClientSeq(), 1);
  assert.equal(client.retryConnection(), false);
  if (reconnect === 'manual retry') {
    client._protocolError('unexpected response');
    assert.equal(client.state, 'protocol_error');
    assert.equal(client.retryConnection(), true);
    assert.equal(client.retryConnection(), false);
  } else {
    socket.connected = false;
    socket.trigger('disconnect', 'network');
    socket.connect();
  }
  await waitFor(() => socket.sent.length === 7, 'reconnect auth request');
  const reconnectAuth = socket.sent[6];
  assert.equal(reconnectAuth.payload.p, 'browser-otp:credential-2');
  client._onMessage({
    type: 'system',
    action: 'system.ack',
    requestId: reconnectAuth.requestId,
    payload: { action: 'auth.login', authenticated: true, userName: 'alice' },
    timestamp: 2,
  });
  await waitFor(() => socket.sent.length === 8, 'reconnect registration');
  const reconnectRegistration = socket.sent[7];
  client._onMessage({
    type: 'system',
    action: 'system.ack',
    requestId: reconnectRegistration.requestId,
    payload: {
      action: 'device.register',
      clientId: 'web-player-1',
      deviceSessionId: 'web-player-device:1',
      negotiatedCapabilities: PLAYER_CAPABILITIES,
      strictV2: {
        protocolVersion: '2.12.0',
        schemaHash: 'c'.repeat(64),
        serverBuildCommit: 'd'.repeat(40),
        connectionNonce: 'nonce-2',
        connectionEpoch: 1,
      },
    },
    timestamp: 2,
    connectionNonce: 'nonce-2',
    connectionEpoch: 1,
  });
  await waitFor(() => socket.sent.length === 9, 'reconnect device list');
  const reconnectList = socket.sent[8];
  client._onMessage({
    type: 'state',
    action: 'device.list',
    requestId: reconnectList.requestId,
    payload: { devices: [] },
    timestamp: 2,
    connectionNonce: 'nonce-2',
    connectionEpoch: 1,
  });
  for (let index = 0; index < 3; index += 1) {
    await waitFor(() => socket.sent.length === 10 + index, 'reconnect clock ping');
    const ping = socket.sent[9 + index];
    assert.equal(ping.action, 'system.ping');
    client._onMessage({
      type: 'system',
      action: 'system.pong',
      requestId: ping.requestId,
      payload: { serverTimeMs: 2000 + index },
      timestamp: 2,
      connectionNonce: 'nonce-2',
      connectionEpoch: 1,
    });
  }
  await waitFor(() => socket.sent.length === 13, 'closed subscription restore');
  const closedSubscribe = socket.sent[12];
  assert.equal(closedSubscribe.action, 'playback.context.subscribe');
  assert.equal(closedSubscribe.payload.playbackContextId, 'ctx-closed');
  client._onMessage(requestError(closedSubscribe, 'context_closed', 'nonce-2'));
  await waitFor(() => socket.sent.length === 14, 'live subscription restore');
  const subscribe = socket.sent[13];
  assert.equal(subscribe.action, 'playback.context.subscribe');
  assert.equal(subscribe.payload.playbackContextId, 'ctx-1');
  client._onMessage({
    ...ack(subscribe),
    timestamp: 2,
    connectionNonce: 'nonce-2',
  });
  await waitFor(() => socket.sent.length === 15, 'status restore');
  const status = socket.sent[14];
  assert.equal(status.action, 'playback.context.status');
  client._onMessage({
    type: 'state',
    action: 'playback.context.status',
    requestId: status.requestId,
    payload: {
      playbackContext: {
        playbackContextId: 'ctx-1',
        authorityClientId: 'web-player-1',
        queueSongIds: ['track-1'],
        currentIndex: 0,
        state: 'paused',
        positionMs: 0,
        queueRevision: 1,
        controlVersion: 1,
        version: 1,
        epoch: 1,
        serverUpdatedAtMs: 2,
      },
      deviceStates: [],
    },
    timestamp: 2,
    connectionNonce: 'nonce-2',
    connectionEpoch: 1,
  });
  await waitFor(() => client.state === 'ready', 'reconnect ready state');
  assert.equal(client.subscriptions.has('ctx-closed'), false);
  assert.equal(client.subscriptions.has('ctx-1'), true);
  assert.equal(credentialCalls, 2);
  assert.equal(client.metadata.schemaHash, 'c'.repeat(64));
  assert.equal(client.nextClientSeq(), 1);
  assert.equal(JSON.stringify(debug).includes('browser-otp:'), false);
  client.disconnect();
}

for (const reconnect of ['automatic', 'manual retry']) {
  test(`bootstrap fetches a fresh browser OTP and reaches ready after ${reconnect}`,
    () => verifyBootstrapReconnect(reconnect));
}

test('context cursors are canonical and physical reconnect resets clientSeq', () => {
  let monotonicMs = 100;
  const { client } = readyClient({ monotonicNow: () => monotonicMs });
  client._updateServerClock({ payload: { serverTimeMs: 5000 }, timestamp: 1 });
  monotonicMs = 250;
  assert.equal(client.serverNowMs(), 5150);
  client._ingestContext({
    action: 'playback.context.status',
    payload: {
      playbackContext: {
        playbackContextId: 'ctx-1',
        queueSongIds: ['track-1'],
        currentIndex: 0,
        state: 'paused',
        positionMs: 20,
        queueRevision: 3,
        controlVersion: 5,
        version: 6,
        epoch: 1,
      },
    },
  });
  assert.deepEqual(client.cursor('ctx-1'), {
    queueSongIds: ['track-1'],
    currentIndex: 0,
    state: 'paused',
    positionMs: 20,
    queueRevision: 3,
    controlVersion: 5,
    version: 6,
    epoch: 1,
  });
  client._ingestContext({
    action: 'playback.context.status',
    payload: {
      playbackContext: {
        playbackContextId: 'ctx-1',
        queueSongIds: ['track-old'],
        currentIndex: 0,
        state: 'playing',
        positionMs: 10,
        queueRevision: 2,
        controlVersion: 4,
        version: 5,
        epoch: 1,
      },
    },
  });
  assert.equal(client.cursor('ctx-1').version, 6);
  assert.deepEqual(client.cursor('ctx-1').queueSongIds, ['track-1']);
  client._ingestContext({
    action: 'playback.context.status',
    payload: {
      playbackContext: {
        playbackContextId: 'ctx-1',
        queueSongIds: ['track-new-epoch'],
        currentIndex: 0,
        state: 'paused',
        positionMs: 30,
        queueRevision: 1,
        controlVersion: 1,
        version: 1,
        epoch: 2,
      },
    },
  });
  assert.equal(client.cursor('ctx-1').epoch, 2);
  assert.equal(client.cursor('ctx-1').version, 1);
  assert.equal(client.cursor('ctx-1').queueRevision, 1);
  assert.equal(client.cursor('ctx-1').controlVersion, 1);
  assert.deepEqual(client.cursor('ctx-1').queueSongIds, ['track-new-epoch']);
  client._ingestContext({
    action: 'player.seek',
    payload: {
      playbackContextId: 'ctx-1',
      controlVersion: 0,
      positionMs: 999,
    },
  });
  assert.equal(client.cursor('ctx-1').controlVersion, 1);
  assert.equal(client.cursor('ctx-1').positionMs, 30);
  client._ingestContext({
    action: 'player.seek',
    payload: {
      playbackContextId: 'ctx-1',
      controlVersion: 2,
      positionMs: 40,
    },
  });
  assert.equal(client.cursor('ctx-1').controlVersion, 2);
  assert.equal(client.cursor('ctx-1').version, 1);
  assert.equal(client.cursor('ctx-1').positionMs, 40);
  client._ingestContext({
    action: 'broadcast.status',
    payload: {
      playbackContextId: 'ctx-1',
      version: 99,
      positionMs: 999,
    },
  });
  assert.equal(client.cursor('ctx-1').version, 1);
  assert.equal(client.cursor('ctx-1').positionMs, 40);
  assert.equal(client.nextClientSeq(), 1);
  assert.equal(client.nextClientSeq(), 2);
  client._onDisconnect('network');
  assert.equal(client.nextClientSeq(), 1);
});

test('stale Context snapshots and commands settle requests without reaching UI events', async () => {
  const events = [];
  const { client, socket } = readyClient({
    onEvent(message) { events.push(message.action); },
  });
  const initial = contextStatus({
    requestId: null,
    payload: { playbackContextId: 'ctx-1' },
  }, 5);
  delete initial.requestId;
  client._onMessage(initial);

  const staleStatus = contextStatus({
    requestId: null,
    payload: { playbackContextId: 'ctx-1' },
  }, 4);
  delete staleStatus.requestId;
  client._onMessage(staleStatus);
  client._onMessage({
    type: 'command',
    action: 'player.pause',
    payload: {
      playbackContextId: 'ctx-1',
      controlVersion: 4,
      positionMs: 100,
    },
    timestamp: 1,
    connectionNonce: 'nonce-1',
    connectionEpoch: 1,
  });

  assert.deepEqual(events, ['playback.context.status']);
  assert.equal(client.cursor('ctx-1').controlVersion, 5);
  assert.equal(
    client.isCurrentContextSnapshot(staleStatus.payload.playbackContext),
    false,
  );

  const pending = client.refreshContext('ctx-1');
  client._onMessage(contextStatus(socket.sent[0], 4));
  const response = await pending;
  assert.equal(response.payload.playbackContext.version, 4);
  assert.deepEqual(events, ['playback.context.status']);
  assert.equal(client.cursor('ctx-1').version, 5);
});

test('fallback owner lease prevents replacement loops and allows takeover after release', async () => {
  const values = new Map();
  const storage = {
    getItem(key) { return values.has(key) ? values.get(key) : null; },
    setItem(key, value) { values.set(key, value); },
    removeItem(key) { values.delete(key); },
  };
  const first = new PlayerOwnerLock({ storage, navigator: {}, ownerToken: 'tab-1' });
  const second = new PlayerOwnerLock({ storage, navigator: {}, ownerToken: 'tab-2' });
  assert.equal(await first.acquire(), true);
  assert.equal(await second.acquire(), false);
  first.release();
  assert.equal(await second.acquire(), true);
  second.release();
});
