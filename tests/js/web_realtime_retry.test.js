'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { createPage } = require('./web_player_handoff_harness');

test('retry in the owning tab keeps the local track playing through context hydration', async (t) => {
  const page = await createPage({ contextId: 'ctx-local', gesture: false });
  t.after(() => page.close());
  const context = {
    playbackContextId: 'ctx-local', authorityClientId: 'web-player-target',
    authorityDeviceSessionId: 'web-player-device:target', queueSongIds: ['song-1'],
    currentIndex: 0, positionMs: 1000, state: 'playing',
    epoch: 1, version: 1, queueRevision: 1, controlVersion: 1,
  };
  page.push('playback.context.status', { playbackContext: context, deviceStates: [] });
  await page.flush();
  assert.equal(page.audio.dataset.trackId, 'song-1');
  assert.equal(page.audio.paused, false);
  const source = page.audio.src;
  page.audio.currentTime = 18;
  page.client.disconnect();
  const retry = page.document.getElementById('strict-retry-connection');
  assert.equal(retry.hidden, false);
  retry.dispatch('click');
  assert.equal(retry.hidden, true);
  assert.equal(page.client.connectCount, 2);

  page.client.options.onEvent({
    action: 'playback.context.status', requestId: 'retry-status',
    payload: {
      playbackContext: { ...context, state: 'paused', queueSongIds: ['song-2'], version: 2 },
      deviceStates: [],
    },
  });
  await page.flush();
  assert.equal(page.audio.src, source);
  assert.equal(page.audio.currentTime, 18);
  assert.equal(page.audio.paused, false);
  assert.equal(page.audio.playCalls, 1);
  retry.dispatch('click');
  assert.equal(page.client.connectCount, 2);

  page.loseOwnership();
  assert.equal(page.audio.paused, true);
  assert.equal(page.audio.src, '');
  assert.equal(retry.hidden, true);
  retry.dispatch('click');
  assert.equal(page.client.connectCount, 2);
});
