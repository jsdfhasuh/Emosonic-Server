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

async function account(browser, user, password) {
  const context = await browser.newContext({locale:'zh-CN',colorScheme:'dark', viewport:{width:1440,height:900}});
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

async function run(browser) {
  const home = await account(browser,'alice','Alic3');
  const context = home.context();
  const smart = home.locator('[data-play=playSmartCard][data-key=night]').first();
  await smart.waitFor({state:'visible'});
  const playlist = await (await context.request.get(base+'/player/smart-cards/night')).json();
  let reads = 0;
  context.on('request',request => { if(request.url().endsWith('/player/smart-cards/night')) reads++; });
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
  await home.bringToFront();
  const coldRevision = await player.evaluate(()=>emoPlayer.capture().queue);
  await home.locator('.alert .btn-close').first().click();
  await home.locator('#music-notice').evaluate(node=>node.replaceChildren());
  await smart.click();
  await home.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('网页正在播放'));
  assert.equal(context.pages().length,2);
  assert.equal(reads,2);
  log({warm:true,reads});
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
  const otherHome = await account(browser,'alice','Alic3');
  const second = await otherHome.context().newPage();
  await second.goto(base+'/player');
  await second.waitForFunction(()=>window.emoPlayer?.ready());
  const otherId = await second.evaluate(()=>window.__emoStrictV2Acceptance.clientId);
  const control = await context.newPage();
  await control.goto(base+'/control');
  const playerId = await player.evaluate(()=>window.__emoStrictV2Acceptance.clientId);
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
  await query.fill('夜航');
  await query.press('Enter');
  await home.locator('#library-results .song-row').first().waitFor();
  await home.keyboard.press('Escape');
  await home.locator('#music-search').waitFor({state:'hidden'});
  await player.locator('#show-vinyl').click();
  await player.keyboard.press('Escape');
  await player.locator('#exit-vinyl').waitFor({state:'hidden'});
  await queue.first().locator('[title="移除"]').click();
  await player.waitForFunction(()=>!document.querySelector('#strict-player-queue li') && document.querySelector('audio').paused);
  log({lastItemRemoved:true});
  await home.goto(base+'/recommendations');
  await home.locator('#recommendation-agent-tab').click();
  await home.locator('[data-bs-target="#navigation"]').click();
  await home.locator('#navigation.show').waitFor();
  await home.locator('.account-bar [data-bs-toggle=dropdown]').click();
  await home.locator('[data-language-toggle=en]').click();
  await home.keyboard.press('Escape');
  if (await home.locator('#navigation.show:not(.hiding)').count()) await home.locator('#navigation .btn-close').click();
  await home.locator('#navigation').waitFor({state:'hidden'});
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
  for(const url of ['/playlist','/mood-playlists','/user/me','/music-requests','/devices','/admin/tasks','/metadata?tab=albums']) {
    const res = await home.goto(base+url);
    const overflow = await home.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
    log({url,status:res.status(),overflow});
    assert.equal(res.status(),200);
    assert.equal(overflow,0);
  }
  await home.locator('.album-card').first().click();
  await home.locator('#preview-tracks li').first().waitFor();
  await home.keyboard.press('Escape');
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
  const listener = await account(browser,'listener','Listen1');
  assert.equal(await listener.locator('a[href="/metadata"]').count(),0);
  const denied = await listener.context().request.get(base+'/metadata',{maxRedirects:0});
  assert.notEqual(denied.status(),200);
  await listener.evaluate(()=>window.open=()=>null);
  await listener.locator('[data-play=playSmartCard][data-key=night]').first().click();
  await listener.locator('#music-notice a').waitFor();
  const direct = await listener.context().newPage();
  await direct.goto(base+'/player?playSmartCard=night');
  await direct.locator('#dispatch-candidate button').waitFor();
  assert.equal(await direct.locator('#strict-player-queue li').count(),0);
  assert.equal(direct.url(),base+'/player');
  log({blockedPopup:true,externalLinkRequiresConfirmation:true});
  await direct.waitForFunction(()=>window.emoPlayer?.ready());
  await direct.evaluate(()=>{
    const audio = document.querySelector('audio');
    const original = audio.play.bind(audio);
    audio.play = () => {
      audio.play = original;
      return Promise.reject(new DOMException('Test gesture required','NotAllowedError'));
    };
  });
  await direct.locator('#dispatch-candidate button').click();
  await direct.waitForFunction(()=>document.querySelector('#music-notice').textContent.includes('已入队'));
  const waiting = await direct.evaluate(()=>emoPlayer.capture().queue);
  await direct.locator('#strict-play').click();
  await direct.waitForFunction(()=>!document.querySelector('audio').paused);
  assert.equal(await direct.evaluate(()=>emoPlayer.capture().queue),waiting);
  await direct.route('**/emo/active-playback-summary',route=>route.fulfill({
    headers:{'X-Web-Account':'changed'},json:{devices:[]}
  }));
  await direct.bringToFront();
  await direct.evaluate(()=>emoMusic.refresh());
  await direct.waitForFunction(()=>document.querySelector('#strict-player-root').inert);
  assert.ok(await direct.locator('audio').evaluate(audio=>audio.paused && !audio.getAttribute('src')));
  log({resumeWithoutEnqueue:true,accountChangeRevoked:true});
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
