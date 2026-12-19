'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPage, prepare, commit } = require('./web_player_handoff_harness');

function context(id, queue, index, state = 'paused') {
  return { playbackContextId: id, authorityClientId: 'web-player-target',
    authorityDeviceSessionId: 'web-player-device:target',
    queueSongIds: queue, currentIndex: index, trackId: queue[index], state, positionMs: 1000,
    epoch: 2, version: 6, queueRevision: 1, controlVersion: 6 };
}

function record(page) {
  const item = [...page.store].find(([key]) => key.startsWith('emosonic.webPlayer.handoff.v1.'));
  return item ? JSON.parse(item[1]) : null;
}

async function initial(t, state = 'paused', settings = {}) {
  const canonical = context('A', ['a0', 'a1', 'a2'], 1, state);
  const options = { r20: true, contextId: 'A', canonical, ...settings };
  const page = await createPage(options);
  t.after(() => page.close());
  assert.equal(page.client.registration.handoffRestoreVersion, 1);
  page.push('playback.context.status', { playbackContext: canonical,
    deviceStates: [{ clientId: 'web-player-target', appliedControlVersion: 6 }] });
  await page.flush();
  page.audio.currentTime = 3.1;
  page.audio.playbackRate = 1.25;
  return { page, options };
}

async function begin(page, id) {
  const frozen = { ...prepare(page.now()), playbackContextId: id, prepareId: 'prepare-' + id,
    handoffId: 'handoff-' + id, queueSongIds: [id + '0', id + '1'], currentIndex: 1, trackId: id + '1' };
  page.push('playback.prepare', frozen);
  await page.flush();
  assert.equal(page.requests('playback.ready').at(-1)?.payload.ready, true);
  return frozen;
}

async function take(page, options, id, confirm = true) {
  const frozen = await begin(page, id);
  page.push('player.play', commit(frozen, page.now()));
  await page.advance(250);
  assert.equal(page.requests('playback.handoff.complete').at(-1)?.payload.playbackContextId, id);
  options.canonical = context(id, frozen.queueSongIds, frozen.currentIndex, 'playing');
  if (!confirm) return;
  page.push('playback.handoff.status', { playbackContextId: id, handoffId: frozen.handoffId,
    status: 'completed', controlVersion: 6, newAuthorityClientId: 'web-player-target',
    newAuthorityDeviceSessionId: frozen.deviceSessionId });
  page.push('playback.context.status', { playbackContext: options.canonical });
  await page.flush();
  assert.equal(page.snapshot().contextId, id);
}

for (const state of ['playing', 'paused', 'stopped']) {
  test('manual end restores original ' + state + ' queue, position and rate', async (t) => {
    const { page, options } = await initial(t, state, { closedFirst: state === 'paused' });
    await take(page, options, 'B');
    assert.doesNotMatch(JSON.stringify(record(page)), /http|streamUrl|credential/);
    assert.equal(record(page).original.positionMs, 3100);
    page.document.getElementById('strict-pause').dispatch('click');
    await page.flush();
    assert.equal(page.snapshot().contextId, 'B');
    assert.equal(record(page).borrowed, 'B');
    page.document.getElementById('strict-clear-queue').dispatch('click');
    await page.flush();
    assert.deepEqual(page.requests('playback.context.close')[0].payload, {
      playbackContextId: 'B', expectedEpoch: 2, baseVersion: 6,
    });
    assert.equal(page.requests('playback.context.ensure').length, 1);
    assert.deepEqual(page.requests('playback.context.ensure')[0].payload, {
      queueSongIds: ['a0', 'a1', 'a2'], currentIndex: 1, positionMs: 3100, state,
      deviceSessionId: 'web-player-device:target',
    });
    assert.equal(page.snapshot().contextId, 'restored-context');
    assert.equal(page.audio.dataset.trackId, state === 'stopped' ? undefined : 'a1');
    assert.equal(page.snapshot().playbackState, state);
    assert.equal(page.audio.paused, state !== 'playing');
    assert.equal(page.audio.playbackRate, 1.25);
    assert.equal(page.requests('playback.update').at(-1).payload.positionMs, 3100);
    assert.equal(record(page), null);
  });
}

test('a confirmed forward release restores A exactly once even if the release is replayed', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  options.canonical = null;
  const release = { playbackContextId: 'B', instruction: 'pause', newAuthorityClientId: 'phone',
    newAuthorityDeviceSessionId: 'phone-session', handoffId: 'to-phone', controlVersion: 7 };
  page.push('playback.context.status', { playbackContext: { ...context('B', ['B0', 'B1'], 1, 'playing'),
    authorityClientId: 'phone', authorityDeviceSessionId: 'phone-session', controlVersion: 7, epoch: 3, version: 7 } });
  page.push('playback.handoff.release', release);
  await page.flush();
  page.push('playback.handoff.release', release);
  await page.flush();
  assert.equal(page.client.subscriptions.has('B'), false);
  assert.equal(page.requests('playback.context.ensure').length, 1);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(record(page), null);
});

test('failed EOF close leaves the borrowed task intact and allows a versioned manual retry', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  options.rejectClose = true;
  options.canonical.version = 8;
  page.audio.ended = true;
  page.audio.paused = true;
  page.audio.dispatch('ended');
  await page.flush();
  assert.equal(record(page).borrowed, 'B');
  assert.equal(page.requests('playback.context.ensure').length, 0);
  options.rejectClose = false;
  page.document.getElementById('strict-clear-queue').dispatch('click');
  await page.flush();
  assert.equal(page.requests('playback.context.close').at(-1).payload.baseVersion, 8);
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(record(page), null);
});

test('release to idle restores an empty task without stale source media', async (t) => {
  const options = { r20: true };
  const page = await createPage(options);
  t.after(() => page.close());
  await take(page, options, 'B');
  options.canonical = null;
  page.push('playback.context.closed', { playbackContextId: 'B' });
  await page.flush();
  assert.deepEqual(page.requests('playback.context.ensure').at(-1).payload,
    { deviceSessionId: 'web-player-device:target', queueSongIds: [], state: 'idle', positionMs: 0 });
  assert.equal(page.audio.dataset.trackId, undefined);
  assert.equal(page.snapshot().playbackState, 'idle');
  assert.equal(record(page), null);
});

test('failed C start restores B only after cancellation and keeps the first snapshot', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  page.document.getElementById('strict-pause').dispatch('click');
  await page.flush();
  const frozen = await begin(page, 'C');
  options.playFailure = true;
  page.push('player.play', commit(frozen, page.now()));
  await page.advance(250);
  assert.equal(page.requests('playback.handoff.cancel').length, 1);
  assert.equal(page.audio.dataset.trackId, 'B1');
  assert.equal(page.snapshot().playbackState, 'paused');
  assert.equal(record(page).original.playbackContextId, 'A');
  assert.equal(record(page).borrowed, 'B');
});

test('a failed durable save does not replace the physical source', async (t) => {
  const { page } = await initial(t, 'playing', { saveFailure: true });
  page.push('playback.prepare', prepare(page.now()));
  await page.flush();
  assert.equal(page.requests('playback.ready').at(-1).payload.errorCode, 'restore_failed');
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.paused, false);
  assert.equal(page.audio.currentTime, 3.1);
  assert.equal(record(page), null);
});

test('failed C restores paused B, successful D ignores late events and EOF goes straight to A', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  page.audio.currentTime = 8.5;
  page.document.getElementById('strict-pause').dispatch('click');
  await page.flush();
  const p = await begin(page, 'C');
  assert.equal(record(page).original.playbackContextId, 'A');
  assert.equal(record(page).rollback.positionMs, 8500);
  page.push('playback.handoff.cancel', { playbackContextId: 'C', handoffId: p.handoffId, reason: 'user' });
  await page.flush();
  assert.equal(page.snapshot().contextId, 'B');
  assert.equal(page.audio.dataset.trackId, 'B1');
  assert.equal(page.audio.currentTime, 8.5);
  assert.equal(page.audio.paused, true);
  assert.equal(record(page).borrowed, 'B');
  await take(page, options, 'D');
  assert.equal(record(page).rollback, undefined);
  assert.equal(record(page).original.playbackContextId, 'A');
  page.push('playback.context.closed', { playbackContextId: 'B' });
  for (const [id, version] of [['B', 8], ['D', 6], ['D', 5]]) {
    page.push('playback.handoff.release', { playbackContextId: id, instruction: 'pause',
      newAuthorityClientId: 'other', newAuthorityDeviceSessionId: 'other-device', controlVersion: version });
  }
  page.audio.dispatch('ended');
  await page.flush();
  assert.equal(page.audio.paused, false);
  assert.equal(page.client.subscriptions.has('D'), true);
  assert.equal(page.snapshot().contextId, 'D');
  assert.equal(page.requests('playback.context.close').length, 0);
  page.audio.ended = true;
  page.audio.paused = true;
  page.audio.dispatch('ended');
  await page.flush();
  assert.equal(page.requests('playback.context.close').at(-1).payload.playbackContextId, 'D');
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(page.audio.currentTime, 3.1);
  assert.equal(record(page), null);
});

for (const winner of ['B', 'C', 'other']) {
  test('restart during replacement honors authoritative binding ' + winner, async (t) => {
    const { page, options } = await initial(t);
    await take(page, options, 'B');
    page.audio.currentTime = 7;
    if (winner === 'C') await take(page, options, 'C', false);
    else await begin(page, 'C');
    if (winner === 'other') options.canonical = context('other', ['x'], 0);
    page.close();
    const next = await createPage({ ...options, contextId: undefined, store: page.store, gesture: false });
    t.after(() => next.close());
    next.client.options.onReady();
    await next.flush();
    assert.equal(next.snapshot().contextId, winner);
    assert.equal(next.audio.dataset.trackId, winner === 'other' ? 'x' : winner + '1');
    if (winner === 'B') assert.equal(next.audio.currentTime, 7);
    if (winner === 'other') assert.equal(record(next), null);
    else assert.equal(record(next).borrowed, winner);
    assert.equal(next.requests('playback.context.ensure').length, 0);
  });
}

test('a newer physical pause survives restart even when the context still says playing', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  page.close();
  const next = await createPage({ ...options, contextId: undefined, store: page.store, gesture: false,
    deviceState: { trackId: 'B1', state: 'paused', positionMs: 15000, playbackRate: 1.5 } });
  t.after(() => next.close());
  next.client.options.onReady();
  await next.flush();
  assert.equal(next.audio.paused, true);
  assert.equal(next.audio.currentTime, 15);
  assert.equal(next.audio.playbackRate, 1.5);
  assert.equal(record(next).borrowed, 'B');
});

test('proof without ACK keeps the actual playing source when ownership is confirmed on reconnect', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B', false);
  const count = page.audio.playCalls;
  page.audio.currentTime = 6;
  page.client.disconnect();
  page.client.connect();
  page.client.options.onReady();
  await page.flush();
  assert.equal(page.snapshot().contextId, 'B');
  assert.equal(page.audio.playCalls, count);
  assert.equal(page.audio.currentTime, 6);
  assert.equal(page.audio.paused, false);
  assert.equal(record(page).borrowed, 'B');
});

test('a lost restore confirmation retains the snapshot across restart until an actual update', async (t) => {
  const { page, options } = await initial(t);
  await take(page, options, 'B');
  options.canonical = null;
  options.confirmUpdate = false;
  page.push('playback.context.closed', { playbackContextId: 'B' });
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'a1');
  assert.equal(record(page).restoring, true);
  page.close();
  const next = await createPage({ ...options, contextId: undefined, store: page.store, confirmUpdate: true, gesture: false });
  t.after(() => next.close());
  next.client.options.onReady();
  await next.flush();
  assert.equal(next.audio.playbackRate, 1.25);
  assert.equal(next.audio.currentTime, 3.1);
  assert.equal(record(next), null);
  assert.equal(next.requests('playback.context.ensure').length, 0);
});
