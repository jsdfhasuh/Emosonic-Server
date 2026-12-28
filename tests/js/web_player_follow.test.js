'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPage, deferred, prepare, commit } = require('./web_player_handoff_harness');

const own = {
  playbackContextId: 'local', authorityClientId: 'web-player-target',
  authorityDeviceSessionId: 'web-player-device:target',
  queueSongIds: ['a', 'b'], currentIndex: 1, trackId: 'b',
  epoch: 1, version: 7, controlVersion: 3, queueRevision: 2, state: 'paused', positionMs: 1000,
};
const source = {
  ...own, playbackContextId: 'source', authorityClientId: 'other',
  authorityDeviceSessionId: 'other-session', queueSongIds: ['c', 'd'], trackId: 'd', state: 'playing',
};

async function setup(t, extra = {}) {
  const options = { r20: true, contextId: 'local', canonical: { ...own }, profiles: { follow: true },
    gesture: false, ...extra };
  const page = await createPage(options);
  t.after(() => page.close());
  const node = (name) => page.document.getElementById('strict-' + name);
  const click = async name => { node(name).dispatch('click'); await page.flush(); };
  const status = (patch = {}, context = source) => ({
    playbackContext: context,
    deviceStates: [{
      clientId: 'other', deviceSessionId: 'other-session', trackId: 'd', appliedControlVersion: 3,
      state: 'playing', playbackRate: 1.5, positionMs: 1200, clientSeq: 2,
      positionSampledAtServerMs: page.now() - 700, serverUpdatedAtMs: page.now() - 400, ...patch,
    }],
  });
  const stopSnapshots = [];
  options.respond = ({ action, payload }, respond) => {
    if (action === 'follow.start') {
      const local = options.canonical;
      respond('system.ack', {
        action, status: 'active', sourcePlaybackContextId: 'source', suspendedPlaybackContextId: local.playbackContextId,
        suspendedAuthorityClientId: own.authorityClientId,
        suspendedAuthorityDeviceSessionId: own.authorityDeviceSessionId, suspendedEpoch: local.epoch,
        suspendedVersion: local.version, suspendedControlVersion: local.controlVersion,
        suspendedAppliedControlVersion: local.controlVersion,
        suspendedQueueRevision: local.queueRevision, ...options.badAck,
      });
    } else if (action === 'follow.stop') {
      stopSnapshots.push([page.audio.dataset.trackId, page.audio.paused, page.audio.currentTime, page.audio.playbackRate]);
      if (!options.dropStop) respond('system.ack', { action });
    } else if (action === 'playback.context.status' && payload.playbackContextId === 'source') {
      if (options.sourceError) respond('system.error', { action, code: options.sourceError, playbackContextId: 'source' });
      else respond(action, status(options.sourceFact));
    } else if (action === 'playback.context.status' && options.localError) {
      respond('system.error', { action, code: options.localError, playbackContextId: 'local' });
    } else return false;
    return true;
  };
  page.client.options.onReady();
  await page.flush();
  if (!options.followLease) {
    page.audio.currentTime = 3.15;
    page.audio.playbackRate = 1.25;
    assert.equal(page.audio.dataset.trackId, 'b');
    assert.equal(page.snapshot().followLeaseKnown, true);
  }
  const updates = () => page.requests('playback.update').length;
  const updateCount = updates();
  const start = async () => {
    node('follow-source').value = 'source';
    await click('follow-start');
  };
  const stop = () => click('follow-stop');
  const push = async (changes, context) => {
    page.push('playback.context.status', status(changes, context));
    await page.flush();
  };
  return { ...page, options, click, node, start, stop, pushFact: push, stopSnapshots, updateCount, updates };
}

test('follow waits for media decoded after seeked, without leaving its lease', async t => {
  const p = await setup(t);
  await p.start();
  p.audio.seeking = true;
  await p.pushFact({positionMs:13000});
  p.audio.readyState = 1;
  p.audio.seeking = false;
  p.audio.dispatch('seeked');
  await p.flush();
  assert.equal(p.snapshot().followLeasePhase,'active');
  p.audio.readyState = 4;
  p.audio.dispatch('canplay');
  await p.flush();
  assert.equal(p.audio.paused,false);
  assert.equal(p.audio.currentTime,14.05);
  assert.equal(p.snapshot().followingContextId,'source');
  assert.deepEqual(p.stopSnapshots,[]);
});

test('follow-only negotiation, rate, sampled position, local controls and restore before stop', async t => {
  const p = await setup(t);
  assert.equal(p.client.registration.capabilities.effectiveAtPlayback, true);
  await p.start();
  assert.equal(p.snapshot().followLeasePhase, 'active');
  assert.equal(p.audio.dataset.trackId, 'd');
  assert.equal(p.audio.currentTime, 2.25);
  assert.equal(p.audio.playbackRate, 1.5);
  for (const name of ['prev', 'next', 'play', 'pause', 'progress', 'clear-queue', 'reset-device']) {
    assert.equal(p.node(name).disabled, true);
    await p.click(name);
  }
  assert.equal(p.audio.paused, false);
  await p.pushFact({ state: 'paused', positionMs: 2650, positionSampledAtServerMs: 1 });
  assert.equal(p.audio.currentTime, 2.65);
  await p.click('play');
  assert.equal(p.audio.paused, true);
  p.node('progress').value = '500';
  p.node('progress').dispatch('change');
  assert.equal(p.audio.currentTime, 2.65);
  p.node('volume').value = '20';
  p.node('volume').dispatch('input');
  assert.equal(p.audio.volume, 0.2);
  assert.equal(p.updates(), p.updateCount);
  await p.stop();
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
  assert.equal(p.snapshot().followingContextId, null);
  assert.equal(p.node('play').disabled, false);
  assert.equal(p.requests('playback.update').at(-1).payload.trackId, 'b');
});

test('source track selection publishes playback only with the new version and ignores its paused queue echo', async t => {
  const p = await setup(t);
  const prior = p.options.respond;
  p.options.respond = (message, respond) => {
    if (message.action !== 'queue.context.sync') return prior(message, respond);
    const context = p.options.canonical;
    // Queue sync has no transport intent. Its echo retains the previous paused state.
    Object.assign(context, { trackId: 'a', currentIndex: 0, state: 'paused', positionMs: 0,
      version: 8, controlVersion: 4, queueRevision: 3 });
    p.options.deviceState = { trackId: 'a', state: 'paused' };
    respond('system.ack', { action: message.action });
    p.push(message.action, context);
    return true;
  };
  await p.click('next');
  const updates = p.requests('playback.update').slice(p.updateCount);
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.dataset.trackId, 'a');
  assert.ok(updates.length > 0);
  assert.ok(updates.every(({ payload }) => payload.trackId === 'a'
    && payload.state === 'playing' && payload.appliedControlVersion === 4));
});

test('a local queue switch must settle before the user can start following', async t => {
  const p = await setup(t);
  const prior = p.options.respond;
  let finish;
  p.options.respond = (message, respond) => {
    if (message.action !== 'queue.context.sync') return prior(message, respond);
    finish = () => {
      Object.assign(p.options.canonical, { trackId: 'a', currentIndex: 0, state: 'playing',
        version: 8, controlVersion: 4, queueRevision: 3 });
      p.options.deviceState = { trackId: 'a', state: 'playing' };
      respond('system.ack', { action: message.action });
      p.push(message.action, p.options.canonical);
    };
    return true;
  };
  await p.click('next');
  assert.equal(p.node('follow-start').disabled, true);
  finish();
  await p.flush();
  assert.equal(p.node('follow-start').disabled, false);
  assert.equal(p.requests('follow.start').length, 0);
});

test('a clock step prompts a real ping before taking a new position, never a replay', async t => {
  const p = await setup(t);
  await p.click('play');
  const before = p.updates();
  const pings = p.requests('system.ping').length;
  const prior = p.options.respond;
  p.client.serverClockSample.serverTimeMs -= 2330;
  p.options.respond = (message, respond) => {
    if (message.action !== 'playback.update') return prior(message, respond);
    p.push(message.action, { ...message.payload, sourceClientId: own.authorityClientId, serverUpdatedAtMs: p.now() });
    p.audio.currentTime = 8;
    return true;
  };
  await p.tick(1000);
  const reports = p.requests('playback.update').slice(before).map(r => r.payload);
  assert.equal(p.requests('system.ping').length, pings + 1);
  assert.equal(reports.length, 2);
  assert.equal(reports[0].positionSampledAtServerMs, p.now() - 2330);
  assert.equal(reports[1].positionSampledAtServerMs, p.now());
  assert.equal(reports[1].positionMs, 8000);
  assert.ok(reports[1].clientSeq > reports[0].clientSeq);
  assert.equal(p.audio.paused, false);
});

test('slow progress ACK coalesces timer ticks and samples once at send time', async t => {
  const p = await setup(t);
  await p.click('play');
  const prior = p.options.respond;
  let release;
  p.options.respond = (message, respond) => {
    if (message.action !== 'playback.update' || release) return prior(message, respond);
    release = () => p.push(message.action, { ...message.payload, sourceClientId: own.authorityClientId });
    return true;
  };
  const count = p.updates();
  await p.tick(1000);
  for (let i = 0; i < 3; i++) {
    await p.advance(1000);
    await p.tick(1000);
  }
  assert.equal(p.updates(), count + 1);
  p.audio.currentTime = 7.5;
  release();
  await p.flush();
  assert.equal(p.updates(), count + 2);
  const last = p.requests('playback.update').at(-1).payload;
  assert.equal(last.positionMs, 7500);
  assert.equal(last.positionSampledAtServerMs, p.now());
  assert.equal(p.audio.paused, false);
});

test('only one follower poll waits and its late failure cannot displace newer progress', async t => {
  const p = await setup(t);
  await p.start();
  const prior = p.options.respond;
  const replies = [];
  p.options.respond = (message, respond) => {
    if (message.action !== 'playback.context.status' || message.payload.playbackContextId !== 'source') {
      return prior(message, respond);
    }
    replies.push(respond);
    return true;
  };
  await p.tick(1000);
  await p.tick(1000);
  assert.equal(replies.length, 1);
  await p.advance(800);
  p.push('playback.update', {
    playbackContextId: 'source', sourceClientId: 'other', deviceSessionId: 'other-session',
    origin: 'passive', trackId: 'd', state: 'playing', playbackRate: 1, positionMs: 2000,
    controlVersion: 3, appliedControlVersion: 3, clientSeq: 3,
    positionSampledAtServerMs: p.now(), serverUpdatedAtMs: p.now(),
  });
  await p.flush();
  replies[0]('system.error', { action: 'playback.context.status', code: 'unavailable' });
  await p.flush();
  await p.advance(2000);
  assert.equal(p.audio.paused, false);
  await p.advance(1);
  assert.equal(p.audio.paused, true);
  await p.stop();
  assert.equal(p.audio.dataset.trackId, 'b');
});

test('mirror EOF does not advance independently and idle holds the relationship', async t => {
  const p = await setup(t);
  await p.start();
  p.audio.ended = true;
  p.audio.paused = true;
  p.audio.dispatch('ended');
  await p.flush();
  assert.equal(p.audio.dataset.trackId, 'd');
  assert.equal(p.audio.paused, true);
  await p.pushFact({}, { ...source, state: 'idle', queueSongIds: [], version: 8 });
  assert.equal(p.audio.dataset.trackId, undefined);
  await p.advance(33000);
  assert.equal(p.snapshot().followLeasePhase, 'active');
  await p.pushFact({}, { ...source, version: 9 });
  assert.equal(p.audio.paused, false);
  assert.equal(p.updates(), p.updateCount);
});

for (const interrupt of ['disconnect', 'pause', 'stop']) {
  test('late source metadata cannot outlive ' + interrupt, async t => {
    const p = await setup(t);
    const wait = deferred();
    p.options.metaWait = wait;
    await p.start();
    p.options.metaWait = null;
    if (interrupt === 'disconnect') p.client.socket.disconnect();
    if (interrupt === 'pause') await p.pushFact({ state: 'paused', positionMs: 4200 });
    if (interrupt === 'stop') await p.stop();
    wait.resolve();
    await p.flush();
    assert.equal(p.audio.paused, true);
    assert.equal(p.audio.dataset.trackId, interrupt === 'pause' ? 'd' : 'b');
    assert.equal(p.audio.currentTime, interrupt === 'pause' ? 4.2 : 3.15);
  });
}

test('wrong session, unapplied version and stale query replies cannot extend the recovery window', async t => {
  const p = await setup(t, { sourceFact: { deviceSessionId: 'retired' } });
  await p.start();
  assert.equal(p.audio.dataset.trackId, 'b');
  await p.advance(10000);
  await p.pushFact({ appliedControlVersion: 2 });
  assert.equal(p.audio.dataset.trackId, 'b');
  await p.advance(19000);
  await p.pushFact({ positionSampledAtServerMs: p.now() - 5100 });
  assert.equal(p.stopSnapshots.length, 0);
  await p.advance(1001);
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('missing new playing samples expire but fresh pause cancels recovery', async t => {
  const p = await setup(t);
  await p.start();
  await p.advance(2001);
  assert.equal(p.audio.paused, true);
  await p.pushFact({ state: 'paused', positionMs: 3700 });
  await p.advance(31000);
  assert.equal(p.snapshot().followLeasePhase, 'active');
  assert.equal(p.audio.currentTime, 3.7);
  assert.equal(p.stopSnapshots.length, 0);
  p.push('playback.context.closed', { playbackContextId: 'source' });
  await p.flush();
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('a report between polls refreshes the actual source before the old sample expires', async t => {
  const p = await setup(t);
  const initial = p.now() - 936;
  p.options.sourceFact = { positionSampledAtServerMs: initial, playbackRate: 1 };
  await p.start();
  const { playCalls, pauseCalls } = p.audio;
  const report = { playbackContextId: 'source', sourceClientId: 'other', deviceSessionId: 'other-session',
    origin: 'passive', trackId: 'd', state: 'playing', controlVersion: 3, appliedControlVersion: 3 };
  const reads = () => p.requests('playback.context.status').filter(r => r.payload.playbackContextId === 'source').length;
  assert.equal(reads(), 1);
  await p.advance(120);
  p.audio.currentTime = 2.256;
  p.options.sourceFact = { positionSampledAtServerMs: initial + 1000, serverUpdatedAtMs: p.now(),
    playbackRate: 1, positionMs: 2200, clientSeq: 3 };
  const progress = { ...report, ...p.options.sourceFact };
  for (const mismatch of [{ deviceSessionId: 'retired' }, { playbackContextId: 'another' },
    { sourceClientId: 'another' }, { controlVersion: 4 }, { appliedControlVersion: 2 },
    { clientSeq: 2 }, { trackId: 'c' }, { origin: 'remoteCommand' }]) {
    p.push('playback.update', { ...progress, positionMs: 30000, ...mismatch });
  }
  await p.flush();
  assert.equal(p.audio.currentTime, 2.256);
  assert.equal(reads(), 1);
  p.push('playback.update', progress);
  await p.flush();
  // The next polling reply used to arrive 46 ms after this sample's deadline.
  await p.advance(1111 - 120);
  await p.pushFact({ positionSampledAtServerMs: initial, serverUpdatedAtMs: initial + 20 });
  assert.equal(reads(), 1);
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.pauseCalls, pauseCalls);
  assert.equal(p.audio.playCalls, playCalls);
  assert.equal(p.audio.currentTime, 2.256);
  assert.equal(p.snapshot().followLeasePhase, 'active');
  assert.equal(p.updates(), p.updateCount);
  await p.advance(p.options.sourceFact.positionSampledAtServerMs + 2000 - p.now());
  assert.equal(p.audio.paused, false);
  await p.advance(1);
  assert.equal(p.audio.paused, true);
});

test('progress received while loading the first mirror is not lost at the first expiry', async t => {
  const p = await setup(t);
  const initial = p.now() - 1042;
  p.options.sourceFact = { positionSampledAtServerMs: initial, serverUpdatedAtMs: initial + 19, playbackRate: 1 };
  const wait = deferred();
  p.options.metaWait = wait;
  await p.start();
  await p.advance(30);
  assert.equal(p.audio.paused, true);
  const report = {
    playbackContextId: 'source', sourceClientId: 'other', deviceSessionId: 'other-session',
    origin: 'passive', trackId: 'd', state: 'playing', controlVersion: 3, appliedControlVersion: 3,
    positionSampledAtServerMs: initial + 995, serverUpdatedAtMs: initial + 1024,
    clientSeq: 3, positionMs: 2195, playbackRate: 1,
  };
  p.push('playback.update', report);
  p.push('playback.update', { ...report, deviceSessionId: 'retired', positionMs: 30000 });
  await p.advance(49);
  wait.resolve();
  await p.flush();
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.currentTime, 2.321);
  const { playCalls, pauseCalls } = p.audio;
  await p.advance(984 - 79);
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.playCalls, playCalls);
  assert.equal(p.audio.pauseCalls, pauseCalls);
  assert.equal(p.audio.currentTime, 2.321);
  await p.advance(report.positionSampledAtServerMs + 2001 - p.now());
  assert.equal(p.audio.paused, true);
});

test('joining on an old first snapshot catches up once without renewing a duplicate', async t => {
  const p = await setup(t);
  p.options.sourceFact = { positionSampledAtServerMs: p.now() - 1042, serverUpdatedAtMs: p.now() - 1023 };
  await p.start();
  const reads = () => p.requests('playback.context.status').filter(r => r.payload.playbackContextId === 'source').length;
  assert.equal(reads(), 2);
  await p.advance(958);
  assert.equal(p.audio.paused, false);
  await p.advance(1);
  assert.equal(p.audio.paused, true);
  assert.equal(reads(), 2);
});

test('only a confirmed playing source can drive a seek between status polls', async t => {
  const p = await setup(t);
  const report = clientSeq => p.push('playback.update', {
    playbackContextId: 'source', sourceClientId: 'other', deviceSessionId: 'other-session',
    origin: 'passive', trackId: 'd', state: 'playing', controlVersion: 3, appliedControlVersion: 3,
    positionSampledAtServerMs: p.now(), serverUpdatedAtMs: p.now(), playbackRate: 1, positionMs: 30000, clientSeq,
  });
  await p.start();
  report(3);
  await p.flush();
  assert.equal(p.audio.currentTime, 30);
  assert.equal(p.audio.paused, false);
  await p.advance(500);
  await p.pushFact({ state: 'paused', positionMs: 31000, clientSeq: 4 });
  report(5);
  await p.flush();
  assert.equal(p.audio.currentTime, 31);
  assert.equal(p.audio.paused, true);
  assert.equal(p.snapshot().followLeasePhase, 'active');
  await p.stop();
  report(6);
  await p.flush();
  assert.equal(p.snapshot().followingContextId, null);
  assert.equal(p.audio.dataset.trackId, 'b');
});

test('replayed or incomplete events cannot renew an old sample or resume a stale mirror', async t => {
  const p = await setup(t);
  await p.start();
  const sampled = p.now() - 700;
  await p.advance(1000);
  const progress = {
    playbackContextId: 'source', sourceClientId: 'other', deviceSessionId: 'other-session',
    origin: 'passive', trackId: 'd', state: 'playing', playbackRate: 1, positionMs: 30000,
    controlVersion: 3, appliedControlVersion: 3, clientSeq: 3,
    positionSampledAtServerMs: p.now(), serverUpdatedAtMs: p.now(),
  };
  p.push('playback.update', { ...progress, positionSampledAtServerMs: sampled });
  p.push('playback.update', { ...progress, serverUpdatedAtMs: sampled });
  p.push('playback.update', { ...progress, controlVersion: undefined });
  await p.flush();
  assert.equal(p.audio.currentTime, 2.25);
  await p.advance(301);
  assert.equal(p.audio.paused, true);
  p.push('playback.update', progress);
  await p.flush();
  assert.equal(p.audio.currentTime, 2.25);
  assert.equal(p.audio.paused, true);
});

test('media failure restores the original task and releases only after successful restoration', async t => {
  const p = await setup(t);
  p.options.mediaFailure = true;
  await p.start();
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
  assert.equal(p.snapshot().followingContextId, null);
});

test('source status query failure enters bounded recovery', async t => {
  const p = await setup(t, { sourceError: 'conflict' });
  await p.start();
  assert.equal(p.snapshot().followLeasePhase, 'active');
  await p.advance(30001);
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('fresh source samples do not extend a stalled local load indefinitely', async t => {
  const p = await setup(t);
  p.options.metaWait = deferred();
  await p.start();
  for (let i = 0; i < 7; i += 1) {
    await p.advance(1000);
    await p.pushFact({ clientSeq: i + 3 });
  }
  await p.advance(1001);
  p.options.metaWait.resolve();
  await p.flush();
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
  assert.equal(p.audio.dataset.trackId, 'b');
});

test('confirmed closed local context discards old audio without writing it back', async t => {
  const p = await setup(t);
  await p.start();
  p.options.localError = 'context_closed';
  await p.stop();
  assert.equal(p.snapshot().contextId, null);
  assert.equal(p.audio.dataset.trackId, undefined);
  assert.equal(p.updates(), p.updateCount);
  assert.equal(p.stopSnapshots.length, 1);
});

test('unavailable local status keeps the fence and cannot send mirror updates', async t => {
  const p = await setup(t);
  await p.start();
  p.options.localError = 'conflict';
  await p.stop();
  p.audio.dispatch('play');
  await p.click('play');
  assert.equal(p.snapshot().followingContextId, 'source');
  assert.equal(p.stopSnapshots.length, 0);
  assert.equal(p.updates(), p.updateCount);
  assert.equal(p.audio.paused, true);
  p.options.localError = null;
  await p.stop();
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('advanced local version supersedes the frozen position', async t => {
  const p = await setup(t);
  await p.start();
  Object.assign(p.options.canonical, { version: 8, positionMs: 5000, playbackRate: 0.75 });
  await p.stop();
  assert.deepEqual(p.stopSnapshots, [['b', true, 5, 0.75]]);
});

test('closed-shape start ACK is required before touching audio', async t => {
  const p = await setup(t, { badAck: { unknown: true } });
  await p.start();
  assert.equal(p.audio.playCalls, 0);
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
  assert.equal(p.snapshot().followingContextId, null);
});

test('reload never restarts the mirror and preserves the saved task until cleanup', async t => {
  const p = await setup(t);
  await p.start();
  p.client.socket.disconnect();
  await p.flush();
  const reloaded = await setup(t, { store: p.store, followLease: {
    sourcePlaybackContextId: 'source', suspendedPlaybackContextId: 'local', phase: 'reconnectGrace',
  } });
  assert.equal(reloaded.snapshot().followLeasePhase, 'reconnectGrace');
  assert.equal(reloaded.audio.playCalls, 0);
  await reloaded.stop();
  assert.deepEqual(reloaded.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('lost stop acknowledgement preserves original playback and never restarts the mirror', async t => {
  const p = await setup(t, { dropStop: true });
  await p.click('play');
  await p.start();
  await p.stop();
  await p.advance(8001);
  assert.equal(p.audio.paused, true);
  assert.equal(p.snapshot().followingContextId, 'source');
  await p.pushFact({});
  assert.equal(p.audio.dataset.trackId, 'b');
  p.options.dropStop = false;
  await p.stop();
  assert.equal(p.stopSnapshots.length, 2);
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.currentTime, 3.15);
  assert.equal(p.requests('follow.start').length, 1);
});

test('source offline for 30 seconds is not healed by cached paused replies', async t => {
  const p = await setup(t);
  await p.start();
  p.push('device.list', { devices: [] });
  await p.flush();
  await p.advance(20000);
  await p.pushFact({ state: 'paused' });
  await p.advance(10001);
  assert.deepEqual(p.stopSnapshots, [['b', true, 3.15, 1.25]]);
});

test('old native play resolving after a new pause cannot restart the mirror', async t => {
  const p = await setup(t);
  p.options.playWait = deferred();
  await p.start();
  await p.pushFact({ state: 'paused', positionMs: 7500 });
  p.options.playWait.resolve();
  await p.flush();
  assert.equal(p.audio.paused, true);
  assert.equal(p.audio.currentTime, 7.5);
  assert.equal(p.updates(), p.updateCount);
});

test('after a completed Handoff, Follow restores local borrowed progress and retains the earlier queue', async t => {
  const p = await setup(t, { profiles: { handoff: true, follow: true } });
  await p.click('play');
  await p.click('pause');
  const prepared = prepare(p.now());
  p.push('playback.prepare', prepared);
  await p.flush();
  p.push('player.play', commit(prepared, p.now()));
  await p.advance(250);
  const borrowed = p.options.canonical = {
    ...own, playbackContextId: prepared.playbackContextId, queueSongIds: prepared.queueSongIds,
    trackId: 'song-1', currentIndex: 0, epoch: 2, version: 6, queueRevision: 1, controlVersion: 6,
    positionMs: 1000, state: 'playing',
  };
  p.push('playback.handoff.status', {
    playbackContextId: borrowed.playbackContextId, handoffId: prepared.handoffId, status: 'completed',
    newAuthorityClientId: own.authorityClientId, newAuthorityDeviceSessionId: own.authorityDeviceSessionId,
    controlVersion: 6,
  });
  p.push('playback.context.status', { playbackContext: borrowed });
  await p.flush();
  p.audio.currentTime = 9.1;
  await p.start();
  assert.equal(p.audio.dataset.trackId, 'd');
  await p.stop();
  assert.equal(p.audio.dataset.trackId, 'song-1');
  assert.equal(p.audio.paused, false);
  assert.equal(p.audio.currentTime, 9.1);
  const handoff = [...p.store.entries()].find(([key]) => key.startsWith('emosonic.webPlayer.handoff.v1.'));
  assert.deepEqual(JSON.parse(handoff[1]).original.queueSongIds, ['a', 'b']);
});
