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
  await page.locator(selector).click();
}

async function startHandoffTo(control, targetClientId) {
  await control.locator('#precision-tab').click();
  await control.locator('[data-bs-target="#strict-handoff-tab"]').click();
  await control.waitForFunction((clientId) => (
    Array.from(document.querySelectorAll('#strict-handoff-target option'))
      .some((option) => option.value === clientId)
  ), targetClientId, { timeout: 15000 });
  await control.locator('#strict-handoff-target').selectOption(targetClientId);
  control.once('dialog', dialog => dialog.accept());
  await clickEnabled(control,'#strict-handoff-start');
}

async function startFollowTo(player, sourceContextId) {
  await player.waitForFunction((contextId) => (
    Array.from(document.querySelectorAll('#strict-follow-source option'))
      .some((option) => option.value === contextId)
  ), sourceContextId, { timeout: 15000 });
  await player.locator('#strict-follow-source').selectOption(sourceContextId);
  await clickEnabled(player,'#strict-follow-start');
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

async function playIfPaused(page) {
  if (await page.locator('#strict-player-audio').evaluate(audio => audio.paused)) {
    await page.locator('#strict-play').click();
  }
  await page.locator('#strict-pause').waitFor({state:'visible',timeout:7000}).catch(async error => {
    logStep(JSON.stringify({snapshot:await acceptanceSnapshot(page),error:await page.textContent('#strict-player-error'),
      log:(await page.textContent('#strict-player-log')).slice(-1000)}));
    throw error;
  });
}

async function searchTracks(page) {
  await page.locator('#tab-search').click();
  await page.locator('#strict-search').fill('Strict');
  await page.locator('#strict-search-button').click();
}

async function refreshFollow(player) {
  if (!await player.locator('#strict-follow-refresh').isVisible()) await player.locator('#follow-options summary').click();
  await player.locator('#strict-follow-refresh').click();
}

async function addTracks(page, count) {
  await searchTracks(page);
  await page.waitForSelector('#strict-search-results li button', { timeout: 15000 });
  for (let index = 0; index < count; index += 1) {
    await page.locator('#strict-search-results li button').nth(index).click();
    await page.waitForFunction(n => document.querySelectorAll('#strict-player-queue li').length === n,index+1);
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
  const device = (await acceptanceSnapshot(control)).devices.find(d => d.clientId === clientId);
  await control.locator('#mixer-tab').click();
  await control.locator(`#mixer-devices [data-client-id="${clientId}"][data-session="${device.deviceSessionId}"] .open-player`).click();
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
  await refreshFollow(player);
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
  await refreshFollow(player);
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
      () => window.__emoStrictV2Acceptance.snapshot().connectionState === 'ready'
        && window.__emoStrictV2Acceptance.refreshClock(),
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
    const badge = document.querySelector('#strict-selected-state');
    return badge?.dataset.state === 'playing'
      && badge.textContent === (document.body.dataset.language === 'zh' ? '正在播放' : 'playing')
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
      channel: process.env.EMO_CHROMIUM_CHANNEL || undefined,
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
    await playerOne.locator('[data-bs-target="#player-diagnostics"]').click();
    await playerOne.locator('#player-diagnostics .btn-close').click();
    await playerOne.locator('#player-diagnostics').waitFor({state:'hidden'});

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
    await searchTracks(playerOne);
    const duplicateRow = playerOne.locator('#strict-search-results li').filter({ hasText: 'Strict One' });
    await duplicateRow.locator('button').click();
    await playerOne.waitForFunction(() => /Already queued|已在播放队列中/.test(document.querySelector('#strict-player-error').textContent));
    await playerOne.locator('#tab-queue').click();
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
    await playIfPaused(playerOne);
    await playerOne.waitForFunction(() => !document.querySelector('#strict-player-audio').paused);
    await control.waitForFunction(() => {
      const badge = document.querySelector('#strict-selected-state');
      return badge?.dataset.state === 'playing'
        && badge.textContent === (document.body.dataset.language === 'zh' ? '正在播放' : 'playing');
    }, null, { timeout: 15000 });
    const noGesturePrior = (await acceptanceSnapshot(control)).handoffId;
    await startHandoffTo(control, playerTwoIdentity.clientId);
    const noGesture = await waitHandoff(control, 'failed', noGesturePrior);
    assert.match(await control.textContent('#strict-handoff-summary'), /autoplay_blocked/);
    assert.equal(noGesture.handoffStatus, 'failed');
    completedSteps.push('handoff-no-gesture-rejection');

    logStep('create second player Context and authorize real audio playback');
    await addTracks(playerTwo, 2);
    const playerTwoOriginalContext = (await acceptanceSnapshot(playerTwo)).contextId;
    await playIfPaused(playerOne);
    await playIfPaused(playerTwo);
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
    await waitPlayingAuthority(control);
    const controlBeforeStale = await acceptanceSnapshot(control);
    await control.evaluate((version) => {
      window.__emoStrictV2Acceptance.setControlVersion(Math.max(0, version - 1));
    }, controlBeforeStale.controlVersion);
    await clickEnabled(control, '[data-control="player.pause"]');
    await control.waitForFunction(version => window.__emoStrictV2Acceptance.snapshot().controlVersion >= version,
      controlBeforeStale.controlVersion);
    await control.waitForFunction(before => {
      const confirmations = (document.querySelector('#strict-control-log').textContent.match(/player\.pause accepted/g) || []).length;
      return confirmations > before || !document.querySelector('#strict-control-error').classList.contains('d-none');
    },pauseAcks);
    if (await control.locator('#strict-control-error').isVisible()) {
      await clickEnabled(control,'[data-control="player.pause"]');
    }
    await playerOne.waitForFunction(() => document.querySelector('#strict-player-audio').paused);
    await control.waitForFunction((previous) => (
      (document.querySelector('#strict-control-log').textContent.match(/player\.pause accepted/g) || []).length > previous
    ), pauseAcks, { timeout: 15000 });
    completedSteps.push('remote-control-stale-cursor-recovery');
    await control.waitForFunction(before => {
      const state = window.__emoStrictV2Acceptance.snapshot();
      return state.controlVersion > before && state.authorityDeviceState?.state === 'paused'
        && state.controlVersion === state.authorityDeviceState.appliedControlVersion;
    },controlBeforeStale.controlVersion);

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
    await playIfPaused(playerOne);
    await playerOne.waitForFunction(() => !document.querySelector('#strict-player-audio').paused);
    await waitPlayingAuthority(control);
    await refreshFollow(playerTwo);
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
      window.__emoFollowPauseEvents = [];
      audioElement.addEventListener('pause', () => {
        window.__emoFollowPauseEvents.push(audioElement.currentTime);
      });
      audioElement.addEventListener('seeking', () => {
        window.__emoFollowSeekEvents.push(audioElement.currentTime);
      });
      return audioElement.currentTime;
    });
    await playerTwo.waitForTimeout(10000);
    const followTrace = await playerTwo.evaluate(() => ({
      currentTime: document.querySelector('#strict-player-audio').currentTime,
      paused: document.querySelector('#strict-player-audio').paused,
      ready: document.querySelector('#strict-player-audio').readyState,
      follow: window.__emoStrictV2Acceptance.snapshot(),
      seekEvents: window.__emoFollowSeekEvents.slice(),
      pauseEvents: window.__emoFollowPauseEvents.slice(),
    }));
    assert.ok(followTrace.currentTime > followStartPosition + 8, JSON.stringify({
      followStartPosition,
      followTrace,
    }));
    assert.deepEqual(followTrace.seekEvents, []);
    assert.deepEqual(followTrace.pauseEvents, []);
    assert.equal(followTrace.follow.followingContextId, sourceContextId);
    assert.equal(followTrace.follow.followLeasePhase, 'active');
    assert.equal(followTrace.paused, false);
    assert.ok(followTrace.ready >= 2);
    assert.equal(await playerTwo.locator('#strict-player-error').isVisible(),false);
    logStep('follow playback advanced for ten seconds without a corrective seek');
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
    await refreshFollow(playerTwo);
    try {
      await playerTwo.waitForFunction(() => {
        const state = window.__emoStrictV2Acceptance.snapshot();
        return !state.followingContextId || (state.connectionState === 'ready'
          && state.followLeaseKnown && state.followLeasePhase === 'reconnectGrace');
      }, null, { timeout: 40000 }); // Allow the player's 30s source recovery window.
      if ((await acceptanceSnapshot(playerTwo)).followingContextId) {
        // If the follower itself reconnected it requires explicit recovery.
        assert.equal((await followLease(playerTwo)).phase,'reconnectGrace');
        assert.equal(await playerTwo.locator('audio').evaluate(audio=>audio.paused),true);
        await clickEnabled(playerTwo, '#strict-follow-stop');
        completedSteps.push('reconnected-follower-explicit-cleanup');
      }
      await playerTwo.waitForFunction(() => (
        !window.__emoStrictV2Acceptance.snapshot().followingContextId
        && !document.querySelector('#strict-follow-state').textContent.startsWith('following ')
      ));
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
    await playIfPaused(playerOne);
    await waitPlayingAuthority(control);
    await waitPlayerClocks(playerOne, playerTwo);
    const priorBroadcastError = await control.textContent('#strict-control-error');
    await control.locator('#mixer-tab').click();
    await control.locator(`#mixer-devices [data-session="${playerTwoIdentity.deviceSessionId}"] input[type=checkbox]`).check();
    await control.locator('#precision-tab').click();
    await control.locator('[data-bs-target="#strict-broadcast-tab"]').click();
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
    const groupId = (await acceptanceSnapshot(control)).broadcastId;
    await control.locator('#mixer-tab').click();
    assert.equal(await control.locator('#mixer-devices input[type=checkbox]:visible').count(), 0);
    await control.locator('#mixer-manage').click();
    if (process.env.EMO_BROWSER_BROADCAST_RECOVERY === '1') {
      logStep('restart during Broadcast, reconnect the member first and preserve the group');
      await stopServer(server);
      await playerOne.context().setOffline(true);
      await control.waitForFunction(() => window.__emoStrictV2Acceptance.snapshot().connectionState !== 'ready');
      server = startServer();
      await waitForServer();
      await Promise.all([
        waitReady(playerTwo,'#strict-connection-state'),
        waitReady(control,'#strict-control-connection'),
      ]);
      await control.waitForFunction(id => {
        const state = window.__emoStrictV2Acceptance.snapshot();
        return state.broadcastId === id && /等待原播放设备恢复|Waiting for the original source/.test(
          document.querySelector('#strict-broadcast-summary').textContent);
      }, groupId,{timeout:20000});
      assert.equal(await playerTwo.locator('audio').evaluate(audio=>audio.paused),true);
      await playerOne.context().setOffline(false);
      await waitReady(playerOne,'#strict-connection-state');
      await control.waitForFunction(id => {
        const state = window.__emoStrictV2Acceptance.snapshot();
        return state.broadcastId === id && state.broadcastState === 'playing'
          && !/等待原播放设备恢复|Waiting for the original source/.test(document.querySelector('#strict-broadcast-summary').textContent);
      }, groupId,{timeout:25000}).catch(async error=>{
        throw new Error('Recovery status: '+JSON.stringify({
          control:await acceptanceSnapshot(control),source:await acceptanceSnapshot(playerOne),
          sourceMedia:await playerOne.locator('audio').evaluate(a=>[a.paused,a.currentTime,a.dataset.trackId]),
          sourceError:await playerOne.textContent('#strict-player-error'),
          sourceLog:(await playerOne.textContent('#strict-player-log')).slice(-1600),
          group:await control.textContent('#strict-broadcast-summary'),
          error:await control.textContent('#strict-control-error'),server:await acceptanceServerState(control),
        }),{cause:error});
      });
      await playerTwo.waitForFunction(()=>!document.querySelector('audio').paused);
      assert.equal((await acceptanceSnapshot(playerTwo)).activeBroadcastId,groupId);
      const sample = player => player.locator('audio').evaluate(a => ({
        time:a.currentTime, paused:a.paused, ready:a.readyState, track:a.dataset.trackId, error:a.error?.code,
      }));
      const first = await Promise.all([sample(playerOne),sample(playerTwo)]);
      await control.waitForFunction(id => {
        const group = window.__emoStrictV2Acceptance.snapshot();
        const badge = document.querySelector('#strict-broadcast-participants .console-status');
        return group.broadcastId === id && ['Synced','已同步'].includes(badge?.textContent)
          && group.participantStates.some(p => p.online && p.syncStatus === 'applied'
          && p.appliedBroadcastRevision === group.broadcastRevision && p.state === 'playing');
      },groupId,{timeout:15000});
      await playerTwo.waitForTimeout(1500);
      const last = await Promise.all([sample(playerOne),sample(playerTwo)]);
      logStep('recovered source and member audio ' + JSON.stringify({first,last}));
      assert.equal(last[0].track,last[1].track);
      assert.ok(Math.abs(last[0].time-last[1].time) < 1.5);
      for (const [i, audio] of last.entries()) {
        assert.equal(audio.paused,false);
        assert.ok(!audio.error && audio.ready >= 2 && audio.time > first[i].time + 1);
      }
      assert.equal(await playerTwo.locator('#strict-player-error').isVisible(),false);
      await control.waitForFunction(id=>{
        const state = window.__emoStrictV2Acceptance.snapshot();
        return state.selectedContextId === id && state.authorityDeviceState?.state === 'playing'
          && !document.querySelector('[data-broadcast="broadcast.play"]').disabled;
      },sourceContextId,{timeout:18000}).catch(async error=>{
        throw new Error('Source binding not recovered: '+JSON.stringify({
          snapshot:await acceptanceSnapshot(control),bindings:await contextBindings(control),
          error:await control.textContent('#strict-control-error'),
        }),{cause:error});
      });
      completedSteps.push('broadcast-restart-member-first');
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
    await playIfPaused(playerTwo);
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
