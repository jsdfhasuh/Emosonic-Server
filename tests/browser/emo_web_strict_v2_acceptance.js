'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { chromium, firefox } = require('playwright');

const ROOT = path.resolve(__dirname, '..', '..');
const PORT = Number(process.env.EMO_BROWSER_PORT || 5081);
const BASE_URL = `http://127.0.0.1:${PORT}`;
const PYTHON = process.env.PYTHON || 'python';
const FOLLOW_RECOVERY_ONLY = process.env.EMO_BROWSER_FOLLOW_RECOVERY_ONLY === '1';
const TEST_SERVER_BUILD_COMMIT = 'e'.repeat(40);
const STATE_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'emosonic-web-strict-v2-'));
const serverLogs = [];

function logStep(step) {
  process.stdout.write(`[browser-acceptance] ${step}\n`);
}

function observePageErrors(page, label, errors) {
  page.on('pageerror', (error) => {
    const detail = {
      page: label,
      message: error.message,
      stack: error.stack || null,
    };
    errors.push(detail);
    logStep(`page error on ${label}: ${error.message}`);
  });
}

function startServer() {
  const child = spawn(PYTHON, [
    'script/serve_emo_web_strict_v2_acceptance.py',
    '--state-dir',
    STATE_DIR,
    '--port',
    String(PORT),
  ], {
    cwd: ROOT,
    env: {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      EMO_SERVER_BUILD_COMMIT: process.env.EMO_SERVER_BUILD_COMMIT
        || TEST_SERVER_BUILD_COMMIT,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  for (const stream of [child.stdout, child.stderr]) {
    stream.on('data', (chunk) => {
      serverLogs.push(chunk.toString());
      if (serverLogs.length > 200) serverLogs.shift();
    });
  }
  return child;
}

async function stopServer(child) {
  if (!child || child.exitCode !== null) return;
  child.kill('SIGTERM');
  await Promise.race([
    new Promise((resolve) => child.once('exit', resolve)),
    new Promise((resolve) => setTimeout(resolve, 5000)),
  ]);
  if (child.exitCode === null) child.kill('SIGKILL');
}

async function waitForServer(timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const status = await new Promise((resolve, reject) => {
        const request = http.get(`${BASE_URL}/user/login`, (response) => {
          response.resume();
          resolve(response.statusCode);
        });
        request.setTimeout(1000, () => request.destroy(new Error('timeout')));
        request.on('error', reject);
      });
      if (status < 500) return;
    } catch (error) {
      // The server is still starting.
    }
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
  throw new Error(`Acceptance server did not start:\n${serverLogs.join('').slice(-4000)}`);
}

async function login(page) {
  await page.goto(`${BASE_URL}/user/login`, { waitUntil: 'domcontentloaded' });
  await page.locator('input[name="user"]').fill('alice');
  await page.locator('input[name="password"]').fill('Alic3');
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
    page.locator('button[type="submit"]').click(),
  ]);
}

async function waitReady(page, selector, label = selector) {
  try {
    await page.waitForFunction((id) => document.querySelector(id)?.textContent === 'ready', selector, {
      timeout: 30000,
    });
  } catch (error) {
    const detail = await page.evaluate((id) => ({
      state: document.querySelector(id)?.textContent || null,
      playerError: document.querySelector('#strict-player-error')?.textContent || null,
      controlError: document.querySelector('#strict-control-error')?.textContent || null,
      url: location.href,
    }), selector).catch(() => ({ url: page.url() }));
    throw new Error(`${label} did not reach ready: ${JSON.stringify(detail)}`);
  }
  await page.waitForFunction(() => Boolean(window.__emoStrictV2Acceptance), null, {
    timeout: 10000,
  });
}

async function openStrictPage(page, route, stateSelector, label) {
  await login(page);
  await page.goto(`${BASE_URL}${route}`, { waitUntil: 'domcontentloaded' });
  await waitReady(page, stateSelector, label);
}

async function acceptanceSnapshot(page) {
  return page.evaluate(() => window.__emoStrictV2Acceptance.snapshot());
}

async function clickEnabled(page, selector) {
  await page.waitForFunction((value) => {
    const element = document.querySelector(value);
    return Boolean(element && !element.disabled);
  }, selector, { timeout: 15000 });
  await page.locator(selector).evaluate((element) => element.click());
}

async function startHandoffTo(control, targetClientId) {
  await control.waitForFunction((clientId) => (
    Array.from(document.querySelectorAll('#strict-handoff-target option'))
      .some((option) => option.value === clientId)
  ), targetClientId, { timeout: 15000 });
  await control.evaluate((clientId) => {
    const select = document.querySelector('#strict-handoff-target');
    const button = document.querySelector('#strict-handoff-start');
    select.value = clientId;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    if (button.disabled) throw new Error('Handoff start remained disabled');
    button.click();
  }, targetClientId);
}

async function startFollowTo(player, sourceContextId) {
  await player.waitForFunction((contextId) => (
    Array.from(document.querySelectorAll('#strict-follow-source option'))
      .some((option) => option.value === contextId)
  ), sourceContextId, { timeout: 15000 });
  await player.evaluate((contextId) => {
    const select = document.querySelector('#strict-follow-source');
    const button = document.querySelector('#strict-follow-start');
    select.value = contextId;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    if (button.disabled) throw new Error('Follow start remained disabled');
    button.click();
  }, sourceContextId);
}

async function runBroadcastMutation(control, selector, action, priorVersion) {
  const before = await acceptanceSnapshot(control);
  const requester = await control.evaluate(() => window.__emoStrictV2Acceptance.clientId);
  const version = before.controlVersion + 1;
  const contextId = before.selectedContextId;
  const expectedState = action === 'player.seek' ? before.broadcastState
    : action === 'player.play' ? 'playing' : 'paused';
  await clickEnabled(control, selector);
  await waitUntil(async () => {
    const transaction = await control.evaluate(async ({ contextId, version }) => {
      const path = '/emo/web-strict-v2-acceptance-state/transaction/'
        + encodeURIComponent(contextId) + '/' + version;
      const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) throw new Error('Transaction query failed: ' + response.status);
      return (await response.json()).transaction;
    }, { contextId, version });
    if (!transaction || transaction.status === 'pending') return false;
    assert.equal(transaction.action, action, JSON.stringify(transaction));
    assert.equal(transaction.requestingClientId, requester);
    assert.equal(transaction.authorityClientId, before.authorityClientId);
    assert.equal(transaction.authorityDeviceSessionId, before.authorityDeviceSessionId);
    assert.equal(transaction.commandControlVersion, version);
    assert.equal(transaction.status, 'committed', JSON.stringify(transaction));
    assert.equal(transaction.appliedControlVersion, version);
    return true;
  }, action + ' transaction ' + version + ' to commit');

  await control.waitForFunction(({ id, device, state, version, revision }) => {
    const current = window.__emoStrictV2Acceptance.snapshot();
    const source = current.authorityDeviceState;
    return !current.broadcastBusy && current.broadcastId === id
      && current.broadcastRevision > revision
      && current.broadcastState === state && source?.state === state
      && source.deviceSessionId === device
      && current.sourceControlVersion >= version
      && source.appliedControlVersion === current.sourceControlVersion;
  }, {
    id: before.broadcastId, device: before.authorityDeviceSessionId, state: expectedState,
    version, revision: priorVersion,
  }, { timeout: 15000 });
  return (await acceptanceSnapshot(control)).broadcastRevision;
}

async function addTracks(page, count) {
  await page.waitForSelector('#strict-search-results li button', { timeout: 15000 });
  for (let index = 0; index < count; index += 1) {
    await page.locator('#strict-search-results li button').nth(index).click();
    await page.waitForTimeout(150);
  }
  await page.waitForFunction(
    (expected) => document.querySelectorAll('#strict-player-queue li').length === expected,
    count,
    { timeout: 15000 },
  );
  await page.waitForFunction(() => (
    window.__emoStrictV2Acceptance.snapshot().contextId
  ), null, { timeout: 15000 });
}

async function selectControlPlayer(control, clientId) {
  await control.waitForFunction((value) => (
    Array.from(document.querySelectorAll('#strict-device-list .strict-device'))
      .some((button) => button.textContent.includes(value))
  ), clientId, { timeout: 20000 });
  const device = control.locator('#strict-device-list .strict-device').filter({ hasText: clientId });
  await device.evaluate((button) => button.click());
  await waitUntil(async () => {
    const [snapshot, bindings] = await Promise.all([
      acceptanceSnapshot(control), contextBindings(control),
    ]);
    const binding = bindings.find((row) => (
      row.clientId === clientId && row.deviceSessionId === snapshot.authorityDeviceSessionId
    ));
    return binding && snapshot.authorityClientId === clientId
      && snapshot.selectedClientId === clientId
      && snapshot.selectedContextId === binding.playbackContextId
      && Number.isInteger(snapshot.controlVersion);
  }, 'selected player Context and authority');
}

async function waitHandoff(control, status, previousHandoffId = null) {
  try {
    await control.waitForFunction((previous) => {
      const snapshot = window.__emoStrictV2Acceptance.snapshot();
      return ['completed', 'failed', 'cancelled', 'timedOut'].includes(snapshot.handoffStatus)
        && (!previous || snapshot.handoffId !== previous);
    }, previousHandoffId, { timeout: 20000 });
  } catch (error) {
    throw new Error(`Handoff did not become terminal: ${JSON.stringify({
      expected: status,
      previousHandoffId,
      snapshot: await acceptanceSnapshot(control),
      summary: await control.textContent('#strict-handoff-summary'),
      error: await control.textContent('#strict-control-error'),
    })}`);
  }
  const snapshot = await acceptanceSnapshot(control);
  assert.equal(
    snapshot.handoffStatus,
    status,
    JSON.stringify({
      snapshot,
      summary: await control.textContent('#strict-handoff-summary'),
      error: await control.textContent('#strict-control-error'),
    }),
  );
  return snapshot;
}

async function contextBindings(page) {
  return page.evaluate(async () => {
    const response = await fetch('/emo/web-context-bindings', {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    return (await response.json()).bindings;
  });
}

async function followLease(page) {
  return page.evaluate(async () => {
    const acceptance = window.__emoStrictV2Acceptance;
    const query = new URLSearchParams({
      clientId: acceptance.clientId,
      deviceSessionId: acceptance.deviceSessionId,
    });
    const response = await fetch(`/emo/web-follow-lease?${query.toString()}`, {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    if (!response.ok) throw new Error(`Follow lease query failed (${response.status})`);
    return (await response.json()).lease;
  });
}

async function verifyFollowReloadCleanup(player, sourceContextId, restartServerForRecovery) {
  await player.locator('#strict-follow-refresh').click();
  await startFollowTo(player, sourceContextId);
  await player.waitForFunction((contextId) => (
    window.__emoStrictV2Acceptance.snapshot().followingContextId === contextId
    && !document.querySelector('#strict-player-audio').paused
  ), sourceContextId, { timeout: 15000 });
  const leaseBeforeReload = await followLease(player);
  assert.equal(leaseBeforeReload.sourcePlaybackContextId, sourceContextId);
  assert.equal(leaseBeforeReload.phase, 'active');

  await restartServerForRecovery();
  await player.reload({ waitUntil: 'domcontentloaded' });
  await waitReady(player, '#strict-connection-state');
  await player.waitForFunction((contextId) => {
    const acceptance = window.__emoStrictV2Acceptance.snapshot();
    const stop = document.querySelector('#strict-follow-stop');
    const audioElement = document.querySelector('#strict-player-audio');
    return acceptance.followingContextId === contextId
      && acceptance.followLeaseKnown
      && stop
      && !stop.disabled
      && audioElement.paused;
  }, sourceContextId, { timeout: 15000 });
  const recoveredFollow = await acceptanceSnapshot(player);
  assert.equal(recoveredFollow.followLeasePhase, 'reconnectGrace');
  assert.match(
    await player.textContent('#strict-follow-state'),
    /recovery pending|cleanup required/,
  );
  await clickEnabled(player, '#strict-follow-stop');
  await player.waitForFunction(() => (
    window.__emoStrictV2Acceptance.snapshot().followingContextId === null
  ), null, { timeout: 15000 });
  await waitUntil(async () => (await followLease(player)) === null, 'Follow lease removal');
  return recoveredFollow;
}

async function acceptanceServerState(page) {
  return page.evaluate(async () => {
    const response = await fetch('/emo/web-strict-v2-acceptance-state', {
      credentials: 'same-origin',
      cache: 'no-store',
    });
    return response.json();
  });
}

async function waitUntil(check, description) {
  const deadline = Date.now() + 20000;
  do {
    if (await check()) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  } while (Date.now() < deadline);
  throw new Error('Timed out waiting for ' + description);
}

async function waitPlayerClocks(...players) {
  await waitUntil(async () => {
    const ready = await Promise.all(players.map((page) => page.evaluate(
      () => window.__emoStrictV2Acceptance.refreshClock(),
    )));
    return ready.every(Boolean);
  }, 'players to synchronize with the acceptance server');
}

async function waitAuthority(page, identity, playbackContextId) {
  await waitUntil(async () => (await contextBindings(page)).some((row) => (
    row.playbackContextId === playbackContextId && row.clientId === identity.clientId
      && row.deviceSessionId === identity.deviceSessionId
  )), 'authority binding for ' + playbackContextId);
}

async function waitPlayingAuthority(control, afterControlVersion = -1) {
  await control.waitForFunction((previousVersion) => {
    const snapshot = window.__emoStrictV2Acceptance.snapshot();
    const reported = snapshot.authorityDeviceState;
    return document.querySelector('#strict-selected-state')?.textContent === 'playing'
      && reported?.state === 'playing'
      && reported.deviceSessionId === snapshot.authorityDeviceSessionId
      && snapshot.controlVersion > previousVersion
      && reported.appliedControlVersion === snapshot.controlVersion
      // The source and acceptance server share the localhost clock.
      && Date.now() - Math.min(reported.serverUpdatedAtMs, reported.positionSampledAtServerMs) < 1000;
  }, afterControlVersion, { timeout: 15000 });
}

async function waitPlayerContext(page, playbackContextId) {
  await page.waitForFunction((id) => window.__emoStrictV2Acceptance.snapshot().contextId === id,
    playbackContextId, { timeout: 15000 });
}

async function run() {
  let server = startServer();
  let chromiumBrowser;
  let firefoxBrowser;
  const pageErrors = [];
  const completedSteps = [];
  try {
    await waitForServer();
    chromiumBrowser = await chromium.launch({
      headless: true,
      args: ['--autoplay-policy=user-gesture-required'],
    });
    firefoxBrowser = await firefox.launch({
      headless: true,
      firefoxUserPrefs: { 'media.autoplay.default': 1 },
    });

    const playerOneContext = await chromiumBrowser.newContext();
    const playerTwoContext = await firefoxBrowser.newContext();
    const mobileControlContext = await chromiumBrowser.newContext({
      viewport: { width: 390, height: 844 },
      userAgent: 'EmoSonicAcceptanceMobile/1.0',
      isMobile: true,
      hasTouch: true,
    });
    const playerOne = await playerOneContext.newPage();
    const playerTwo = await playerTwoContext.newPage();
    const control = await mobileControlContext.newPage();
    observePageErrors(playerOne, 'Chromium player', pageErrors);
    observePageErrors(playerTwo, 'Firefox player', pageErrors);
    observePageErrors(control, 'mobile Chromium control', pageErrors);

    logStep('open Chromium player, Firefox player, and mobile Chromium control');
    await openStrictPage(playerOne, '/player', '#strict-connection-state', 'Chromium player');
    await openStrictPage(playerTwo, '/player', '#strict-connection-state', 'Firefox player');
    await openStrictPage(control, '/control', '#strict-control-connection', 'mobile Chromium control');
    const [playerOneIdentity, playerTwoIdentity, controlIdentity] = await Promise.all([
      playerOne.evaluate(() => ({
        clientId: window.__emoStrictV2Acceptance.clientId,
        deviceSessionId: window.__emoStrictV2Acceptance.deviceSessionId,
      })),
      playerTwo.evaluate(() => ({
        clientId: window.__emoStrictV2Acceptance.clientId,
        deviceSessionId: window.__emoStrictV2Acceptance.deviceSessionId,
      })),
      control.evaluate(() => ({
        clientId: window.__emoStrictV2Acceptance.clientId,
        deviceSessionId: window.__emoStrictV2Acceptance.deviceSessionId,
      })),
    ]);
    assert.notEqual(playerOneIdentity.clientId, playerTwoIdentity.clientId);
    const mobileLayout = await control.evaluate(() => ({
      innerWidth: window.innerWidth,
      scrollWidth: document.documentElement.scrollWidth,
      offenders: Array.from(document.querySelectorAll('body *'))
        .map((element) => ({
          tag: element.tagName,
          id: element.id || null,
          className: typeof element.className === 'string' ? element.className : null,
          right: Math.round(element.getBoundingClientRect().right),
          width: Math.round(element.getBoundingClientRect().width),
        }))
        .filter((item) => item.right > window.innerWidth + 2)
        .sort((left, right) => right.right - left.right)
        .slice(0, 12),
    }));
    assert.ok(
      mobileLayout.scrollWidth <= mobileLayout.innerWidth + 2,
      JSON.stringify(mobileLayout),
    );
    completedSteps.push('chromium-firefox-mobile-bootstrap');

    logStep('select an online player with its startup idle Context');
    await control.waitForFunction((clientId) => (
      document.querySelector('#strict-device-list')?.textContent.includes(clientId)
    ), playerOneIdentity.clientId, { timeout: 20000 });
    await selectControlPlayer(control, playerOneIdentity.clientId);
    const idleBinding = (await contextBindings(control))
      .find((candidate) => candidate.clientId === playerOneIdentity.clientId);
    assert.ok(idleBinding, `No startup idle Context for ${playerOneIdentity.clientId}`);
    const selectedControlSnapshot = await acceptanceSnapshot(control);
    assert.equal(
      selectedControlSnapshot.selectedContextId,
      idleBinding.playbackContextId,
      JSON.stringify({
        snapshot: selectedControlSnapshot,
        idleBinding,
        bindings: await contextBindings(control),
        devices: await control.locator('#strict-device-list').textContent(),
        contextError: await control.textContent('#strict-control-error'),
        contextSummary: await control.textContent('#strict-selected-context'),
        server: await acceptanceServerState(control),
      }),
    );
    assert.equal(await control.locator('#strict-context-empty').isVisible(), false);
    assert.equal(await control.locator('#strict-context-active').isVisible(), true);
    assert.match(await control.textContent('#strict-queue-summary'), /0/);
    assert.equal(await control.locator('[data-control="player.play"]').isDisabled(), true);
    completedSteps.push('startup-idle-context');

    logStep('isolate a delayed library search and draft when changing players');
    await control.locator('#strict-library-query').fill('Strict One');
    await control.locator('#strict-library-search button').click();
    await control.waitForFunction(() => document.querySelector('#strict-library-results').options.length === 1);
    await control.locator('#strict-library-add').click();
    const searchPattern = '**/player/search?q=previous-selection';
    let holdSearch;
    const oldSearch = new Promise(resolve => { holdSearch = resolve; });
    await control.route(searchPattern, holdSearch);
    await control.locator('#strict-library-query').fill('previous-selection');
    await control.locator('#strict-library-search button').click();
    const oldRoute = await oldSearch;
    await selectControlPlayer(control, playerTwoIdentity.clientId);
    await Promise.all([
      control.waitForResponse(response => response.url().endsWith('/player/search?q=previous-selection')),
      oldRoute.fulfill({ status: 503, body: '' }),
    ]);
    // Let fetch resolve and its error handler render before inspecting the new selection.
    await control.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await control.locator('#strict-initial-tracks li').count(), 0);
    assert.equal(await control.locator('#strict-library-results option').count(), 0);
    assert.equal(await control.locator('#strict-control-error').isVisible(), false);
    await control.unroute(searchPattern, holdSearch);
    await selectControlPlayer(control, playerOneIdentity.clientId);

    logStep('choose two songs from the controller for an empty player Context');
    await control.locator('#strict-library-query').fill('Strict');
    await control.locator('#strict-library-search button').click();
    await control.waitForFunction(() => document.querySelector('#strict-library-results').options.length === 2);
    for (const index of [0, 1]) {
      await control.locator('#strict-library-results').selectOption({ index });
      await control.locator('#strict-library-add').click();
    }
    await control.locator('#strict-initial-submit').click();
    await control.waitForFunction(() => document.querySelectorAll('#strict-control-queue .strict-queue-copy').length === 2);
    await playerOne.waitForFunction(() => document.querySelectorAll('#strict-player-queue li').length === 2);
    completedSteps.push('controller-initial-queue');

    logStep('verify duplicate-queue UI');
    const sourceContextId = (await acceptanceSnapshot(playerOne)).contextId;
    const duplicateRow = playerOne.locator('#strict-search-results li').filter({ hasText: 'Strict One' });
    await duplicateRow.locator('button').click();
    await playerOne.waitForFunction(() => (
      document.querySelector('#strict-player-error')?.textContent.includes('不支持重复曲目')
      || document.querySelector('#strict-player-log')?.textContent.includes('不支持重复曲目')
    ));
    assert.equal(await playerOne.locator('#strict-player-queue li').count(), 2);
    completedSteps.push('context-create-duplicate-policy');

    logStep('verify same-browser secondary tab owner lock');
    const secondaryPlayer = await playerOneContext.newPage();
    observePageErrors(secondaryPlayer, 'secondary Chromium player', pageErrors);
    await secondaryPlayer.goto(`${BASE_URL}/player`, { waitUntil: 'domcontentloaded' });
    await secondaryPlayer.waitForFunction(() => (
      document.querySelector('#strict-connection-state')?.textContent === 'secondary tab'
    ));
    await secondaryPlayer.close();
    completedSteps.push('single-tab-owner-lock');

    logStep('verify refresh preserves player identity and Context binding');
    await playerOne.reload({ waitUntil: 'domcontentloaded' });
    await waitReady(playerOne, '#strict-connection-state');
    assert.equal(windowValue(await playerOne.textContent('#strict-client-id')), playerOneIdentity.clientId);
    await waitPlayerContext(playerOne, sourceContextId);
    completedSteps.push('refresh-identity-context-restore');

    await control.waitForFunction((clientId) => (
      document.querySelector('#strict-device-list')?.textContent.includes(clientId)
    ), playerTwoIdentity.clientId, { timeout: 20000 });
    await selectControlPlayer(control, playerOneIdentity.clientId);

    logStep('verify Handoff rejects target without a user gesture');
    await playerOne.locator('#strict-play').click();
    await playerOne.waitForFunction(() => !document.querySelector('#strict-player-audio').paused);
    await control.waitForFunction(() => (
      document.querySelector('#strict-selected-state')?.textContent === 'playing'
    ), null, { timeout: 15000 });
    const noGesturePrior = (await acceptanceSnapshot(control)).handoffId;
    await startHandoffTo(control, playerTwoIdentity.clientId);
    const noGesture = await waitHandoff(control, 'failed', noGesturePrior);
    assert.match(await control.textContent('#strict-handoff-summary'), /autoplay_blocked/);
    assert.equal(noGesture.handoffStatus, 'failed');
    completedSteps.push('handoff-no-gesture-rejection');

    logStep('create second player Context and authorize real audio playback');
    await addTracks(playerTwo, 2);
    const playerTwoOriginalContext = (await acceptanceSnapshot(playerTwo)).contextId;
    await playerOne.locator('#strict-play').click();
    await playerTwo.locator('#strict-play').click();
    await Promise.all([
      playerOne.waitForFunction(() => !document.querySelector('#strict-player-audio').paused),
      playerTwo.waitForFunction(() => !document.querySelector('#strict-player-audio').paused),
    ]);
    completedSteps.push('local-audio-user-gesture');

    if (FOLLOW_RECOVERY_ONLY) {
      logStep('restart server, reload follower, and verify durable Follow cleanup');
      const recoveredFollow = await verifyFollowReloadCleanup(
        playerTwo,
        sourceContextId,
        async () => {
          await stopServer(server);
          await Promise.all([
            playerOne.waitForFunction(() => (
              window.__emoStrictV2Acceptance.snapshot().connectionState !== 'ready'
            )),
            playerTwo.waitForFunction(() => (
              window.__emoStrictV2Acceptance.snapshot().connectionState !== 'ready'
            )),
          ]);
          await playerTwo.evaluate(() => (
            window.__emoStrictV2Acceptance.disconnectTransport()
          ));
          server = startServer();
          await waitForServer();
          await waitReady(playerOne, '#strict-connection-state');
          await playerOne.waitForFunction((contextId) => (
            window.__emoStrictV2Acceptance.snapshot().contextId === contextId
          ), sourceContextId);
        },
      );
      assert.deepEqual(pageErrors, []);
      process.stdout.write(`FOLLOW_RECOVERY_ACCEPTANCE_RESULT=${JSON.stringify({
        sourceContextId,
        recoveredPhase: recoveredFollow.followLeasePhase,
        audioResumedAutomatically: false,
        leaseCleared: true,
      })}\n`);
      return;
    }

    logStep('verify remote control and stale cursor refresh/retry');
    await selectControlPlayer(control, playerOneIdentity.clientId);
    await clickEnabled(control, '[data-control="player.pause"]');
    await playerOne.waitForFunction(() => document.querySelector('#strict-player-audio').paused);
    const priorRemotePlayError = await playerOne.textContent('#strict-player-error');
    await clickEnabled(control, '[data-control="player.play"]');
    try {
      await playerOne.waitForFunction((priorError) => {
        const audioElement = document.querySelector('#strict-player-audio');
        const errorElement = document.querySelector('#strict-player-error');
        return !audioElement.paused
          || (!errorElement.classList.contains('d-none') && errorElement.textContent !== priorError);
      }, priorRemotePlayError, { timeout: 15000 });
      assert.equal(await playerOne.evaluate(() => (
        document.querySelector('#strict-player-audio').paused
      )), false);
    } catch (error) {
      const detail = await playerOne.evaluate(() => ({
        snapshot: window.__emoStrictV2Acceptance.snapshot(),
        playerError: document.querySelector('#strict-player-error')?.textContent || null,
        audio: {
          paused: document.querySelector('#strict-player-audio').paused,
          readyState: document.querySelector('#strict-player-audio').readyState,
          currentSrc: document.querySelector('#strict-player-audio').currentSrc,
        },
        userActivation: navigator.userActivation ? {
          hasBeenActive: navigator.userActivation.hasBeenActive,
          isActive: navigator.userActivation.isActive,
        } : null,
      }));
      throw new Error(`Remote play did not start: ${JSON.stringify({
        detail,
        control: await acceptanceSnapshot(control),
        controlError: await control.textContent('#strict-control-error'),
      })}`);
    }
    const pauseAcks = await control.locator('#strict-control-log').evaluate(
      (log) => (log.textContent.match(/player\.pause accepted/g) || []).length,
    );
    const controlBeforeStale = await acceptanceSnapshot(control);
    await control.evaluate((version) => {
      window.__emoStrictV2Acceptance.setControlVersion(Math.max(0, version - 1));
    }, controlBeforeStale.controlVersion);
    await clickEnabled(control, '[data-control="player.pause"]');
    await playerOne.waitForFunction(() => document.querySelector('#strict-player-audio').paused);
    await control.waitForFunction((previous) => (
      (document.querySelector('#strict-control-log').textContent.match(/player\.pause accepted/g) || []).length > previous
    ), pauseAcks, { timeout: 15000 });
    completedSteps.push('remote-control-stale-cursor-recovery');

    logStep('verify real capability_required error UI');
    const capabilityError = await control.evaluate(async (playbackContextId) => (
      window.__emoStrictV2Acceptance.requestExpectError('follow.start', {
        sourcePlaybackContextId: playbackContextId,
        deviceSessionId: window.__emoStrictV2Acceptance.deviceSessionId,
      })
    ), sourceContextId);
    assert.equal(capabilityError.code, 'capability_required');
    assert.match(await control.textContent('#strict-control-error'), /capability_required/);
    completedSteps.push('capability-required-ui');

    logStep('verify player-owned Follow continuity and source network loss cleanup');
    await playerOne.locator('#strict-play').click();
    await playerOne.waitForFunction(() => !document.querySelector('#strict-player-audio').paused);
    await waitPlayingAuthority(control);
    await playerTwo.locator('#strict-follow-refresh').click();
    await startFollowTo(playerTwo, sourceContextId);
    try {
      await playerTwo.waitForFunction((contextId) => (
        window.__emoStrictV2Acceptance.snapshot().followingContextId === contextId
        && !document.querySelector('#strict-player-audio').paused
      ), sourceContextId, { timeout: 15000 });
    } catch (error) {
      throw new Error(`Follow did not activate: ${JSON.stringify({
        playerTwo: await acceptanceSnapshot(playerTwo),
        playerError: await playerTwo.textContent('#strict-player-error'),
        followState: await playerTwo.textContent('#strict-follow-state'),
        control: await acceptanceSnapshot(control),
        controlError: await control.textContent('#strict-control-error'),
        server: await acceptanceServerState(control),
      })}`);
    }
    const initialFollowPosition = await playerTwo.locator('#strict-player-audio')
      .evaluate((audio) => audio.currentTime);
    await playerTwo.waitForFunction(({ contextId, position }) => {
      const audio = document.querySelector('#strict-player-audio');
      return window.__emoStrictV2Acceptance.snapshot().followingContextId === contextId
        && !audio.seeking && !audio.paused && audio.currentTime > position + 0.3;
    }, { contextId: sourceContextId, position: initialFollowPosition }, { timeout: 10000 });
    const followStartPosition = await playerTwo.evaluate(() => {
      const audioElement = document.querySelector('#strict-player-audio');
      window.__emoFollowSeekEvents = [];
      audioElement.addEventListener('seeking', () => {
        window.__emoFollowSeekEvents.push(audioElement.currentTime);
      });
      return audioElement.currentTime;
    });
    await playerTwo.waitForTimeout(4500);
    const followTrace = await playerTwo.evaluate(() => ({
      currentTime: document.querySelector('#strict-player-audio').currentTime,
      paused: document.querySelector('#strict-player-audio').paused,
      ready: document.querySelector('#strict-player-audio').readyState,
      follow: window.__emoStrictV2Acceptance.snapshot(),
      seekEvents: window.__emoFollowSeekEvents.slice(),
    }));
    assert.ok(followTrace.currentTime > followStartPosition + 3, JSON.stringify({
      followStartPosition,
      followTrace,
    }));
    assert.deepEqual(followTrace.seekEvents, []);
    const authorityCursor = (await acceptanceSnapshot(control)).controlVersion;
    await playerOne.evaluate(() => (
      window.__emoStrictV2Acceptance.disconnectTransport()
    ));
    await playerOne.waitForFunction(() => (
      window.__emoStrictV2Acceptance.snapshot().connectionState === 'disconnected'
    ));
    await waitUntil(async () => (await acceptanceServerState(control)).contexts.some((row) => (
      row.playbackContextId === sourceContextId && !row.authoritySidPresent
    )), 'source authority to disconnect on the server');
    await playerTwo.locator('#strict-follow-refresh').click();
    try {
      await playerTwo.waitForFunction(() => (
        !window.__emoStrictV2Acceptance.snapshot().followingContextId
        && !document.querySelector('#strict-follow-state').textContent.startsWith('following ')
      ), null, { timeout: 25000 });
      await waitUntil(async () => (await followLease(playerTwo)) === null, 'offline source Follow lease removal');
    } catch (error) {
      throw new Error('Source disconnected but Follow remained active: ' + JSON.stringify({
        follower: await acceptanceSnapshot(playerTwo), lease: await followLease(playerTwo),
        label: await playerTwo.textContent('#strict-follow-state'), server: await acceptanceServerState(control),
      }), { cause: error });
    }
    const offlineError = await control.evaluate(async ({ playbackContextId, controlVersion }) => (
      window.__emoStrictV2Acceptance.requestExpectError('player.play', {
        playbackContextId,
        baseControlVersion: controlVersion,
      })
    ), { playbackContextId: sourceContextId, controlVersion: authorityCursor });
    assert.equal(offlineError.code, 'authority_offline');
    assert.match(await control.textContent('#strict-control-error'), /authority_offline/);
    await playerOne.evaluate(() => (
      window.__emoStrictV2Acceptance.reconnectTransport()
    ));
    await waitReady(playerOne, '#strict-connection-state');
    await waitPlayerContext(playerOne, sourceContextId);
    completedSteps.push('follow-source-offline-authority-error');

    logStep('restart server and verify automatic strict reconnect without identity changes');
    await stopServer(server);
    await Promise.all([
      playerOne.waitForFunction(() => (
        document.querySelector('#strict-connection-state')?.textContent !== 'ready'
      )),
      playerTwo.waitForFunction(() => (
        document.querySelector('#strict-connection-state')?.textContent !== 'ready'
      )),
      control.waitForFunction(() => (
        document.querySelector('#strict-control-connection')?.textContent !== 'ready'
      )),
    ]);
    server = startServer();
    await waitForServer();
    await Promise.all([
      waitReady(playerOne, '#strict-connection-state'),
      waitReady(playerTwo, '#strict-connection-state'),
      waitReady(control, '#strict-control-connection'),
    ]);
    assert.equal(await playerOne.textContent('#strict-client-id'), playerOneIdentity.clientId);
    assert.equal(await playerTwo.textContent('#strict-client-id'), playerTwoIdentity.clientId);
    assert.equal(await control.textContent('#strict-control-client-id'), controlIdentity.clientId);
    await Promise.all([
      playerOne.waitForFunction((contextId) => (
        window.__emoStrictV2Acceptance.snapshot().contextId === contextId
      ), sourceContextId),
      playerTwo.waitForFunction((contextId) => (
        window.__emoStrictV2Acceptance.snapshot().contextId === contextId
      ), playerTwoOriginalContext),
      waitAuthority(playerOne, playerOneIdentity, sourceContextId),
      waitAuthority(playerTwo, playerTwoIdentity, playerTwoOriginalContext),
    ]);
    completedSteps.push('server-restart-reconnect');

    logStep('verify strict Broadcast with two real browser players');
    await control.locator('#strict-refresh-devices').click();
    await control.waitForFunction(({ firstClientId, secondClientId }) => {
      const deviceList = document.querySelector('#strict-device-list')?.textContent || '';
      return deviceList.includes(firstClientId) && deviceList.includes(secondClientId);
    }, {
      firstClientId: playerOneIdentity.clientId,
      secondClientId: playerTwoIdentity.clientId,
    }, { timeout: 20000 });
    await selectControlPlayer(control, playerTwoIdentity.clientId);
    await selectControlPlayer(control, playerOneIdentity.clientId);
    await waitUntil(async () => (await acceptanceServerState(control)).contexts.some((context) => (
      context.playbackContextId === sourceContextId
      && context.authorityClientId === playerOneIdentity.clientId
      && context.authorityClientPresent && context.authoritySidPresent
    )), 'source authority connection after restart');
    await playerOne.locator('#strict-play').click();
    await waitPlayingAuthority(control);
    await waitPlayerClocks(playerOne, playerTwo);
    const priorBroadcastError = await control.textContent('#strict-control-error');
    await clickEnabled(control, '#strict-broadcast-start');
    try {
      await control.waitForFunction((priorError) => {
        const snapshot = window.__emoStrictV2Acceptance.snapshot();
        const errorText = document.querySelector('#strict-control-error')?.textContent || '';
        return Boolean(snapshot.broadcastId) || errorText !== priorError;
      }, priorBroadcastError, { timeout: 15000 });
      assert.ok((await acceptanceSnapshot(control)).broadcastId);
      await Promise.all([
        playerOne.waitForFunction(() => window.__emoStrictV2Acceptance.snapshot().activeBroadcastId),
        playerTwo.waitForFunction(() => window.__emoStrictV2Acceptance.snapshot().activeBroadcastId),
      ]);
    } catch (error) {
      const detail = {
        control: await acceptanceSnapshot(control),
        playerOne: await acceptanceSnapshot(playerOne),
        playerTwo: await acceptanceSnapshot(playerTwo),
        server: await acceptanceServerState(control),
        controlError: await control.textContent('#strict-control-error'),
        broadcastSummary: await control.textContent('#strict-broadcast-summary'),
      };
      throw new Error(`Broadcast did not reach both players: ${JSON.stringify(detail)}`);
    }
    let broadcastVersion = (await acceptanceSnapshot(control)).broadcastRevision;
    broadcastVersion = await runBroadcastMutation(
      control, '[data-broadcast="broadcast.play"]', 'player.play', broadcastVersion,
    );
    broadcastVersion = await runBroadcastMutation(
      control, '[data-broadcast="broadcast.pause"]', 'player.pause', broadcastVersion,
    );
    broadcastVersion = await runBroadcastMutation(
      control, '[data-broadcast="broadcast.play"]', 'player.play', broadcastVersion,
    );
    broadcastVersion = await runBroadcastMutation(
      control, '#strict-broadcast-seek-forward', 'player.seek', broadcastVersion,
    );
    await clickEnabled(control, '[data-broadcast="broadcast.stop"]');
    await Promise.all([
      playerOne.waitForFunction(() => !window.__emoStrictV2Acceptance.snapshot().activeBroadcastId),
      playerTwo.waitForFunction(() => !window.__emoStrictV2Acceptance.snapshot().activeBroadcastId),
    ]);
    completedSteps.push('two-browser-broadcast');

    logStep('verify clear queue creates a new Context, then prepare Handoff target');
    await playerTwo.locator('#strict-clear-queue').click();
    await playerTwo.waitForFunction(() => !window.__emoStrictV2Acceptance.snapshot().contextId);
    await addTracks(playerTwo, 1);
    const replacementContext = (await acceptanceSnapshot(playerTwo)).contextId;
    assert.notEqual(replacementContext, playerTwoOriginalContext);
    await playerTwo.locator('#strict-play').click();
    await playerTwo.waitForFunction(() => (
      !document.querySelector('#strict-player-audio').paused
    ), null, { timeout: 15000 });
    await playerTwo.locator('#strict-clear-queue').click();
    await playerTwo.waitForFunction(() => (
      !window.__emoStrictV2Acceptance.snapshot().contextId
      && document.querySelector('#strict-player-audio').paused
    ));
    completedSteps.push('close-and-new-context-id');

    logStep('verify hidden target rejects Handoff before committing');
    const beforeHandoffPlay = (await acceptanceSnapshot(control)).controlVersion;
    await clickEnabled(control, '[data-control="player.play"]');
    try {
      await waitPlayingAuthority(control, beforeHandoffPlay);
    } catch (error) {
      throw new Error(`Source did not settle before hidden Handoff: ${JSON.stringify({
        control: await acceptanceSnapshot(control),
        controlError: await control.textContent('#strict-control-error'),
        controlLog: await control.textContent('#strict-control-log'),
      })}`);
    }
    await playerTwo.evaluate(() => {
      Object.defineProperty(document, 'visibilityState', {
        configurable: true,
        get: () => 'hidden',
      });
    });
    await selectControlPlayer(control, playerOneIdentity.clientId);
    await waitPlayerClocks(playerOne, playerTwo);
    const hiddenPrior = (await acceptanceSnapshot(control)).handoffId;
    await startHandoffTo(control, playerTwoIdentity.clientId);
    await waitHandoff(control, 'failed', hiddenPrior);
    assert.match(await control.textContent('#strict-handoff-summary'), /page_hidden/);
    await playerTwo.evaluate(() => { delete document.visibilityState; });
    assert.equal(await playerTwo.evaluate(() => document.visibilityState), 'visible');
    completedSteps.push('handoff-hidden-rejection');

    logStep('collect 30 foreground Handoff timing samples');
    for (let sample = 0; sample < 30; sample += 1) {
      logStep(`handoff timing sample ${sample + 1}/30`);
      const bindings = await contextBindings(control);
      assert.equal(bindings.length, 1);
      const authorityClientId = bindings[0].clientId;
      const targetClientId = authorityClientId === playerOneIdentity.clientId
        ? playerTwoIdentity.clientId
        : playerOneIdentity.clientId;
      const targetPage = targetClientId === playerOneIdentity.clientId ? playerOne : playerTwo;
      await targetPage.bringToFront();
      await selectControlPlayer(control, authorityClientId);
      await waitPlayerClocks(playerOne, playerTwo);
      await waitPlayingAuthority(control);
      const previous = (await acceptanceSnapshot(control)).handoffId;
      await targetPage.evaluate(() => {
        const audio = document.querySelector('#strict-player-audio');
        window.__emoHandoffMediaTrace = [];
        if (audio.dataset.handoffTraced) return;
        audio.dataset.handoffTraced = 'yes';
        for (const event of ['loadedmetadata', 'canplay', 'seeking', 'seeked', 'play', 'playing', 'pause', 'error']) {
          audio.addEventListener(event, () => {
            const trace = window.__emoHandoffMediaTrace;
            trace.push({
              event, at: Date.now(), position: audio.currentTime, seeking: audio.seeking,
              paused: audio.paused, ready: audio.readyState, error: audio.error?.code,
            });
            if (trace.length > 24) trace.shift();
          });
        }
      });
      await startHandoffTo(control, targetClientId);
      try {
        await waitHandoff(control, 'completed', previous);
      } catch (error) {
        const targetDetail = await targetPage.evaluate(() => ({
          snapshot: window.__emoStrictV2Acceptance.snapshot(),
          visibilityState: document.visibilityState,
          mediaTrace: window.__emoHandoffMediaTrace,
          playerLog: document.querySelector('#strict-player-log')?.textContent?.slice(0, 4000),
          playerError: document.querySelector('#strict-player-error')?.textContent || null,
          audio: {
            paused: document.querySelector('#strict-player-audio').paused,
            readyState: document.querySelector('#strict-player-audio').readyState,
            currentSrc: document.querySelector('#strict-player-audio').currentSrc,
          },
        }));
        throw new Error(`${error.message}; target=${JSON.stringify(targetDetail)}`);
      }
      const targetIdentity = targetPage === playerOne ? playerOneIdentity : playerTwoIdentity;
      await waitAuthority(control, targetIdentity, sourceContextId);
      const oldSourcePage = targetPage === playerOne ? playerTwo : playerOne;
      await targetPage.waitForFunction((expected) => (
        window.__emoStrictV2Acceptance.handoffSamples.length >= expected
      ), Math.floor(sample / 2) + 1, { timeout: 15000 });
      await waitPlayerContext(oldSourcePage, null);
    }
    const handoffSamples = [
      ...(await playerOne.evaluate(() => window.__emoStrictV2Acceptance.handoffSamples)),
      ...(await playerTwo.evaluate(() => window.__emoStrictV2Acceptance.handoffSamples)),
    ];
    assert.equal(handoffSamples.length, 30);
    assert.ok(
      handoffSamples.every((sample) => sample.absoluteErrorMs <= 200),
      JSON.stringify(handoffSamples),
    );
    completedSteps.push('handoff-30-sample-timing');

    logStep('verify protocol error UI remains strict and never falls back');
    const negotiatedProtocol = (await control.textContent('#strict-control-protocol')).trim();
    assert.match(negotiatedProtocol, /^2\.\d+\.\d+$/);
    await control.evaluate(() => window.__emoStrictV2Acceptance.forceProtocolError());
    await control.waitForFunction(() => (
      document.querySelector('#strict-control-error')?.textContent.includes('protocol error')
    ));
    assert.ok((await control.textContent('body')).includes('PlaybackContext strict-v2 ' + negotiatedProtocol));
    assert.doesNotMatch(await control.textContent('body'), /Local queue editor/);
    completedSteps.push('protocol-error-no-fallback');

    assert.deepEqual(pageErrors, []);
    const errors = handoffSamples.map((sample) => sample.absoluteErrorMs).sort((a, b) => a - b);
    const mean = errors.reduce((sum, value) => sum + value, 0) / errors.length;
    const result = {
      baseUrl: BASE_URL,
      chromiumVersion: await chromiumBrowser.version(),
      firefoxVersion: await firefoxBrowser.version(),
      mobileViewport: mobileLayout,
      identities: {
        playerOne: playerOneIdentity,
        playerTwo: playerTwoIdentity,
        control: controlIdentity,
      },
      completedSteps,
      handoffTiming: {
        sampleCount: errors.length,
        maximumAbsoluteErrorMs: Math.max(...errors),
        meanAbsoluteErrorMs: Number(mean.toFixed(3)),
        p95AbsoluteErrorMs: errors[Math.ceil(errors.length * 0.95) - 1],
        allWithin200Ms: errors.every((value) => value <= 200),
        samples: handoffSamples,
      },
    };
    process.stdout.write(`BROWSER_ACCEPTANCE_RESULT=${JSON.stringify(result)}\n`);
  } finally {
    await Promise.allSettled([
      chromiumBrowser ? chromiumBrowser.close() : Promise.resolve(),
      firefoxBrowser ? firefoxBrowser.close() : Promise.resolve(),
    ]);
    await stopServer(server);
    fs.rmSync(STATE_DIR, { recursive: true, force: true });
  }
}

function windowValue(value) {
  return String(value || '').trim();
}

run().catch((error) => {
  process.stderr.write(`${error.stack || error}\n`);
  if (serverLogs.length) {
    process.stderr.write(`\nLast server output:\n${serverLogs.join('').slice(-8000)}\n`);
  }
  process.exitCode = 1;
});
