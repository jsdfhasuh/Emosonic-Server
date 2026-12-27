'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPage, deferred } = require('./web_player_handoff_harness');

const clientId = 'web-player-target';
const deviceSessionId = 'web-player-device:target';
const feedback = (page) => page.requests('broadcast.feedback').map((request) => request.payload);

function delivery(page, revision = 1, track = 'b', overrides = {}) {
  return {
    playbackContextId: 'source', broadcastId: 'group', intentId: 'intent', ownerClientId: 'source',
    authorityClientId: 'source', authorityDeviceSessionId: 'source-device',
    lifecycleState: 'active', broadcastRevision: revision, queueSongIds: [track], currentIndex: 0,
    trackId: track, positionMs: 2000, state: 'playing', playbackRate: 1, sourceEpoch: 2,
    sourceVersion: 6 + revision, sourceQueueRevision: revision, sourceControlVersion: 6 + revision,
    participants: [clientId], deliveryId: 'delivery-' + revision, serverUpdatedAtMs: page.now() + 250,
    effectiveAtServerMs: page.now() + 250, serverTimeMs: page.now(), ...overrides,
  };
}

async function initial(t, overrides) {
  const canonical = { playbackContextId: 'A', authorityClientId: clientId,
    authorityDeviceSessionId: deviceSessionId, queueSongIds: ['a0', 'a1', 'a2'], currentIndex: 1,
    trackId: 'a1', state: 'paused', positionMs: 1000, epoch: 2, version: 6, queueRevision: 1, controlVersion: 6 };
  const options = { r20: true, gesture: false, contextId: 'A', canonical, ...overrides };
  const page = await createPage(options);
  t.after(() => page.close());
  page.push('playback.context.status', { playbackContext: canonical,
    deviceStates: [{ clientId, deviceSessionId, appliedControlVersion: 6 }] });
  await page.flush();
  page.audio.currentTime = 3.1;
  page.audio.playbackRate = 1.25;
  return { page, options };
}

async function play(page, revision = 1, track = 'b', overrides) {
  const target = delivery(page, revision, track, overrides);
  page.push(revision === 1 ? 'broadcast.start' : 'broadcast.queue.sync', target);
  await page.advance(250);
  return target;
}

async function stop(page, revision = 2, track = 'b', overrides) {
  const target = delivery(page, revision, track, { lifecycleState: 'stopped', serverUpdatedAtMs: page.now(), ...overrides });
  delete target.effectiveAtServerMs;
  delete target.serverTimeMs;
  page.push('broadcast.stop', target);
  await page.flush();
  return target;
}

test('ordinary participant keeps the original queue, live position and rate across a queue replacement', async (t) => {
  const { page } = await initial(t);
  await play(page, 1, 'b', { playbackRate: 1.5 });
  assert.equal(page.audio.playbackRate, 1.5);
  assert.equal(feedback(page)[0].playbackRate, 1.5);
  await play(page, 2, 'c');
  await stop(page, 3, 'c');
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.paused, true);
  assert.equal(page.audio.currentTime, 3.1);
  assert.equal(page.audio.playbackRate, 1.25);
  assert.equal(feedback(page).at(-1).restoreCompleted, true);
  assert.equal(feedback(page).at(-1).trackId, 'c');
  assert.equal(page.snapshot().activeBroadcastId, null);
});

for (const terminal of [false, true]) {
  test('old metadata cannot overwrite a newer ' + (terminal ? 'stop' : 'queue'), async (t) => {
    const { page, options } = await initial(t);
    await play(page);
    const pending = options.metaWait = deferred();
    await play(page, 2, 'c');
    options.metaWait = null;
    if (terminal) await stop(page, 3, 'c');
    else await play(page, 3, 'd');
    const before = page.requests('playback.update').length;
    pending.resolve();
    await page.flush();
    assert.equal(page.audio.dataset.trackId, terminal ? 'a1' : 'd');
    assert.equal(page.audio.paused, terminal);
    assert.deepEqual(feedback(page).map((f) => f.appliedBroadcastRevision), [1, 3]);
    assert.equal(page.requests('playback.update').length, before);
  });
}

test('a broadcast seeked event before decoded media cannot settle as failed or playing', async t => {
  const {page} = await initial(t);
  page.audio.seeking = true;
  await play(page);
  page.audio.readyState = 1;
  page.audio.seeking = false;
  page.audio.dispatch('seeked');
  await page.flush();
  assert.deepEqual(feedback(page), []);
  page.audio.readyState = 4;
  page.audio.dispatch('canplay');
  await page.flush();
  assert.equal(page.audio.paused, false);
  assert.equal(feedback(page)[0].appliedBroadcastRevision, 1);
});

test('resync replaces the same revision delivery, projecting the unchanged playing anchor', async (t) => {
  const { page, options } = await initial(t);
  const pending = options.metaWait = deferred();
  const first = await play(page);
  options.metaWait = null;
  await page.advance(5000);
  page.push('broadcast.resync', { ...first, deliveryId: 'replacement', serverTimeMs: page.now(),
    effectiveAtServerMs: page.now() + 250 });
  await page.advance(250);
  pending.resolve();
  await page.flush();
  assert.deepEqual(feedback(page).map((f) => f.deliveryId), ['replacement']);
  assert.equal(page.audio.currentTime, 7.25);
  assert.equal(feedback(page)[0].positionMs, 7250);
});

test('metadata failure reports a negative result and keeps the original task recoverable', async (t) => {
  const { page, options } = await initial(t);
  options.mediaFailure = true;
  await play(page);
  assert.equal(feedback(page)[0]?.executionStatus, 'failed');
  assert.equal(feedback(page)[0].errorCode, 'track_load_failed');
  assert.equal(feedback(page)[0].lastAppliedBroadcastRevision, 0);
  assert.equal(feedback(page)[0].failedBroadcastRevision, 1);
  options.mediaFailure = false;
  await stop(page);
  assert.equal(feedback(page).at(-1).restoreCompleted, true);
  assert.equal(page.audio.currentTime, 3.1);
});

test('first failure in a new group never uses the previous terminal revision', async (t) => {
  const { page, options } = await initial(t);
  await play(page);
  await stop(page);
  options.playFailure = true;
  await play(page, 1, 'c', { broadcastId: 'new', deliveryId: 'new-delivery' });
  const failure = feedback(page).at(-1);
  assert.equal(failure.executionStatus, 'failed');
  assert.equal(failure.lastAppliedBroadcastRevision, 0);
  assert.doesNotMatch(JSON.stringify(failure), /secret|stack|private/);
});

test('a disconnected participant cannot finish a stale media load', async (t) => {
  const { page, options } = await initial(t);
  await play(page);
  const pending = options.metaWait = deferred();
  await play(page, 2, 'c');
  page.client.socket.disconnect();
  pending.resolve();
  await page.flush();
  assert.equal(page.audio.paused, true);
  assert.equal(page.audio.dataset.trackId, 'b');
  assert.equal(feedback(page).length, 1);
});

test('restore fails closed when the suspended Context now belongs to a different player', async (t) => {
  const { page, options } = await initial(t);
  await play(page);
  options.canonical = { ...options.canonical, authorityClientId: 'other', epoch: 3 };
  await stop(page);
  assert.equal(feedback(page).at(-1).errorCode, 'restore_failed');
  assert.equal(feedback(page).at(-1).restoreCompleted, undefined);
  assert.equal(page.snapshot().activeBroadcastId, 'group');
});

test('an obsolete play promise cannot restart the restored paused queue', async (t) => {
  const { page, options } = await initial(t);
  const pending = options.playWait = deferred();
  await play(page);
  options.playWait = null;
  await stop(page);
  const before = page.requests('playback.update').length;
  pending.resolve();
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.paused, true);
  assert.equal(page.snapshot().playbackState, 'paused');
  assert.deepEqual(feedback(page).map((f) => f.appliedBroadcastRevision), [2]);
  assert.equal(page.requests('playback.update').length, before);
});

test('a replay before the clock is ready waits for registration bootstrap', async (t) => {
  const { page } = await initial(t);
  page.client._notifyState('synchronizing');
  page.push('broadcast.resync', delivery(page));
  await page.advance(300);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(feedback(page).length, 0);
  page.client._notifyState('ready');
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'b');
  assert.equal(feedback(page)[0].positionMs, 2050);
});

test('resync replaces a jittery registration sample with real pongs before execution', async (t) => {
  const { page } = await initial(t);
  page.client.clockSamples[0].offset += 90;
  assert.equal(page.client.isClockSynchronized(), false);
  page.push('broadcast.resync', delivery(page));
  await page.flush();
  assert.equal(page.requests('system.ping').length, 6);
  assert.equal(page.client.isClockSynchronized(), true);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(feedback(page).length, 0);
  await page.advance(250);
  assert.equal(page.audio.dataset.trackId, 'b');
  assert.equal(feedback(page)[0].executionStatus, 'applied');
});

test('resync still fails when five fresh pongs cannot stabilize the clock', async (t) => {
  const { page } = await initial(t);
  page.client.clockSamples[0].offset += 90;
  const onMessage = page.client._onMessage.bind(page.client);
  page.client._onMessage = (message) => {
    if (message.action === 'system.pong' && page.requests('system.ping').length % 2 === 0) {
      message.payload.serverTimeMs += 90;
    }
    onMessage(message);
  };
  page.push('broadcast.resync', delivery(page));
  await page.flush();
  await page.advance(250);
  assert.equal(page.requests('system.ping').length, 8);
  assert.equal(page.client.isClockSynchronized(), false);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(feedback(page)[0].errorCode, 'clock_unsynchronized');
});

test('a terminal delivery supersedes an outstanding clock refresh', async (t) => {
  const { page } = await initial(t);
  page.client.clockSamples[0].offset += 90;
  const pending = deferred();
  const request = page.client.request.bind(page.client);
  page.client.request = (action, ...args) => action === 'system.ping' ? pending.promise : request(action, ...args);
  page.push('broadcast.resync', delivery(page));
  await page.flush();
  await stop(page);
  pending.resolve();
  await page.advance(250);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.paused, true);
  assert.deepEqual(feedback(page).map((item) => item.appliedBroadcastRevision), [2]);
});

test('newer queue delivery takes over a running resync without replaying its old track', async (t) => {
  const { page } = await initial(t);
  page.client.clockSamples[0].offset += 90;
  const pending = deferred();
  const request = page.client.request.bind(page.client);
  let delayed = false;
  page.client.request = (action, ...args) => {
    if (!delayed && action === 'system.ping') {
      delayed = true;
      return pending.promise;
    }
    return request(action, ...args);
  };
  page.push('broadcast.resync', delivery(page));
  await page.flush();
  assert.equal(delayed, true);
  page.push('broadcast.queue.sync', delivery(page, 2, 'c'));
  await page.flush();
  await page.advance(250);
  pending.resolve();
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'c');
  assert.deepEqual(feedback(page).map((item) => item.appliedBroadcastRevision), [2]);
});

test('a different connection cannot finish the old clock refresh', async (t) => {
  const { page } = await initial(t);
  page.client.clockSamples[0].offset += 90;
  const pending = deferred();
  const request = page.client.request.bind(page.client);
  let waiting = false;
  page.client.request = (action, ...args) => {
    if (action === 'system.ping') {
      waiting = true;
      return pending.promise;
    }
    return request(action, ...args);
  };
  page.push('broadcast.resync', delivery(page));
  await page.flush();
  assert.equal(waiting, true);
  page.client.socket.disconnect();
  page.client.request = request;
  page.client.connect();
  await page.flush();
  pending.resolve();
  await page.advance(250);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(feedback(page).length, 0);
});

test('a cold reload cannot capture the mirror or ensure a replacement before terminal playback', async (t) => {
  const { page, options } = await initial(t);
  await play(page);
  const saved = [...page.store].find(([key]) => key.startsWith('emosonic.webPlayer.broadcastRecovery.v1.'));
  assert.equal(JSON.parse(saved[1]).original.positionMs, 3100);
  assert.doesNotMatch(saved[1], /http|streamUrl|credential/);
  page.close();
  const next = await createPage({ ...options, store: page.store });
  t.after(() => next.close());
  next.client.options.onReady();
  await next.flush();
  assert.equal(next.audio.dataset.trackId, undefined);
  assert.equal(next.requests('playback.context.ensure').length, 0);
  assert.equal(next.requests('broadcast.status').length, 1);
  await play(next, 2, 'c');
  await stop(next, 3, 'c');
  assert.equal(next.audio.dataset.trackId, 'a1');
  assert.equal(next.audio.currentTime, 3.1);
  assert.equal(next.audio.playbackRate, 1.25);
  assert.equal(next.store.has(saved[0]), false);
});

for (const code of ['clock_unsynchronized', 'effective_at_missed', 'rate_unsupported']) {
  test('a failed ' + code + ' delivery must not be confirmed as applied', async (t) => {
    const { page } = await initial(t);
    if (code === 'clock_unsynchronized') page.client.clockSamples = [];
    if (code === 'rate_unsupported') {
      Object.defineProperty(page.audio, 'playbackRate', { get: () => 1.25, set() {} });
    }
    page.push('broadcast.start', delivery(page));
    await page.advance(code === 'effective_at_missed' ? 1251 : 250);
    assert.equal(feedback(page)[0]?.errorCode, code);
    assert.equal(feedback(page)[0].executionStatus, 'failed');
    assert.equal(feedback(page)[0].appliedBroadcastRevision, undefined);
  });
}

test('a failed replay of an already acknowledged revision requests status without forging a revision', async (t) => {
  const { page, options } = await initial(t);
  const first = await play(page);
  page.audio.pause();
  options.playFailure = true;
  page.push('broadcast.resync', { ...first, deliveryId: 'replay', serverTimeMs: page.now(),
    effectiveAtServerMs: page.now() + 250 });
  await page.advance(250);
  assert.equal(feedback(page).length, 1);
  assert.equal(page.requests('broadcast.status').length, 1);
  assert.match(page.document.getElementById('strict-player-error').textContent, /execution_failed/);
});

test('source lifecycle notifications never replay local media or send participant feedback', async (t) => {
  const { page } = await initial(t);
  const source = delivery(page, 1, 'b', { authorityClientId: clientId,
    authorityDeviceSessionId: deviceSessionId, playbackContextId: 'A' });
  delete source.deliveryId;
  page.push('broadcast.start', source);
  await page.advance(300);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.currentTime, 3.1);
  assert.equal(page.audio.playbackRate, 1.25);
  assert.equal(feedback(page).length, 0);
});

test('late stop from another group and old revisions cannot end or rewind the current group', async (t) => {
  const { page } = await initial(t);
  await play(page);
  await play(page, 2, 'c');
  await stop(page, 8, 'old', { broadcastId: 'old-group', deliveryId: 'old-terminal' });
  await play(page, 1, 'b', { deliveryId: 'stale' });
  assert.equal(page.snapshot().activeBroadcastId, 'group');
  assert.equal(page.audio.dataset.trackId, 'c');
  assert.deepEqual(feedback(page).map((f) => f.appliedBroadcastRevision), [1, 2]);
});

test('a newer local task revision takes precedence over a saved position', async (t) => {
  const { page, options } = await initial(t);
  await play(page);
  options.canonical = { ...options.canonical, version: 7, controlVersion: 7, positionMs: 8700 };
  await stop(page);
  assert.equal(page.audio.currentTime, 8.7);
  assert.equal(feedback(page).at(-1).restoreCompleted, true);
});
