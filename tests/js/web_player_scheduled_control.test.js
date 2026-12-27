'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPage, deferred } = require('./web_player_handoff_harness');

const contextId = 'source-context';

async function source(t) {
  const page = await createPage({ contextId, gesture: false });
  t.after(() => page.close());
  const feedback = [];
  const passive = [];
  const request = page.client.request.bind(page.client);
  page.client.request = async (action, payload, options) => {
    if (action === 'playback.update') {
      if (payload.origin === 'remoteCommand') feedback.push({ ...payload });
      else passive.push({ ...payload });
      return { payload: { appliedControlVersion: payload.appliedControlVersion } };
    }
    return request(action, payload, options);
  };
  page.push('playback.context.status', {
    playbackContext: {
      playbackContextId: contextId, authorityClientId: 'web-player-target',
      authorityDeviceSessionId: 'web-player-device:target', epoch: 1, version: 1,
      queueRevision: 1, controlVersion: 1, queueSongIds: ['song-1', 'song-2'],
      currentIndex: 0, trackId: 'song-1', positionMs: 1000, state: 'paused',
      serverUpdatedAtMs: page.now(),
    },
    deviceStates: [{ clientId: 'web-player-target', appliedControlVersion: 1 }],
  });
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'song-1');
  function command(action, controlVersion, fields = {}) {
    page.push(action, { playbackContextId: contextId, controlVersion,
      serverTimeMs: page.now(), effectiveAtServerMs: page.now() + 250, ...fields });
  }
  return { ...page, feedback, passive, command };
}

for (const paused of [false,true]) {
  test('an in-flight seek echo cannot invert paused=' + paused, async t => {
    const page = await source(t);
    page.audio.paused = paused;
    const sent = deferred();
    const request = page.client.request.bind(page.client);
    page.client.request = async (action, payload, options) => {
      if (action === 'playback.update' && payload.origin === 'remoteCommand') await sent.promise;
      return request(action, payload, options);
    };
    page.command('player.seek', 2, {positionMs:51300});
    await page.advance(250);
    page.push('playback.context.status', {
      playbackContext:{...page.client.cursor(contextId), playbackContextId:contextId, version:2,
        controlVersion:2, positionMs:51300, state:paused ? 'playing':'paused'},
      deviceStates:[{clientId:'web-player-target',appliedControlVersion:1}],
    });
    await page.flush();
    sent.resolve();
    await page.flush();
    assert.equal(page.audio.paused,paused);
    assert.equal(page.audio.currentTime,51.3);
    assert.equal(page.feedback[0].state,paused ? 'paused':'playing');
  });
}

test('queue sync waits for actual device confirmation before sending passive updates', async (t) => {
  const page = await source(t);
  const next = { ...page.client.cursor(contextId), playbackContextId: contextId,
    version: 2, controlVersion: 2, queueRevision: 2, currentIndex: 1, trackId: 'song-2' };
  page.passive.length = 0;
  const sequence = page.client.clientSeq;
  page.push('queue.context.sync', next);
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'song-2');
  assert.deepEqual(page.passive, []);
  assert.equal(page.client.clientSeq, sequence);
  page.push('playback.context.status', { playbackContext: next,
    deviceStates: [{ clientId: 'web-player-target', appliedControlVersion: 2 }] });
  await page.flush();
  assert.ok(page.passive.length > 0);
  assert.ok(page.passive.every((update) => update.appliedControlVersion === 2 && update.trackId === 'song-2'));
});

test('scheduled source actions change media and report the ordered versions only when eligible', async (t) => {
  const page = await source(t);
  page.command('player.play', 2, { positionMs: 2000 });
  page.command('player.pause', 3, { positionMs: 3000 });
  await page.advance(249);
  assert.equal(page.audio.playCalls, 0);
  assert.equal(page.audio.currentTime, 1);
  assert.deepEqual(page.feedback, []);
  await page.advance(1);
  assert.equal(page.audio.playCalls, 1);
  assert.equal(page.audio.paused, true);
  assert.equal(page.audio.currentTime, 3);
  assert.deepEqual(page.feedback.map((p) => [p.commandControlVersion, p.state]), [
    [2, 'playing'], [3, 'paused'],
  ]);
});

for (const reason of ['disconnect', 'settlement', 'context closed']) {
  test('queued source control cannot execute after ' + reason, async (t) => {
    const page = await source(t);
    page.command('player.play', 2, { positionMs: 2000 });
    if (reason === 'disconnect') page.client.disconnect();
    if (reason === 'settlement') page.push('playback.control.settled', {
      playbackContextId: contextId, commandControlVersion: 2, errorCode: 'execution_unknown',
    });
    if (reason === 'context closed') page.push('playback.context.closed', { playbackContextId: contextId });
    await page.advance(250);
    assert.equal(page.audio.playCalls, 0);
    assert.deepEqual(page.feedback, []);
  });
}

test('a source control delayed beyond tolerance reports failure without changing the media', async (t) => {
  const page = await source(t);
  page.command('player.seek', 2, { positionMs: 9000 });
  await page.advance(1251);
  assert.equal(page.audio.currentTime, 1);
  assert.equal(page.feedback[0].appliedControlVersion, 1);
  assert.deepEqual(page.feedback.map((p) => [p.executionStatus, p.errorCode]), [
    ['failed', 'effective_at_missed'],
  ]);
});

for (const [action, wasPlaying, expectedMs] of [
  ['player.play', false, 2150], ['player.pause', true, 2000],
  ['player.seek', true, 2150], ['player.seek', false, 2000],
  ['queue.playItem', false, 150],
]) {
  test(`a late ${action} on ${wasPlaying ? 'playing' : 'paused'} audio applies the target at the actual rate`, async (t) => {
    const page = await source(t);
    page.audio.paused = !wasPlaying;
    page.audio.playbackRate = 1.5;
    const fields = action === 'queue.playItem'
      ? { queueSongIds: ['song-1', 'song-2'], queueIndex: 1 } : { positionMs: 2000 };
    page.command(action, 2, fields);
    await page.advance(350);
    assert.equal(page.audio.currentTime, expectedMs / 1000);
    assert.equal(page.feedback[0].executionStatus, 'committed');
  });
}

test('unsynchronized source clock cannot run or report a scheduled command early', async (t) => {
  const page = await source(t);
  page.client.isClockSynchronized = () => false;
  page.command('player.play', 2, { positionMs: 1000 });
  await page.advance(249);
  assert.deepEqual(page.feedback, []);
  await page.advance(1);
  assert.equal(page.audio.playCalls, 0);
  assert.equal(page.feedback[0].errorCode, 'clock_unsynchronized');
});

test('a dependent source control waits for confirmation of the earlier track change', async (t) => {
  const page = await source(t);
  const confirmed = deferred();
  const request = page.client.request.bind(page.client);
  page.client.request = async (action, payload, options) => {
    const result = await request(action, payload, options);
    if (action === 'playback.update' && payload.commandControlVersion === 2) await confirmed.promise;
    return result;
  };
  page.command('queue.playItem', 2, { queueSongIds: ['song-1', 'song-2'], queueIndex: 1 });
  page.command('player.seek', 3, { positionMs: 8000, dependsOnControlVersion: 2 });
  await page.advance(250);
  assert.equal(page.audio.dataset.trackId, 'song-2');
  assert.equal(page.audio.currentTime, 0);
  assert.deepEqual(page.feedback.map((p) => p.commandControlVersion), [2]);
  confirmed.resolve();
  await page.flush();
  assert.equal(page.audio.currentTime, 8);
  assert.deepEqual(page.feedback.map((p) => p.commandControlVersion), [2, 3]);
});
