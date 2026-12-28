// Standalone, using a throwaway instance of the strict-v2 acceptance server.
const {spawn} = require('node:child_process');
const os = require('node:os');
const fs = require('node:fs');
const {chromium} = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');
const output = process.env.EMO_SCREENSHOTS;
const port = process.env.EMO_UI_PORT || '17353';
const base = 'http://127.0.0.1:' + port;
const errors = [], external = [], generated = [];
const log = value => console.log(JSON.stringify(value));

async function account(browser, user, password, locale='zh-CN') {
  const context = await browser.newContext({locale,colorScheme:'dark', viewport:{width:1440,height:900}});
  context.setDefaultTimeout(12000);
  context.on('page',page => page.on('pageerror',e => {errors.push(e.message);log(e.stack);}));
  await context.route('**/*', async route => {
    const url = new URL(route.request().url());
    if (url.origin !== base) {external.push(url.origin);return route.abort();}
    if (/\/recommendations\/agent(\/stream)?$/.test(url.pathname)) {
      generated.push(url.pathname);
      return route.fulfill({status:503,body:'{}'});
    }
    // Artwork fixtures only. Keep the Flask views, session, catalogue and player real.
    if (/^\/(player|control)\/cover\//.test(url.pathname)) {
      const hue = parseInt(url.pathname.split('/').pop().slice(0,6),16)%360;
      return route.fulfill({contentType:'image/svg+xml',body:
        `<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512"><defs><linearGradient id="p" x2=".8" y2="1"><stop stop-color="hsl(${hue},65%,58%)"/><stop offset="1" stop-color="hsl(${(hue+68)%360},45%,16%)"/></linearGradient></defs><rect width="100%" height="100%" fill="url(#p)"/><circle cx="365" cy="115" r="170" fill="#fff" opacity=".14"/><circle cx="110" cy="370" r="160" opacity=".25"/><circle cx="256" cy="256" r="84" fill="none" stroke="#fff" stroke-width="4" opacity=".18"/><circle cx="256" cy="256" r="16" fill="#fff" opacity=".45"/></svg>`});
    }
    return route.continue();
  });
  const page = await context.newPage();
  await page.goto(base+'/user/login');
  await page.locator('[name=user]').fill(user);
  await page.locator('[name=password]').fill(password);
  await page.locator('button[type=submit]').click();
  await page.waitForURL(base+'/');
  return page;
}
async function snap(page, name) {
  await page.evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.images].filter(i => i.getClientRects().length
      && i.getBoundingClientRect().top < innerHeight).map(i => {
        i.loading = 'eager';
        return i.decode().catch(()=>{});
      }));
  });
  await page.evaluate(() => scrollTo(0,0));
  const details = await page.evaluate(() => {
    const dimensions = sel => {
      const n = document.querySelector(sel);
      if (!n) return;
      const r = n.getBoundingClientRect();
      return [r.width,r.height,r.bottom].map(Math.round);
    };
    const raw = document.body.innerText.match(/(?:mood|energy|scene|language)\s*[:：]|scene_key/i);
    return {vw:innerWidth, overflow:document.documentElement.scrollWidth-innerWidth, raw:raw?.[0],
      nav:dimensions('.bottom-nav'), side:dimensions('#navigation'),art:dimensions('#stage-cover'),
      play:dimensions('.main-play:not([hidden])'), posters:dimensions('.poster'),
      theme:document.documentElement.dataset.bsTheme,
      ids:[...document.querySelectorAll('[id]')].filter(n => n!==document.getElementById(n.id)).map(n=>n.id)};
  });
  log({name,...details});
  if (output) await page.screenshot({path:path.join(output,name+'.png'),animations:'disabled'});
  assert.equal(details.overflow,0);
  assert.deepEqual(details.ids,[]);
  assert.equal(details.raw,undefined);
  if (details.play) {
    assert.ok(details.play[2] < (details.vw === 390 ? 770:900));
    assert.equal(details.play[0],58);
    if (details.vw === 1440) assert.equal(details.art[0],244);
  }
}

async function dragPosition(page,selector,ratio) {
  const range = page.locator(selector);
  await range.scrollIntoViewIfNeeded();
  const {x,y,width,height} = await range.boundingBox();
  const point = fraction => x + 8 + (width-16)*fraction;
  await page.mouse.move(point(Number(await range.inputValue())/1000),y+height/2);
  await page.mouse.down();
  await page.mouse.move(point(ratio),y+height/2,{steps:8});
  const target = Number(await range.inputValue());
  await page.waitForTimeout(650);
  assert.equal(Number(await range.inputValue()),target);
  await page.mouse.up();
  return target * 95 / 1000;
}

async function verifyContinuity(home,player,control,playerId) {
  await home.goto(base+'/playlist');
  await control.goto(base+'/control');
  const row = home.locator('main .song-row').filter({hasText:'Playback continuity'});
  await row.locator('[data-play=playPlaylist]').click();
  await player.waitForFunction(()=>document.querySelectorAll('#strict-player-queue li').length === 3
    && document.querySelector('audio').currentTime > 0 && document.querySelector('audio').duration === 4);
  await control.locator('#mixer-devices [data-client-id="'+playerId+'"] .open-player').click();
  await control.waitForFunction(()=>document.querySelector('#strict-selected-state').dataset.state==='playing');
  const original = await control.evaluate(()=>__emoStrictV2Acceptance.snapshot());
  assert.equal(original.authorityClientId,playerId);
  assert.ok(original.selectedContextId);
  const version = await player.evaluate(()=>{
    const audio = document.querySelector('audio');
    window.naturalLoads = 0;
    audio.addEventListener('loadstart',()=>window.naturalLoads++);
    window.__emoStrictV2Acceptance.disconnectTransport();
    return emoPlayer.capture().queue;
  });
  await player.waitForFunction(()=>!emoPlayer.ready() && emoPlayer.capture().index===1
    && !document.querySelector('audio').paused && document.querySelector('audio').currentTime>0);
  await control.waitForFunction(()=>!__emoStrictV2Acceptance.snapshot().selectedContextId);
  assert.equal(await control.locator('[data-control]:enabled,#remote-position:enabled').count(),0);
  await player.evaluate(()=>scrollTo(0,0));
  const visible = await player.locator('#strict-pause').evaluate(btn=>{
    const r = btn.getBoundingClientRect();
    return r.bottom < document.querySelector('.bottom-nav').getBoundingClientRect().top
      && btn.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
  });
  assert.ok(visible);
  assert.equal(await player.locator('#stage-network').textContent(),'实时连接已断开');
  if (output) await player.screenshot({path:path.join(output,'player-offline-long-title.png')});
  await player.locator('#show-vinyl').click();
  const cover = await player.locator('#stage-cover').boundingBox();
  assert.equal(cover.width,cover.height);
  await player.keyboard.press('Escape');
  await player.locator('#exit-vinyl').waitFor({state:'hidden'});
  await player.evaluate(()=>window.__emoStrictV2Acceptance.reconnectTransport());
  await player.waitForFunction(()=>emoPlayer.ready());
  await home.waitForFunction(async id=>{
    const result = await emoMusic.read(document.body.dataset.summary);
    return result.devices.some(d=>d.clientId===id && d.state==='playing' && d.title.startsWith('自然切歌 2'));
  },playerId,{polling:500});
  await control.waitForFunction(()=>document.querySelector('#strict-now-title').textContent.startsWith('自然切歌 2')
    && document.querySelector('#strict-selected-state').dataset.state==='playing'
    && document.querySelector('#strict-selected-state').textContent==='正在播放');
  const restored = await control.evaluate(()=>__emoStrictV2Acceptance.snapshot());
  for (const key of ['selectedClientId','authorityDeviceSessionId','selectedContextId']) {
    assert.equal(restored[key],original[key]);
  }
  assert.ok(await control.locator('#strict-now-title').isVisible());
  log({originalSelectionRestored:true});
  assert.deepEqual(await player.evaluate(()=>[naturalLoads,emoPlayer.capture().index,emoPlayer.capture().queue,
    document.querySelectorAll('#strict-player-queue li').length,document.querySelector('#strict-player-error').textContent]),
    [1,1,version+1,3,'']);
  for (const width of [320,390,780,781,1024,1120,1121,1440]) {
    await control.setViewportSize({width,height:width<=780?844:900});
    await control.evaluate(()=>scrollTo(0,0));
    const layout = await control.evaluate(()=>{
      const play = document.querySelector('[data-control="player.play"]').getBoundingClientRect();
      const panel = document.querySelector('.strict-context-panel');
      return [document.documentElement.scrollWidth-innerWidth,panel.scrollWidth-panel.clientWidth,play.bottom];
    });
    log({width,precision:layout});
    assert.deepEqual(layout.slice(0,2),[0,0]);
    assert.ok(layout[2]>0 && layout[2] < (width<=780?780:900));
  }
  const verify = async (target,paused) => {
    await player.bringToFront();
    await player.waitForFunction(({target,paused})=>{
      const a = document.querySelector('audio');
      return !a.seeking && a.paused===paused && Math.abs(a.currentTime-target)<1.5;
    },{target,paused},{polling:50,timeout:5000}).catch(async error=>{
      log({seekFailure:await player.locator('audio').evaluate(a=>[a.currentTime,a.paused]),
        control:await control.evaluate(()=>window.__emoStrictV2Acceptance.snapshot()),error:await control.locator('#strict-control-error').textContent()});
      throw error;
    });
    const time = () => player.locator('audio').evaluate(a=>a.currentTime);
    const start = await time();
    await player.waitForTimeout(1300);
    const [end,isPaused] = await player.locator('audio').evaluate(a=>[a.currentTime,a.paused]);
    const badge = control.locator('#strict-selected-state');
    const remoteState = await badge.getAttribute('data-state');
    assert.equal(await badge.textContent(),paused ? '已暂停' : '正在播放');
    log({seekTarget:target,paused,start,end,isPaused,remoteState});
    assert.equal(isPaused,paused);
    assert.ok(paused ? Math.abs(end-start)<.1 : end>start+.7);
    assert.equal(remoteState,paused ? 'paused':'playing');
  };
  await verify(await dragPosition(control,'#remote-position',.54),false);
  await control.bringToFront();
  const before = await player.locator('audio').evaluate(a=>a.currentTime);
  await control.locator('#strict-seek-forward').click();
  await verify(before+15,false);
  await verify(await dragPosition(player,'#strict-progress',.24),false);
  await player.locator('#strict-pause').click();
  await control.waitForFunction(()=>document.querySelector('#strict-selected-state').dataset.state==='paused'
    && document.querySelector('#strict-selected-state').textContent==='已暂停');
  await verify(await dragPosition(control,'#remote-position',.42),true);
  assert.equal(await player.evaluate(()=>naturalLoads),1);
  await player.locator('#strict-next').click();
  await control.waitForFunction(()=>document.querySelector('#strict-now-title').textContent==='自然切歌 3'
    && document.querySelector('#strict-selected-state').dataset.state==='playing'
    && document.querySelector('#strict-selected-state').textContent==='正在播放');
  // Lose the transport after the authoritative write but before its status read.
  await player.evaluate(()=>{
    const api = window.EmoStrictV2.StrictV2Client.prototype;
    const request = api.request;
    window.localWrites = 0;
    api.request = async function (action,...args) {
      const result = await request.call(this,action,...args);
      if (action==='queue.context.sync' && ++window.localWrites===1) {
        window.__emoStrictV2Acceptance.disconnectTransport();
      }
      return result;
    };
    window.restoreRequest = () => { api.request = request; };
  });
  await player.locator('#strict-prev').click();
  await player.waitForFunction(()=>localWrites===1 && !emoPlayer.ready());
  await player.evaluate(()=>window.__emoStrictV2Acceptance.reconnectTransport());
  await player.waitForFunction(()=>emoPlayer.ready() && !document.querySelector('audio').paused);
  await control.waitForFunction(()=>document.querySelector('#strict-now-title').textContent.startsWith('自然切歌 2')
    && document.querySelector('#strict-selected-state').dataset.state==='playing');
  assert.deepEqual(await player.evaluate(()=>{
    window.restoreRequest();
    return [localWrites,naturalLoads,emoPlayer.capture().index,emoPlayer.capture().queue,
      document.querySelector('#strict-player-error').textContent];
  }),[1,3,1,version+3,'']);
  log({acceptedSelectionRestoredOnce:true});
  log({naturalAdvance:true,reconnectWithoutReload:true,remoteAndLocalSeek:true});
}

async function verifyTrackReadFailures(home,player,smart) {
  const before = await player.evaluate(()=>emoPlayer.capture());
  const headers = {'X-Web-Account':await player.locator('body').getAttribute('data-account')};
  let reads = 0;
  const count = req=>{ if (req.url().endsWith('/player/smart-cards/night')) reads++; };
  player.on('request',count);
  for (const intercept of [
    route=>route.abort('failed'),
    route=>route.fulfill({status:503}),
    route=>route.fulfill({headers,contentType:'application/json',body:'{'}),
    route=>route.fulfill({headers,json:null})
  ]) {
    await player.route('**/player/smart-cards/night',intercept,{times:1});
    await smart.click();
    await home.locator('#music-notice button').waitFor();
    for (const page of [home,player]) {
      assert.match(await page.locator('#music-notice').innerText(),/曲目读取失败，请重新选择后重试/);
      await page.locator('#music-notice button').click();
    }
    assert.deepEqual(await player.evaluate(()=>emoPlayer.capture()),before);
    assert.ok(await player.locator('audio').evaluate(audio=>!audio.paused));
  }
  player.off('request',count);
  assert.equal(reads,4);
  assert.equal(await player.evaluate(async ()=>{
    const cancel = new AbortController();
    cancel.abort();
    try { await emoMusic.resolve({kind:'playSmartCard',key:'night'},cancel.signal); }
    catch (error) { return error.name; }
  }),'AbortError');
  log({trackReadErrors:reads,originalQueuePreserved:true,cancellationPreserved:true});
}

async function verifySelectionAndAccountMessages(browser, locale) {
  const zh = locale==='zh-CN';
  const home = await account(browser,'listener','Listen1',locale);
  const messages = () => home.locator('main .alert[role=alert]').allInnerTexts();
  assert.deepEqual(await messages(),[zh?'已登录。':'Logged in!']);
  const smart = home.locator('[data-play=playSmartCard][data-key=night]').first();
  const [player] = await Promise.all([home.waitForEvent('popup'),smart.click()]);
  await player.waitForFunction(()=>document.querySelectorAll('#strict-player-queue li').length>1);
  await home.waitForFunction(()=>document.querySelector('#music-notice').textContent.trim());
  if (await player.locator('#strict-play').isVisible()) await player.locator('#strict-play').click();
  await player.locator('#strict-next').click();
  await player.waitForFunction(()=>emoPlayer.capture().index===1 && document.querySelector('audio').currentTime>.4
    && !document.querySelector('audio').paused);

  let writes = 0;
  player.on('request',req=>{
    if (req.method()==='POST' && new URL(req.url()).pathname==='/emo/ws/') {
      writes += (req.postData()?.match(/"action":"queue\.context\.sync"/g) || []).length;
    }
  });
  const before = await player.evaluate(()=>{
    const audio = document.querySelector('audio');
    window.selectionLoads = 0;
    audio.addEventListener('loadstart',()=>window.selectionLoads++);
    return {capture:emoPlayer.capture(),url:audio.currentSrc,title:document.querySelector('#strict-now-playing').textContent};
  });
  const retry = zh ? /重新选择/ : /choose again/i;
  for (const change of [{streamUrl:true},{id:123}]) {
    await player.route('**/player/smart-cards/night',async route=>{
      const response = await route.fetch();
      const data = await response.json();
      Object.assign(data.tracks[0],change);
      await route.fulfill({response,json:data});
    },{times:1});
    await home.bringToFront();
    await smart.click();
    await home.locator('#music-notice button').waitFor();
    for (const page of [home,player]) {
      assert.match(await page.locator('#music-notice').innerText(),retry);
      await page.locator('#music-notice button').click();
    }
  }
  // The direct commit path must validate the last entry before caching even the first.
  const {tracks} = await (await home.context().request.get(base+'/player/smart-cards/night')).json();
  for (const change of [{streamUrl:'  '},{id:'  '},{streamUrl:true},{id:123}]) {
    const rejected = await player.evaluate(async rows=>{
      try { await emoPlayer.commit(rows,false); }
      catch (error) { return error.message; }
    },[{...tracks[1],title:'Unexpected metadata write'},{...tracks[0],...change}]);
    assert.match(rejected,retry);
  }
  await player.evaluate(()=>emoPlayer.render());
  assert.deepEqual(await player.evaluate(()=>emoPlayer.capture()),before.capture);
  assert.equal(await player.locator('#strict-now-playing').textContent(),before.title);
  const audio = player.locator('audio');
  const position = await audio.evaluate(a=>a.currentTime);
  await player.waitForFunction(t=>document.querySelector('audio').currentTime>t+.3,position);
  assert.deepEqual(await audio.evaluate(a=>[a.currentSrc,a.paused,a.error?.code,selectionLoads]),[before.url,false,undefined,0]);
  assert.equal(writes,0);
  await smart.click();
  await player.waitForFunction(rev=>emoPlayer.capture().index===0 && emoPlayer.capture().queue===rev+1
    && !document.querySelector('audio').paused && document.querySelector('audio').currentTime>0,before.capture.queue);
  assert.equal(writes,1);
  await player.close();

  await home.locator('.account-bar [data-bs-toggle=dropdown]').click();
  await home.locator('.account-bar form button').click();
  await home.waitForURL(base+'/user/login**');
  assert.deepEqual(await messages(),[zh?'已退出登录。':'Logged out!']);
  await home.setViewportSize({width:390,height:844});
  await home.goto(base+'/user/register');
  await Promise.all([home.waitForNavigation(),home.locator('main form button[type=submit]').first().click()]);
  assert.deepEqual(await messages(),zh?['请填写用户名。','请填写密码。']:['The name is required.','Please provide a password.']);
  await home.context().close();
  log({locale,invalidSelectionNoWrite:true,validRetryWrites:writes,accountFeedback:true});
}

async function verifyHandoffConfirmation(control,player,playerId,otherId) {
  await player.locator('#strict-pause').click();
  await player.waitForFunction(()=>document.querySelector('audio').paused);
  const title = await player.locator('#strict-now-playing').innerText();
  const prompts = [];
  let release, missing = true, starts = 0;
  const pending = new Promise(resolve=>release=resolve);
  const intercept = async route=>{
    if (missing) return route.fulfill({json:{}});
    await pending;
    await route.continue();
  };
  const dismiss = dialog=>{ prompts.push(dialog.message()); return dialog.dismiss(); };
  const count = req=>{
    if (req.method()==='POST' && req.postData()?.includes('"playback.handoff.start"')) starts++;
  };
  control.on('dialog',dismiss);
  control.on('request',count);
  await control.route('**/control/track-meta?**',intercept);
  await control.goto(base+'/control');
  await control.locator('#mixer-devices [data-client-id="'+playerId+'"] .open-player').click();
  await control.locator('[data-bs-target="#strict-handoff-tab"]').click();
  const target = control.locator('#strict-handoff-target');
  const start = control.locator('#strict-handoff-start');
  await target.selectOption(otherId);
  await control.waitForFunction(()=>document.querySelector('#strict-now-title').textContent.includes('刷新重试'));
  assert.ok(await start.isDisabled());
  missing = false;
  await control.locator('#strict-refresh-devices').click();
  await control.waitForFunction(()=>document.querySelector('#strict-now-title').textContent.includes('正在加载'));
  assert.ok(await start.isDisabled());
  await target.selectOption('');
  release();
  await control.waitForFunction(name=>document.querySelector('#strict-now-title').textContent===name,title);
  assert.equal(await target.inputValue(),'');
  assert.ok(await start.isDisabled());
  assert.deepEqual(prompts,[]);
  await target.selectOption(otherId);
  await control.waitForFunction(()=>document.querySelector('#strict-selected-state').dataset.state==='paused');
  const source = await player.evaluate(()=>emoPlayer.capture());
  await start.click();
  assert.equal(prompts.length,1);
  const [from,to] = prompts[0].split(' · ')[0].split(' → ');
  assert.ok(from.endsWith('('+playerId.slice(-8)+')') && to.endsWith('('+otherId.slice(-8)+')'));
  assert.ok(prompts[0].includes(title) && prompts[0].includes('目标将开始播放'));
  assert.match(prompts[0],/\d+:\d\d/);
  assert.doesNotMatch(prompts[0],/web-player-|[a-f0-9]{8}-[a-f0-9]{4}-/i);
  assert.equal(starts,0);
  assert.deepEqual(await player.evaluate(()=>emoPlayer.capture()),source);
  assert.ok(await player.locator('audio').evaluate(audio=>audio.paused));
  control.off('dialog',dismiss);
  control.off('request',count);
  await control.unroute('**/control/track-meta?**',intercept);
  await player.locator('#strict-play').click();
  log({handoffMissingRetry:true,handoffSelectionChangedWhileLoading:true,pausedHandoffCancelled:true});
}

async function verifySelectionBoundaries(control,player,second,otherHome) {
  const snapshot = () => control.evaluate(()=>__emoStrictV2Acceptance.snapshot());
  const id = await player.evaluate(()=>__emoStrictV2Acceptance.clientId);
  const other = await second.evaluate(()=>__emoStrictV2Acceptance.clientId);
  const card = target => control.locator('#mixer-devices [data-client-id="'+target+'"]');
  const choose = async target => {
    await card(target).locator('.choose-source').click();
    await control.waitForFunction(key=>{
      const current = __emoStrictV2Acceptance.snapshot();
      return current.authorityClientId===key && current.selectedContextId;
    },target);
  };
  const disconnectSecond = async () => {
    await second.evaluate(()=>__emoStrictV2Acceptance.disconnectTransport());
    await control.waitForFunction(()=>!__emoStrictV2Acceptance.snapshot().selectedClientId);
    assert.equal((await snapshot()).selectedContextId,null);
  };
  await control.goto(base+'/control');
  await choose(other);
  await disconnectSecond();
  await choose(id);
  const chosen = await snapshot();
  await second.evaluate(()=>__emoStrictV2Acceptance.reconnectTransport());
  await second.waitForFunction(()=>emoPlayer.ready());
  await card(other).waitFor();
  assert.equal((await snapshot()).selectedContextId,chosen.selectedContextId);

  // Keep the client ID, but start a new device session in the disposable profile.
  await choose(other);
  const previous = await snapshot();
  await disconnectSecond();
  await second.close();
  await otherHome.evaluate(()=>{
    localStorage.removeItem('emosonic.webPlayer.deviceSessionId.v2');
    localStorage.removeItem('emosonic.webPlayer.playbackContextId.v2');
  });
  const replacement = await otherHome.context().newPage();
  await replacement.goto(base+'/player');
  await replacement.waitForFunction(()=>window.emoPlayer?.ready());
  const session = await replacement.evaluate(()=>__emoStrictV2Acceptance.deviceSessionId);
  assert.notEqual(session,previous.authorityDeviceSessionId);
  await card(other).waitFor();
  assert.equal(await card(other).getAttribute('data-session'),session);
  assert.equal((await snapshot()).selectedClientId,null);
  assert.equal((await snapshot()).selectedContextId,null);
  await choose(other);
  assert.equal((await snapshot()).authorityDeviceSessionId,session);
  log({explicitSelectionPreserved:true,newSessionRequiresSelection:true});
}

async function verifyBilingualNotices(browser) {
  const page = await account(browser,'alice','Alic3');
  const check = async (zh,en) => {
    const alert = page.locator('main .alert[role=alert]');
    assert.deepEqual(await alert.allInnerTexts(),[zh]);
    for (const [language,expected] of [['en',en],['zh',zh]]) {
      await page.locator('.account-bar [data-bs-toggle=dropdown]').click();
      await page.locator('[data-language-toggle='+language+']').click();
      await page.keyboard.press('Escape');
      assert.deepEqual(await alert.allInnerTexts(),[expected]);
    }
  };
  await page.goto(base+'/playlist');
  const input = page.locator('main input[name=name]');
  const submit = async name => {
    await input.fill(name);
    await Promise.all([page.waitForNavigation(),input.press('Enter')]);
  };
  await submit('   ');
  await check('请填写有效的歌单名称。','Missing or invalid playlist name.');
  const name = 'Temporary notice test';
  await submit(name);
  const edit = page.locator('main details summary');
  await edit.click();
  await submit('   ');
  await check('请填写有效的歌单名称。','Missing or invalid playlist name');
  await edit.click();
  assert.equal(await input.inputValue(),name);
  await page.locator('button[data-bs-target="#confirm-delete"]').click();
  await Promise.all([page.waitForNavigation(),page.locator('#confirm-delete.show .btn-danger').click()]);
  await check('歌单已删除。','Playlist deleted');
  assert.equal(await page.locator('a.song-copy').filter({hasText:name}).count(),0);
  await page.goto(base+'/folder');
  await check('后台服务不可用，无法在网页上扫描曲库。请使用命令行扫描。',
    "The daemon is unavailable, can't scan from the web interface, use the CLI to do so.");
  await page.context().close();
  log({bilingualPlaylistAndDaemonNotices:true});
}

async function verifyArtistBiography(page) {
  const details = /\/rest\/getArtistInfo2(?:\.view)?\?/;
  const editor = page.locator('#editModal.show');
  const bio = editor.locator('#biography');
  const apply = editor.locator('button[type=submit]');
  const primary = editor.locator('#primaryArtist');
  const post = req => req.url()===base+'/artists' && req.method()==='POST';
  const writes = [];
  page.on('request',req => { if (post(req)) writes.push(req); });
  await page.goto(base+'/metadata?tab=artists');
  const cards = page.locator('.artist-card');
  await cards.nth(1).waitFor();
  const [source,target] = await cards.evaluateAll(nodes => nodes.slice(0,2).map(n=>n.dataset.artistCardId));
  const card = id => page.locator('[data-artist-card-id="'+id+'"]');
  const ready = async value => {
    await editor.locator('#biographyLoading').waitFor({state:'hidden'});
    assert.ok(await editor.locator('#biographyFailed').isHidden());
    if (value!==undefined) assert.equal(await bio.inputValue(),value);
  };
  const reopen = async (id,value) => {
    await page.reload();
    await card(id).click();
    await ready(value);
  };
  const save = async (id,includesBio) => {
    const before = writes.length;
    const [reply] = await Promise.all([page.waitForResponse(r=>post(r.request())),apply.click()]);
    assert.equal(reply.status(),200);
    await editor.waitFor({state:'hidden'});
    assert.equal(writes.length,before+1);
    assert.equal(writes.at(-1).postDataBuffer().includes(Buffer.from('name="biography"')),includesBio);
    assert.ok(await card(id).evaluate(n=>n===document.activeElement));
  };
  const seed = 'Original biography';
  await card(source).click();
  await ready();
  await bio.fill(seed);
  await save(source,true);

  // Hold the real response until after an attempted submit, then test a user edit.
  for (const edit of [false,true]) {
    let release;
    const hold = new Promise(resolve=>release=resolve);
    await page.route(details,async route => {
      const response = await route.fetch();
      await hold;
      await route.fulfill({response});
    },{times:1});
    const before = writes.length;
    try {
      await card(source).click();
      await editor.locator('#biographyLoading').waitFor();
      assert.ok(await apply.isDisabled());
      await primary.press('Enter');
      assert.ok(await editor.isVisible());
      assert.equal(writes.length,before);
      if (edit) await bio.fill('Typed while loading');
    } finally { release(); }
    await ready(edit?'Typed while loading':seed);
    assert.equal(writes.length,before);
    if (edit) await save(source,true);
    else await page.keyboard.press('Escape');
  }
  await page.route(details,route=>route.abort('failed'),{times:1});
  await card(source).click();
  await editor.locator('#retryBiography').waitFor();
  assert.ok(await apply.isDisabled());
  await editor.locator('#retryBiography').click();
  assert.ok(await bio.evaluate(node=>node===document.activeElement));
  await ready('Typed while loading');
  assert.ok(await apply.isDisabled());
  await bio.clear();
  await save(source,true);
  await reopen(source,'');
  await page.keyboard.press('Escape');
  await page.route(details,route=>route.fulfill({json:{'subsonic-response':{status:'failed'}}}),{times:1});
  await card(source).click();
  await editor.locator('#retryBiography').waitFor();
  await bio.fill(seed);
  await save(source,true);

  // Replacing the photo with unavailable details must omit the biography.
  await page.route(details,route=>route.fulfill({status:503,body:'unavailable'}),{times:1});
  await card(source).click();
  await editor.locator('#retryBiography').waitFor();
  assert.ok(await apply.isDisabled());
  await editor.locator('#artistPhoto').setInputFiles(path.join(__dirname,'../assets/cover.jpg'));
  await save(source,false);
  await reopen(source,seed);
  await page.keyboard.press('Escape');

  // A loaded but untouched source biography must not replace the target's text.
  await card(target).click();
  await ready();
  const name = await editor.locator('#artistName').inputValue();
  await bio.fill('Keep target');
  await save(target,true);
  await card(source).click();
  await ready(seed);
  await primary.fill(name);
  await save(target,false);
  await reopen(target,'Keep target');
  await page.keyboard.press('Escape');
  assert.equal(writes.length,7);
  log({artistBiographyGuard:true,explicitClear:true,photoAndMergePreserved:true,writes:writes.length});
}

async function verifyArtistSaveFailures(page) {
  const jpeg = path.join(__dirname,'../assets/cover.jpg');
  const broken = {name:'partial.jpg',mimeType:'image/jpeg',buffer:fs.readFileSync(jpeg).subarray(0,6)};
  const editor = page.locator('#editModal.show');
  const apply = editor.locator('button[type=submit]');
  const primary = editor.locator('#primaryArtist');
  const bio = editor.locator('#biography');
  const file = editor.locator('#artistPhoto');
  const post = req => req.url()===base+'/artists' && req.method()==='POST';
  let writes = 0;
  page.on('request',req=>{ if (post(req)) writes++; });
  await page.goto(base+'/metadata?tab=artists');
  const cards = page.locator('.artist-card');
  await cards.nth(1).waitFor();
  const [source,target] = await cards.evaluateAll(nodes=>nodes.slice(0,2).map(n=>n.dataset.artistCardId));
  const card = id => page.locator('[data-artist-card-id="'+id+'"]');
  const name = await card(target).getAttribute('data-artist-name');
  const focused = locator => locator.evaluate(el=>el===document.activeElement);
  const open = async id => {
    await card(id).click();
    await editor.locator('#biographyLoading').waitFor({state:'hidden'});
    assert.ok(await editor.locator('#biographyFailed').isHidden());
  };
  const escape = async () => {
    await page.keyboard.press('Escape');
    await editor.waitFor({state:'hidden'});
    assert.ok(await focused(card(source)));
  };
  const reject = async (status,method) => {
    const before = writes;
    if (method==='keyboard') {
      await file.focus();
      await page.keyboard.press('Tab');
      assert.ok(await focused(apply));
    }
    const [response,message] = await Promise.all([
      page.waitForResponse(r=>post(r.request())),
      page.waitForEvent('dialog').then(async dialog=>{await dialog.accept();return dialog.message();}),
      method==='click' ? apply.click() : method==='field' ? primary.press('Enter') : page.keyboard.press('Enter')
    ]);
    assert.equal(response.status(),status);
    await editor.locator('button[type=submit]:enabled').waitFor();
    assert.equal(writes,before+1);
    assert.ok(await focused(method==='field'?primary:apply));
    return message;
  };
  for (const method of ['click','keyboard','field']) {
    await open(source);
    await bio.fill('Keep this draft');
    await page.route(base+'/artists',route=>route.fulfill({status:503,json:{message:'503'}}),{times:1});
    await reject(503,method);
    assert.equal(await bio.inputValue(),'Keep this draft');
    await escape();
  }
  for (const lang of ['zh','en']) {
    await page.locator('.account-bar [data-bs-toggle=dropdown]').click();
    await page.locator('[data-language-toggle='+lang+']').click();
    await page.keyboard.press('Escape');
    const invalid = lang==='zh'?'保存失败：图片无法读取，请重新选择。':'Save failed: Invalid artist image';
    await open(source);
    await file.setInputFiles(broken);
    assert.equal(await reject(400,'click'),invalid);
    await escape();
    await open(source);
    await primary.fill(name);
    await file.setInputFiles(broken);
    assert.equal(await reject(400,'keyboard'),invalid);
    assert.equal(await primary.inputValue(),name);
    if (lang==='zh') {
      await escape();
      await page.reload();
      await card(source).waitFor();
      assert.ok(await card(target).isVisible());
    }
  }
  const before = writes;
  await file.setInputFiles(jpeg);
  const [saved] = await Promise.all([page.waitForResponse(r=>post(r.request())),apply.click()]);
  assert.equal(saved.status(),200);
  await editor.waitFor({state:'hidden'});
  assert.equal(writes,before+1);
  assert.ok(await focused(card(target)));
  await page.reload();
  await card(target).waitFor();
  assert.equal(await card(source).count(),0);
  await page.context().close();
  log({artistSaveFailureFocus:true,invalidArtistImageBilingual:true,photoRetryMergedOnce:true});
}

async function verifyReviewTabsAndStatus(page, url) {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  const edits = '**/static/js/review-edits.js*';
  const posts = [];
  page.on('request', request => {
    if (request.method()==='POST' && request.url().includes('/metadata/review-tasks/')) posts.push(request.url());
  });
  const tab = name => page.locator('[data-review-tab='+name+']');
  const check = async name => {
    assert.equal(await page.locator('[data-review-tab][aria-selected=true].active').getAttribute('data-review-tab'),name);
    assert.equal(await page.locator('[data-review-panel]:visible').getAttribute('data-review-panel'),name);
    assert.equal(new URL(page.url()).searchParams.get('section'),name);
  };
  await page.route(edits,async route => { await blocked; await route.continue(); },{times:1});
  const requested = page.waitForRequest(edits);
  await page.goto(url,{waitUntil:'commit'});
  try {
    await requested;
    assert.equal(await tab('artists').innerText(),'艺人');
    assert.equal(await page.locator('[data-review-summary-status]').innerText(),'待处理');
    assert.equal(await page.locator('.metadata-review-issue-chip').first().innerText(),'缺少发行年份');
    await tab('artists').click();
    assert.equal(await page.evaluate(()=>document.readyState),'loading');
    await check('artists');
  } finally { release(); }
  await page.waitForLoadState('load');
  await check('artists');
  const bio = page.locator('[data-review-artist-form] textarea').first();
  const original = await bio.inputValue();
  await bio.fill('Pending / Missing release year');
  for (const name of ['tracks','album','artists']) {
    await tab(name).press('Enter');
    await check(name);
  }
  assert.equal(await bio.inputValue(),'Pending / Missing release year');
  const dialog = page.waitForEvent('dialog');
  const confirming = page.locator('[data-review-task-label=confirm]').click();
  const warning = await dialog;
  await warning.dismiss();
  await confirming;
  assert.equal(warning.type(),'alert');
  assert.equal(posts.length,0);
  await bio.fill(original);
  await page.reload();
  await check('artists');
  await tab('album').click();
  const status = page.locator('[data-review-summary-status]');
  const issues = page.locator('[data-review-issue-status-list]');
  const ready = page.locator('[data-review-ready-to-confirm]');
  assert.equal(await status.innerText(),'待处理');
  assert.match(await issues.innerText(),/缺少发行年份：等待修改/);
  await page.locator('#review-album-year').fill('2006');
  assert.match(await issues.innerText(),/保存后将解决/);
  await page.locator('#review-album-form button[type=submit]').click();
  await page.locator('[data-review-ready-to-confirm-banner]:visible').waitFor();
  for (const lang of ['en','zh']) {
    await page.locator('.account-bar [data-bs-toggle=dropdown]').click();
    await page.locator('[data-language-toggle='+lang+']').click();
    await page.keyboard.press('Escape');
    assert.equal(await status.innerText(),lang==='zh'?'待处理':'pending');
    assert.match(await issues.innerText(),lang==='zh'?/缺少发行年份：已解决/:/Missing release year: Resolved/);
    assert.match(await ready.innerText(),lang==='zh'?/现在可以确认/:/can confirm/);
    assert.match(await page.locator('#metadata-review-feedback').innerText(),lang==='zh'?/专辑资料已更新/:/album updated/);
  }
  await page.reload();
  await check('album');
  assert.match(await ready.innerText(),/现在可以确认/);
  assert.deepEqual(await page.locator('[data-review-detected]').allInnerTexts(),
    ['缺少发行年份 · 已解决','缺少发行年份 · 已解决']);
  assert.equal(posts.length,1);
  await page.context().close();
  log({reviewEarlyInput:true,reviewDraftProtected:true,reviewStatusBilingual:true});
}

async function verifyReviewArtistSave(page, url) {
  const form = page.locator('[data-review-artist-form]').first();
  const bio = form.locator('[name=biography]');
  const primary = form.locator('[name=primary_name]');
  const file = form.locator('[name=artist_photo]');
  const feedback = page.locator('#metadata-review-feedback');
  const photo = path.join(__dirname,'../assets/cover.jpg');
  const open = async () => {
    await page.goto(url);
    await page.locator('[data-review-tab=artists]').click();
    await bio.waitFor();
  };
  const submit = async (status, includeBio) => {
    const action = await form.evaluate(node=>node.action);
    const [response] = await Promise.all([
      page.waitForResponse(r=>r.url()===action && r.request().method()==='POST'),
      form.locator('button[type=submit]').click()
    ]);
    assert.equal(response.status(),status);
    assert.equal(response.request().postDataBuffer().includes(Buffer.from('name="biography"')),includeBio);
    await page.waitForFunction(()=>!document.querySelector('[data-review-artist-form] textarea').disabled);
    assert.equal(await feedback.innerText(),status===400?'图片无法读取，请重新选择。':'艺人资料已更新。');
  };
  await open();
  const sourceName = await form.locator('input[readonly]').inputValue();
  await bio.fill('Source biography');
  await submit(200,true);
  await page.goto(base+'/metadata?tab=artists');
  const target = page.locator('.artist-card').filter({hasNotText:sourceName}).first();
  const targetName = await target.getAttribute('data-artist-name');
  await target.click();
  await page.locator('#biography').fill('Target biography');
  await page.locator('#editForm button[type=submit]').click();
  await page.locator('#editModal').waitFor({state:'hidden'});
  await open();
  assert.equal(await bio.inputValue(),'Source biography');
  await primary.fill(targetName);
  await file.setInputFiles({name:'bad.jpg',mimeType:'image/jpeg',buffer:fs.readFileSync(photo).subarray(0,6)});
  await submit(400,false);
  assert.equal(await bio.inputValue(),'Source biography');
  assert.equal(await primary.inputValue(),targetName);
  assert.ok(await form.locator('[data-review-artist-fallback]').isVisible());
  await file.setInputFiles(photo);
  await submit(200,false);
  assert.ok(await form.locator('[data-review-artist-fallback]').isHidden());
  assert.equal(await bio.inputValue(),'Target biography');
  await bio.clear();
  await submit(200,true);
  await open();
  assert.equal(await form.locator('input[readonly]').inputValue(),targetName);
  assert.equal(await bio.inputValue(),'');
  assert.equal(await primary.inputValue(),'');

  // A photo-only retry must repaint this artist, leaving the album cover alone.
  const portrait = form.locator('[data-review-artist-image-preview]');
  const album = page.locator('.metadata-review-hero .metadata-review-cover');
  const pixels = image => image.evaluate(async node => {
    await node.decode();
    const canvas = document.createElement('canvas');
    // Comparing a scaled thumbnail can introduce rounding differences on reload.
    canvas.width = node.naturalWidth;
    canvas.height = node.naturalHeight;
    const ctx = canvas.getContext('2d',{willReadFrequently:true});
    ctx.drawImage(node,0,0);
    return {png:canvas.toDataURL(),first:Array.from(ctx.getImageData(0,0,1,1).data)};
  });
  const original = await pixels(portrait);
  const cover = await pixels(album);
  await file.setInputFiles({name:'bad.jpg',mimeType:'image/jpeg',buffer:fs.readFileSync(photo).subarray(0,6)});
  await submit(400,false);
  assert.deepEqual(await pixels(portrait),original);
  await file.setInputFiles({name:'black.png',mimeType:'image/png',
    buffer:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=','base64')});
  await submit(200,false);
  const saved = await pixels(portrait);
  assert.notEqual(saved.png,original.png);
  assert.deepEqual(saved.first,[0,0,0,255]);
  assert.deepEqual(await pixels(album),cover);
  await open();
  assert.deepEqual(await pixels(portrait),saved);
  assert.deepEqual(await pixels(album),cover);
  await page.context().close();
  log({artistReviewRetry:true,untouchedBiographyOmitted:true,explicitClearPersisted:true,portraitRefreshed:true});
}

async function verifyMetadataFields(page) {
  const viewport = page.viewportSize();
  const scheme = await page.evaluate(() => document.documentElement.dataset.bsTheme);
  const checkField = async field => {
    const ratios = await field.evaluate(node => {
      const style = getComputedStyle(node);
      const luminance = color => color.match(/\d+/g).slice(0,3).reduce((sum,value,i) => {
        const s = value/255;
        return sum + [0.2126,0.7152,0.0722][i]*(s<=0.04045 ? s/12.92 : ((s+0.055)/1.055)**2.4);
      },0);
      const bg = luminance(style.backgroundColor);
      const colors = [style.color,style.caretColor];
      if (node.placeholder) colors.push(getComputedStyle(node,'::placeholder').color);
      return colors.map(luminance).map(fg => (Math.max(fg,bg)+0.05)/(Math.min(fg,bg)+0.05));
    });
    assert.ok(ratios.every(value => value>=4.5),JSON.stringify(ratios));
  };
  for (const colorScheme of ['dark','light']) {
    await page.emulateMedia({colorScheme});
    for (const [width,height] of [[390,844],[1440,900]]) {
      await page.setViewportSize({width,height});
      for (const tab of ['albums','artists']) {
        await page.goto(base+'/metadata?tab='+tab);
        await page.waitForFunction(theme => document.documentElement.dataset.bsTheme===theme,colorScheme);
        const input = page.locator('.album-search-field input,.artist-search-field input');
        await input.fill('南窗');
        await checkField(input);
        assert.ok(await input.evaluate(node => node.matches(':focus') && getComputedStyle(node).outlineStyle!=='none'));
        assert.ok(await input.evaluate(node => node.parentElement.getBoundingClientRect().bottom
          - node.getBoundingClientRect().bottom < 2));
        await input.clear();
      }
      const card = page.locator('.artist-card').first();
      await card.click();
      const modal = page.locator('#editModal.show');
      await modal.locator('#primaryArtist').fill('南窗');
      await modal.locator('#biography').fill('临时简介');
      for (const selector of ['#artistName','#primaryArtist','#biography']) await checkField(modal.locator(selector));
      const apply = modal.locator('button[type=submit]');
      const cancel = modal.locator('.form-actions button[type=button]');
      for (const button of [apply,cancel]) {
        const box = await button.boundingBox();
        assert.ok(box.width>=44 && box.height>=44 && box.y>=0 && box.y+box.height<=height);
        await button.click({trial:true});
      }
      await cancel.click();
      await modal.waitFor({state:'hidden'});
      assert.ok(await card.evaluate(node => document.activeElement===node));
      await page.keyboard.press('Enter');
      await modal.waitFor();
      await page.keyboard.press('Escape');
      await modal.waitFor({state:'hidden'});
      assert.ok(await card.evaluate(node => document.activeElement===node));
      if (width===1440) {
        const language = colorScheme==='dark' ? 'zh' : 'en';
        await page.locator('.account-bar [data-bs-toggle=dropdown]').click();
        await page.locator('[data-language-toggle='+language+']').click();
        await page.keyboard.press('Escape');
        await card.click();
        const text = 'Temporary biography '+language;
        await modal.locator('#biography').fill(text);
        const [response] = await Promise.all([
          page.waitForResponse(r => r.url()===base+'/artists' && r.request().method()==='POST'),
          apply.click()
        ]);
        assert.equal((await response.json()).message,'artist metadata updated');
        await modal.waitFor({state:'hidden'});
        const toast = page.locator('#successToast .toast-message');
        await toast.waitFor();
        assert.equal(await toast.innerText(),language==='zh'?'艺人资料已更新。':'artist metadata updated');
        assert.ok(await card.evaluate(node => document.activeElement===node));
        await page.reload();
        await card.click();
        await page.waitForFunction(value => document.getElementById('biography').value===value,text);
        await cancel.click();
      }
    }
  }
  await page.setViewportSize(viewport);
  await page.emulateMedia({colorScheme:scheme});
  log({metadataFieldContrast:true,artistEditorReachable:true,artistSavedBilingual:true});
}

async function verifyChineseForms(page) {
  const submit = async (button,expected) => {
    await Promise.all([page.waitForNavigation({waitUntil:'load'}),button.click()]);
    assert.match(await page.locator('main .alert').first().innerText(),expected);
  };
  await page.goto(base+'/music-requests?status=pending');
  const form = page.locator('main form:has(#artist-name)');
  const send = form.locator('button[type=submit]');
  await form.locator('#artist-name').fill('测试歌手');
  await form.locator('[name=note]').fill('保留备注');
  await submit(send,/请填写专辑名/);
  assert.equal(await form.locator('[name=note]').inputValue(),'保留备注');
  await form.locator('[name=album_name]').fill('测试专辑');
  await submit(send,/已保存点歌请求/);
  assert.equal(new URL(page.url()).searchParams.get('status'),'pending');
  for (const [status,action,message] of [
    ['pending','dismiss',/已忽略审阅任务/],['dismissed','reopen',/已重新打开审阅任务/]
  ]) {
    await page.goto(base+'/metadata?tab=inbox&status='+status);
    await submit(page.locator('main form[action$="/'+action+'"] button').first(),message);
    assert.equal(new URL(page.url()).searchParams.get('status'),status);
  }
  log({chineseRequestsAndReviews:true});
}

async function run(browser) {
  const home = await account(browser,'alice','Alic3');
  const context = home.context();
  const smart = home.locator('[data-play=playSmartCard][data-key=night]').first();
  await smart.waitFor({state:'visible'});
  const playlist = await (await context.request.get(base+'/player/smart-cards/night')).json();
  let reads = 0, writes = 0;
  const polling = [];
  context.on('request',request => {
    if(request.url().endsWith('/player/smart-cards/night')) reads++;
    if (request.method()==='POST' && new URL(request.url()).pathname==='/emo/ws/') {
      writes += (request.postData()?.match(/"action":"queue\.context\.sync"/g) || []).length;
    }
  });
  context.on('response',response => {
    const url = new URL(response.url());
    if (url.pathname==='/emo/ws/' && url.searchParams.get('transport')==='polling'
        && response.request().method()==='GET') polling.push(response.headers()['content-length']);
  });
  const opened = context.waitForEvent('page');
  await smart.click();
  const player = await opened;
  await player.waitForLoadState('domcontentloaded');
  await player.waitForFunction(() => window.emoPlayer?.ready());
  try {
    await player.waitForFunction(count=>document.querySelectorAll('#strict-player-queue li').length === count,playlist.tracks.length);
  } catch(error) {
    log({home:await home.locator('#music-notice').innerText(),player:await player.locator('body').innerText(),reads});
    throw error;
  }
  assert.equal(reads,1);
  assert.equal(player.url(),base+'/player');
  const first = await player.evaluate(()=>window.__emoStrictV2Acceptance.snapshot());
  log({cold:first.contextId,reads});
  await home.waitForFunction(()=>/已入队|网页正在播放/.test(document.querySelector('#music-notice').textContent));
  if (await player.locator('#strict-play').isVisible()) await player.locator('#strict-play').click();
  await player.waitForFunction(()=>!document.querySelector('audio').paused);
  assert.equal(reads,1);
  assert.equal(writes,1);
  assert.ok(polling.length && polling.every(n => Number(n)>0));
  await home.bringToFront();
  const coldRevision = await player.evaluate(()=>emoPlayer.capture().queue);
  await home.locator('.alert .btn-close').first().click();
  await home.locator('#music-notice').evaluate(node=>node.replaceChildren());
  await smart.click();
  await home.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('网页正在播放')).catch(async error=>{
    log({warmNotice:await home.locator('#music-notice').textContent(),reads,log:(await player.locator('#strict-player-log').textContent()).split('\n').filter(line=>line.includes('error')).slice(-5),
      playerError:await player.locator('#strict-player-error').textContent(),snapshot:await player.evaluate(()=>emoPlayer.capture())});
    throw error;
  });
  assert.equal(context.pages().length,2);
  assert.equal(reads,2);
  assert.equal(writes,2);
  log({warm:true,reads,writes});
  await player.waitForFunction(before=>emoPlayer.capture().queue===before+1,coldRevision);
  const stable = await player.evaluate(()=>emoPlayer.capture());
  await smart.evaluate(btn=>btn.dataset.revision='changed');
  await smart.click();
  await home.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('已变化'));
  assert.deepEqual(await player.evaluate(()=>emoPlayer.capture()),stable);
  await smart.evaluate((btn,revision)=>btn.dataset.revision=revision,playlist.revision);
  await home.locator('#music-notice button').click();
  await player.locator('#music-notice button').click();
  log({staleListRejected:true});
  await verifyTrackReadFailures(home,player,smart);
  const otherHome = await account(browser,'alice','Alic3');
  const second = await otherHome.context().newPage();
  await second.goto(base+'/player');
  await second.waitForFunction(()=>window.emoPlayer?.ready());
  const otherId = await second.evaluate(()=>window.__emoStrictV2Acceptance.clientId);
  const control = await context.newPage();
  const playerId = await player.evaluate(()=>window.__emoStrictV2Acceptance.clientId);
  await verifyHandoffConfirmation(control,player,playerId,otherId);
  await control.goto(base+'/control');
  const card = control.locator(`#mixer-devices [data-client-id="${playerId}"]`);
  try {
    await card.locator('.choose-source').click({timeout:22000});
  } catch (error) {
    log({detail:await control.locator('body').innerText(),errors,playerId,otherId,
      state:await control.evaluate(()=>window.__emoStrictV2Acceptance?.snapshot())});
    throw error;
  }
  await control.waitForFunction(()=>window.__emoStrictV2Acceptance.snapshot().selectedContextId);
  const member = control.locator(`#mixer-devices [data-client-id="${otherId}"] input[type=checkbox]`);
  await member.click();
  log({member:await member.isChecked(),source:await control.locator('#mixer-summary').textContent()});
  assert.ok(await member.isChecked());
  assert.equal(await control.locator('#strict-control-error').isVisible(),false);
  await member.uncheck();
  const volume = card.locator('input[type=range]');
  const otherVolume = control.locator(`#mixer-devices [data-client-id="${otherId}"] input[type=range]`);
  await volume.press('ArrowLeft');
  await otherVolume.press('ArrowRight');
  await volume.press('ArrowLeft');
  await player.waitForFunction(()=>Math.round(document.querySelector('audio').volume*100)===68);
  await second.waitForFunction(()=>Math.round(document.querySelector('audio').volume*100)===71);
  log({interleavedVolumes:[68,71]});
  const admin = await context.newPage();
  await admin.goto(base+'/devices');
  await home.evaluate(()=>emoMusic.refresh());
  await home.waitForFunction(()=>document.querySelectorAll('#home-devices .summary-link').length===2);
  const deviceNames = await home.locator('#home-devices .summary-link strong').allTextContents();
  for (const id of [playerId,otherId]) assert.ok(deviceNames.some(name=>name.includes(id.slice(-8))));
  for (const [name,page] of Object.entries({home,player,control,admin})) {
    await page.bringToFront();
    await page.evaluate(async ()=>{
      document.activeElement?.blur();
      await emoMusic.refresh();
    });
    await page.mouse.move(0,0);
    for(const [device,width,height] of [['desktop',1440,900],['phone',390,844]]) {
      await page.setViewportSize({width,height});
      for(const theme of ['dark','light']) {
        await page.emulateMedia({colorScheme:theme,reducedMotion:'reduce'});
        await page.waitForFunction(t=>document.documentElement.dataset.bsTheme===t,theme);
        await snap(page,name+'-'+device+'-'+theme);
      }
    }
  }
  for(const width of [780,781,1120,1121]) {
    await home.setViewportSize({width,height:900});
    const check = await home.evaluate(()=>[document.querySelector('.bottom-nav').offsetHeight>0,
      getComputedStyle(document.querySelector('.poster-grid')).gridTemplateColumns.split(' ').length,
      document.documentElement.scrollWidth-innerWidth]);
    log({width,check});
    assert.deepEqual(check,[width<=780,width<=780?1:width<=1120?2:4,0]);
  }
  await home.setViewportSize({width:390,height:844});
  assert.deepEqual(await home.locator('.bottom-nav a').allInnerTexts(),['首页','歌单','播放','中控']);
  for (const page of [home,player,control,admin]) {
    assert.deepEqual(await page.evaluate(()=>Array.from(document.querySelectorAll(
      '.bottom-nav a,.app-bar button,.heading-actions .btn,.transport .btn,.mixer-grid .btn,.player-panel .nav-link,.monitor-table .btn'
    )).filter(item=>item.offsetWidth && (item.offsetHeight<44 || item.offsetWidth<44)).map(item=>item.outerHTML)),[]);
  }
  const queue = player.locator('#strict-player-queue li');
  assert.ok(await queue.evaluateAll(rows=>rows.length>=6 && rows.every(row=>row.offsetHeight<100
    && [...row.querySelectorAll('button')].every(b=>b.offsetWidth>=44&&b.offsetHeight>=44))));
  const current = await player.locator('audio').evaluate(audio=>{
    window.reloads = 0;
    audio.addEventListener('loadstart',()=>window.reloads++);
    return {id:audio.dataset.trackId,position:audio.currentTime};
  });
  const lastTitle = await queue.last().locator('strong').innerText();
  await queue.last().locator('[title="上移"]').click();
  await player.waitForFunction(title=>document.querySelector('#strict-player-queue li:nth-last-child(2) strong').textContent===title,lastTitle);
  assert.ok(await player.locator('audio').evaluate((audio,prior)=>!audio.paused && audio.dataset.trackId===prior.id
    && audio.currentTime>=prior.position && window.reloads===0,current));
  const oversize = await player.evaluate(async track=>{
    const before = emoPlayer.capture();
    try {
      await emoPlayer.commit(Array.from({length:1001},(_,i)=>({...track,id:'oversize-'+i})),false,before);
    } catch(error) {
      return error.message.includes('1000') && before.queue===emoPlayer.capture().queue;
    }
  },playlist.tracks[0]);
  assert.ok(oversize);
  log({nonCurrentEditNoReload:true,oversizeRejected:true});
  const intent = new URLSearchParams({clientId:playerId,
    deviceSessionId:await player.evaluate(()=>window.__emoStrictV2Acceptance.deviceSessionId),
    playTrack:playlist.tracks[1].id});
  await control.bringToFront();
  await control.goto(base+'/control?'+intent);
  control.once('dialog', dialog=>dialog.accept());
  try {
    await control.locator('#remote-replace').click();
    await control.waitForFunction(()=>document.querySelector('#remote-result').textContent.includes('已确认播放'),null,{timeout:17000});
  } catch (error) {
    log({playerError:await player.locator('#strict-player-error').textContent(),queue:await player.locator('#strict-player-queue li').count()});
    log({remote:await control.locator('#remote-candidate').innerText(),state:await control.evaluate(()=>window.__emoStrictV2Acceptance.snapshot()),
      player:await player.evaluate(()=>window.__emoStrictV2Acceptance.snapshot())});
    throw error;
  }
  assert.equal(await player.locator('#strict-player-queue li').count(),1);
  log({replacementConfirmed:true});
  await home.bringToFront();
  await home.keyboard.press('Control+k');
  const query = home.locator('#library-search input[name=q]');
  assert.equal(await home.locator('#search-heading').innerText(),'搜索音乐');
  assert.equal(await query.getAttribute('placeholder'),'歌曲、艺人或心情…');
  await query.fill('夜航');
  await query.press('Enter');
  await home.locator('#library-results .song-row').first().waitFor();
  await home.keyboard.press('Escape');
  await home.locator('#music-search').waitFor({state:'hidden'});
  await home.locator('[data-bs-target="#navigation"]').click();
  await home.locator('.side-search').click();
  await home.waitForFunction(()=>document.activeElement===document.querySelector('#library-search input'));
  await home.keyboard.press('Escape');
  await home.waitForFunction(()=>document.activeElement.matches('.app-bar [data-search-open], .app-bar [data-bs-target]'));
  await player.locator('#show-vinyl').click();
  assert.ok(await player.locator('#stage-cover').evaluate(node=>{
    const art = node.getBoundingClientRect();
    return art.width===art.height && getComputedStyle(node.parentElement,'::before').content!=='none'
      && document.querySelector('#strict-progress').getBoundingClientRect().top >
         document.querySelector('.transport').getBoundingClientRect().bottom;
  }));
  await player.keyboard.press('Escape');
  await player.locator('#exit-vinyl').waitFor({state:'hidden'});
  await queue.first().locator('[title="移除"]').click();
  await player.waitForFunction(()=>!document.querySelector('#strict-player-queue li') && document.querySelector('audio').paused);
  log({lastItemRemoved:true});
  await verifyContinuity(home,player,control,playerId);
  await verifyChineseForms(home);
  await home.goto(base+'/recommendations');
  await home.locator('#recommendation-agent-tab').click();
  await home.locator('[data-bs-target="#navigation"]').click();
  await home.locator('#navigation.show').waitFor();
  await home.locator('.account-bar [data-bs-toggle=dropdown]').click();
  await home.locator('[data-language-toggle=en]').click();
  await home.keyboard.press('Escape');
  if (await home.locator('#navigation.show:not(.hiding)').count()) await home.locator('#navigation .btn-close').click();
  await home.locator('#navigation').waitFor({state:'hidden'});
  assert.equal(await home.locator('#search-heading').textContent(),'Search music');
  await home.locator('#recommendation-daily-tab').click();
  assert.deepEqual(generated,[]);
  await home.locator('[data-recommendation-skip]').first().click();
  await home.locator('[data-recommendation-feedback-status] button').click();
  await home.locator('#recommendation-agent-tab').click();
  const input = home.locator('[data-agent-input]');
  let calls = 0, release;
  const blocked = new Promise(resolve=>release=resolve);
  await home.route('**/recommendations/agent/stream',async route=>{
    if (++calls === 1) await blocked;
    await route.fulfill({status:503,json:{error:'offline'}}).catch(()=>{});
  });
  for(const prompt of ['first question','next question']) {
    const sent = home.waitForRequest('**/recommendations/agent/stream');
    await input.fill(prompt);
    await input.press('Enter');
    await sent;
    if (prompt === 'first question') await home.locator('[data-agent-stop]').click();
  }
  release();
  await home.locator('[data-agent-stop]').waitFor({state:'hidden'});
  assert.ok(await input.isEnabled());
  assert.equal(calls,2);
  log({agentExplicitOnly:true,stopAndResubmit:true});
  await verifyMetadataFields(home);
  for(const url of ['/playlist','/mood-playlists','/user/me','/music-requests','/devices','/admin/tasks','/metadata?tab=albums']) {
    const res = await home.goto(base+url);
    const overflow = await home.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
    log({url,status:res.status(),overflow});
    assert.equal(res.status(),200);
    assert.equal(overflow,0);
    if (url==='/playlist' || url==='/mood-playlists') {
      assert.deepEqual(await home.locator('main .btn:visible').evaluateAll(list =>
        list.filter(n=>n.offsetWidth<44 || n.offsetHeight<44).map(n=>n.innerText)),[]);
      if (url==='/playlist') {
        for (const width of [320,360,390,428,640,780]) {
          await home.setViewportSize({width,height:844});
          const links = await home.locator('main a.song-copy:visible').evaluateAll(nodes =>
            nodes.map(node=>[node.offsetWidth,node.offsetHeight]));
          assert.ok(links.length && links.every(([w,h])=>w>=44 && h>=44),JSON.stringify({width,links}));
          log({width,playlistLinks:links});
        }
        await home.setViewportSize({width:390,height:844});
        const missing = home.locator('main .song-row').filter({hasText:'Missing entry'});
        assert.equal(await missing.locator('[data-play]').count(),0);
        await missing.locator('a').click();
        await home.locator('main .alert-warning').waitFor();
        assert.equal(await home.locator('main .song-row').count(),3);
        assert.equal(await home.locator('.heading-actions [data-play]').count(),0);
        assert.deepEqual(await home.locator('.song-row button:visible').evaluateAll(list =>
          list.filter(n=>n.offsetWidth<44 || n.offsetHeight<44).map(n=>n.outerHTML)),[]);
        await Promise.all([home.waitForNavigation(),home.locator('main .song-row').last().locator('button[value=remove]').click()]);
        const updated = home.locator('main .alert-success');
        assert.equal((await updated.innerText()).trim(),'Playlist updated.');
        assert.equal(await home.locator('main .song-row').count(),2);
        assert.equal(await home.locator('.heading-actions [data-play]').count(),2);
        await home.setViewportSize({width:1440,height:900});
        for (const [language,expected] of [['zh','歌单已更新。'],['en','Playlist updated.']]) {
          await home.locator('.account-bar [data-bs-toggle=dropdown]').click();
          await home.locator('[data-language-toggle='+language+']').click();
          assert.equal((await updated.innerText()).trim(),expected);
          await home.keyboard.press('Escape');
        }
        await home.setViewportSize({width:390,height:844});
        log({playlistRepairBilingual:true});
      }
    }
  }
  const album = home.locator('.album-card').filter({hasText:'夜航'}).first();
  await album.click();
  await home.locator('#preview-tracks li').first().waitFor();
  await home.locator('#album-preview.show').waitFor();
  await home.waitForFunction(()=>document.activeElement?.id==='album-preview');
  await home.keyboard.press('Escape');
  await home.locator('#album-preview').waitFor({state:'hidden'});
  await home.waitForFunction(()=>document.activeElement?.classList.contains('album-card'));
  assert.ok(await album.evaluate(card=>card===document.activeElement));
  await home.keyboard.press('Control+k');
  await query.click();
  await home.keyboard.press('Escape');
  await home.locator('#music-search').waitFor({state:'hidden'});
  await album.click();
  await home.locator('#preview-tracks li').first().waitFor();
  const tracks = await home.locator('#preview-tracks li').allTextContents();
  await home.locator('#preview-play').click();
  await player.waitForFunction(n=>document.querySelectorAll('#strict-player-queue li').length===n
    && !document.querySelector('audio').paused && document.querySelector('audio').currentTime>0,tracks.length).catch(async error=>{
      log({albumNotice:await home.locator('#music-notice').textContent(),tracks,
        queue:await player.locator('#strict-player-queue strong').allTextContents(),pages:context.pages().length,
        errors:(await player.locator('#strict-player-log').textContent()).split('\n').filter(line=>line.includes('error')).slice(-5),
        message:await player.locator('#strict-player-error').textContent(),state:await player.evaluate(()=>emoPlayer.capture())});
      throw error;
    });
  assert.deepEqual(await player.locator('#strict-player-queue strong').allTextContents(),
    tracks.map(title=>title.slice(0,title.lastIndexOf(' · '))));
  await album.click();
  const editor = await home.locator('#preview-editor').getAttribute('href');
  assert.ok(editor);
  await home.locator('#preview-editor').click();
  await home.waitForURL(new URL(editor,base).href);
  log({albumPreviewFocus:true,albumPlayback:tracks.length,editorOpened:true});
  let polls = 0;
  await home.route('**/admin/tasks/data',route=>route.fulfill({json:{
    summary:{pending:0,completed:0,failed:0,total:0},tasks:[],
    scheduler:{runs:[{job_name:'daily',started_at:12345,run_id:1,result:String(++polls),
      logs:Array.from({length:80},(_,i)=>({level:'INFO',message:'log line '+i}))}]}
  }}));
  await home.goto(base+'/admin/tasks');
  const details = home.locator('#scheduler-runs-tbody details');
  await details.locator('summary').click();
  await details.locator('pre').evaluate(node=>node.scrollTop=115);
  await home.locator('#pause-tasks').click();
  await home.locator('#refresh-now').click();
  await home.waitForFunction(()=>document.querySelector('#scheduler-runs-tbody tr')?.cells[5]?.textContent==='2');
  assert.deepEqual(await details.evaluate(node=>[node.open,node.querySelector('pre').scrollTop]),[true,115]);
  await home.locator('#pause-tasks').click();
  log({logScrollPreserved:true});
  // Drop just the receipt. A committed request must not be sent again on
  // the next owner announcement, timeout or page reload.
  await player.evaluate(()=>{
    const post = BroadcastChannel.prototype.postMessage;
    BroadcastChannel.prototype.postMessage = function(message) {
      if (this.name==='emosonic.webPlayer.dispatch.v1' && message.type==='result') {
        window.droppedReceipt = message.requestId;
        BroadcastChannel.prototype.postMessage = post;
        return;
      }
      return post.call(this,message);
    };
  });
  await home.goto(base+'/');
  await home.waitForFunction(()=>!!emoMusic.orderedTarget() || document.querySelector('#home-devices .summary-link'));
  const previousReads = reads;
  await smart.click();
  await player.waitForFunction(()=>window.droppedReceipt);
  await home.waitForFunction(()=>/Result unknown|结果待核对/.test(document.querySelector('#music-notice').textContent),null,{timeout:23000});
  await home.reload();
  await home.waitForFunction(()=>!!emoMusic.orderedTarget());
  assert.equal(reads,previousReads+1);
  log({lostReceiptNeverReplayed:true});
  await verifySelectionBoundaries(control,player,second,otherHome);
  const listener = await account(browser,'listener','Listen1');
  assert.equal(await listener.locator('a[href="/metadata"]').count(),0);
  const denied = await listener.context().request.get(base+'/metadata',{maxRedirects:0});
  assert.notEqual(denied.status(),200);
  await listener.evaluate(()=>window.open=()=>null);
  await listener.locator('[data-play=playSmartCard][data-key=night]').first().click();
  await listener.locator('#music-notice a').waitFor();
  const direct = await listener.context().newPage();
  let directReads = 0, releasePoll;
  listener.context().on('request',req=>{ if(req.url().endsWith('/player/smart-cards/night')) directReads++; });
  const blockedPoll = new Promise(resolve=>releasePoll=resolve);
  await direct.route('**/emo/ws/**',async route=>{
    await blockedPoll;
    await route.continue();
  },{times:1});
  await direct.goto(base+'/player?playSmartCard=night&requestId=untrusted-qa-id');
  const confirm = direct.locator('#dispatch-candidate button');
  await confirm.waitFor();
  assert.ok(await confirm.isDisabled());
  assert.match(await confirm.innerText(),/等待播放器就绪/);
  assert.equal(await direct.locator('#strict-player-queue li').count(),0);
  assert.equal(direct.url(),base+'/player');
  log({blockedPopup:true,externalLinkRequiresConfirmation:true});
  releasePoll();
  await direct.waitForFunction(()=>window.emoPlayer?.ready());
  assert.ok(await confirm.isEnabled() && await confirm.isVisible());
  assert.equal(await direct.locator('#strict-player-queue li').count(),0);
  assert.equal(directReads,0);
  const beforeConfirm = await direct.evaluate(()=>emoPlayer.capture().queue);
  await direct.evaluate(()=>{
    const audio = document.querySelector('audio');
    const original = audio.play.bind(audio);
    audio.play = () => {
      audio.play = original;
      return Promise.reject(new DOMException('Test gesture required','NotAllowedError'));
    };
  });
  await direct.locator('#dispatch-candidate button').click();
  await direct.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('已入队'))
    .catch(async error=>{
      log({directFailure:await direct.evaluate(()=>({
        notice:document.querySelector('#music-notice').textContent,
        error:document.querySelector('#strict-player-error').textContent,
        target:emoPlayer.capture(),ready:emoPlayer.ready(),language:document.body.dataset.language,
        paused:document.querySelector('audio').paused
      }))});
      throw error;
    });
  const waiting = await direct.evaluate(()=>emoPlayer.capture().queue);
  assert.equal(waiting,beforeConfirm+1);
  assert.equal(directReads,1);
  await direct.locator('#strict-play').click();
  await direct.waitForFunction(()=>!document.querySelector('audio').paused);
  assert.equal(await direct.evaluate(()=>emoPlayer.capture().queue),waiting);
  const otherLink = await listener.context().newPage();
  await otherLink.goto(base+'/player?playSmartCard=night');
  const forward = otherLink.locator('#dispatch-candidate button:enabled');
  await forward.waitFor();
  assert.equal(directReads,1);
  assert.equal(await otherLink.evaluate(()=>emoPlayer.ready()),false);
  await forward.click();
  await otherLink.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('网页正在播放'));
  assert.equal(await direct.evaluate(()=>emoPlayer.capture().queue),waiting+1);
  assert.equal(directReads,2);
  assert.equal(await otherLink.locator('#strict-player-queue li').count(),0);
  await otherLink.close();
  log({heldLinkConfirmedOnce:true,existingOwnerReceivedOnce:true});
  await direct.route('**/emo/active-playback-summary',route=>route.fulfill({
    headers:{'X-Web-Account':'changed'},json:{devices:[]}
  }));
  await direct.bringToFront();
  await direct.evaluate(()=>emoMusic.refresh());
  await direct.waitForFunction(()=>document.querySelector('#strict-player-root').inert);
  assert.ok(await direct.locator('audio').evaluate(audio=>audio.paused && !audio.getAttribute('src')));
  log({resumeWithoutEnqueue:true,accountChangeRevoked:true});
  for (const locale of ['zh-CN','en-US']) await verifySelectionAndAccountMessages(browser,locale);
  await verifyBilingualNotices(browser);
  await verifyReviewTabsAndStatus(await account(browser,'alice','Alic3'),new URL(editor,base).href);
  await verifyReviewArtistSave(await account(browser,'alice','Alic3'),new URL(editor,base).href);
  await verifyArtistBiography(await account(browser,'alice','Alic3'));
  await verifyArtistSaveFailures(await account(browser,'alice','Alic3'));
  assert.deepEqual(errors,[]);
  assert.deepEqual(external,[]);
  log({passed:true});
}

(async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'emosonic-ui-'));
  const child = spawn(process.env.PYTHON || 'python',['script/serve_emo_web_strict_v2_acceptance.py',
    '--state-dir',dir,'--port',port,'--discovery'],{stdio:'inherit',env:{...process.env,
      EMO_SERVER_BUILD_COMMIT:process.env.EMO_SERVER_BUILD_COMMIT || 'e'.repeat(40)}});
  let browser;
  try {
    for (let attempt=0;attempt<100;attempt++) {
      if (child.exitCode !== null) throw Error('The test server failed to start.');
      if (await fetch(base+'/user/login').then(r=>r.ok,()=>false)) break;
      await new Promise(resolve=>setTimeout(resolve,250));
    }
    browser = await chromium.launch({channel:process.env.EMO_CHROMIUM_CHANNEL || undefined,headless:true});
    await run(browser);
  } finally {
    await browser?.close();
    child.kill();
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
