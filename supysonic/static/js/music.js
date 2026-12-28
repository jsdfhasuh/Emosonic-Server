/* Same-origin discovery, device snapshots and a single-use dispatch channel. */
(() => {
  'use strict';
  const {account, player, controlUrl:control, summary} = document.body.dataset;
  const byId = id => document.getElementById(id);
  const t = window.i18nText;
  const page = crypto.getRandomValues(new Uint32Array(4)).join('-');
  const unique = () => crypto.getRandomValues(new Uint32Array(4)).join('-');
  const requests = new Map(), consumed = new Set();
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('emosonic.webPlayer.dispatch.v1') : null;
  const kinds = {playSmartCard:'smart-cards',playAlbum:'albums',playPlaylist:'playlists',enqueuePlaylist:'playlists',playMood:'moods',playTrack:'track-meta',enqueueTrack:'track-meta'};
  let owner, pendingLink, invalid = false;
  const local = window.emoPlayer;
  const ready = () => !invalid && local?.ready();
  const targetPlayer = () => ready() ? page : !invalid && owner?.until > Date.now() ? owner.id : null;
  const send = data => channel?.postMessage({...data, account, from:page});
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  function notice(message, action, sticky = false) {
    const node = byId('music-notice');
    clearTimeout(notice.timer);
    node.hidden = false;
    node.replaceChildren(document.createTextNode(message + ' '));
    if (action) node.append(action);
    if (sticky || action) {
      const close = el('button','btn',t('Dismiss','知道了'));
      close.onclick = () => node.hidden = true;
      node.append(close);
    } else notice.timer = setTimeout(() => node.hidden = true, 4400);
  }
  const stopped = () => t('The selection changed. Refresh and choose again.','内容或账号已变化，请刷新后重选。');
  const unknown = () => t('Result unknown. Check the original player.','结果待核对，请查看原播放器。');
  const invalidTracks = () => t('Invalid track information. Choose again.','曲目信息无效，请重新选择。');
  class InvalidTracksError extends Error {}
  function validateTracks(tracks) {
    if (!Array.isArray(tracks) || !tracks.length) throw new InvalidTracksError(invalidTracks());
    for (const track of tracks) {
      if (typeof track?.id !== 'string' || !track.id.trim()
          || typeof track.streamUrl !== 'string' || !track.streamUrl.trim()) {
        throw new InvalidTracksError(invalidTracks());
      }
    }
  }
  function invalidate() {
    if (invalid) return;
    invalid = true;
    owner = null;
    clearCandidate();
    requests.clear();
    byId('side-summary').replaceChildren();
    byId('home-devices')?.replaceChildren();
    local?.revoke();
    window.dispatchEvent(new Event('emosonic:account-changed'));
    notice(stopped(), null, true);
  }
  async function read(url, signal, failureMessage) {
    const response = await fetch(url, {signal, cache:'no-store', credentials:'same-origin'});
    const identity = response.headers.get('X-Web-Account');
    if (response.redirected || ((response.ok || identity) && identity !== account)) {
      invalidate();
      throw new Error(stopped());
    }
    if (invalid || response.status === 404) throw new Error(stopped());
    if (!response.ok) throw new Error(failureMessage || t('Unable to load. Try again.','读取失败，请重试。'));
    return response.json();
  }
  async function resolve(intent, signal) {
    const {kind,key,revision} = intent;
    if (!Object.hasOwn(kinds,kind) || !key || !/^[\w-]+$/.test(key)) throw new Error(stopped());
    const single = kinds[kind] === 'track-meta';
    const failed = t('Unable to load tracks. Choose again to retry.','曲目读取失败，请重新选择后重试。');
    const url = player + '/' + kinds[kind] + (single ? '?ids=' : '/') + encodeURIComponent(key);
    let payload;
    try {
      payload = await read(url, signal, failed);
    } catch (error) {
      if (signal?.aborted || !(error instanceof TypeError || error instanceof SyntaxError)) throw error;
      throw new Error(failed, {cause:error});
    }
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error(failed);
    if (!single && (payload.key !== key || (revision && revision !== payload.revision))) throw new Error(stopped());
    const tracks = single ? [payload[key]] : payload.tracks;
    if (!Array.isArray(tracks)) throw new Error(failed);
    validateTracks(tracks);
    return tracks;
  }
  function clearCandidate() {
    if (!pendingLink) return;
    byId('dispatch-candidate').hidden = true;
    pendingLink = null;
  }
  function updateCandidate() {
    if (!pendingLink) return;
    const {accept,label,key} = pendingLink;
    label.textContent = t('Selected: ','已预选 ')+key+' ';
    accept.disabled = !targetPlayer();
    accept.textContent = accept.disabled ? t('Waiting for player…','等待播放器就绪…') : t('Confirm selection','确认选择');
  }
  function announce() {
    updateCandidate();
    if (ready()) send({type:'ready', claim:pendingLink?.requestId,orderedReplacement:local.orderedReplacement()});
    else if (local) send({type:'unavailable'});
  }
  function probe() { if (!invalid) send({type:'probe'}); }
  function finish(id, result) {
    const req = requests.get(id);
    if (!req) return;
    requests.delete(id);
    if (result.error) notice(result.invalidTracks ? invalidTracks() : result.error, null, true);
    else if (result.blocked) notice(t('Queued. Press Play in the player.','已入队，请在播放器点击播放。'), null, true);
    else notice(result.queued ? t('Added to the web queue','已加入网页队列') : t('Playing in the web player','网页正在播放'));
  }
  async function receive(intent) {
    if (invalid || consumed.has(intent.requestId) || intent.to !== page || !local) return;
    consumed.add(intent.requestId);
    if (pendingLink?.requestId === intent.requestId) clearCandidate();
    let result;
    try {
      if (!ready() || intent.account !== account || (intent.kind === 'playSmartCard' && !intent.revision && !intent.manual)) throw new Error(stopped());
      const guard = local.capture();
      const tracks = await resolve(intent);
      if (!ready() || !local.current(guard)) throw new Error(stopped());
      result = await local.commit(tracks, intent.kind.startsWith('enqueue'), guard);
    } catch (error) {
      result = {error:error.message,invalidTracks:error instanceof InvalidTracksError};
      notice(result.error, null, true);
    }
    if (intent.from === page) finish(intent.requestId,result);
    else send({type:'result',to:intent.from,requestId:intent.requestId,result});
  }
  function deliver(req, to) {
    if (invalid || req.sent || Date.now() >= req.expires) return;
    req.sent = to;
    const intent = {...req.intent, type:'intent', to, account, from:page};
    if (to === page) receive(intent);
    else send(intent);
  }
  function dispatch(kind, key, revision = '', manual = false) {
    if (invalid) return notice(stopped(),null,true);
    const target = targetPlayer();
    if (manual) {
      // A direct link isn't a trusted request. Keep it until an explicit
      // confirmation can be delivered to the local or existing owner.
      if (!pendingLink || !target) return updateCandidate();
      if (pendingLink.requestId) consumed.add(pendingLink.requestId);
      clearCandidate();
    }
    const requestId = unique();
    const req = {intent:{kind,key,revision,requestId,manual}, expires:Date.now()+20000};
    requests.set(requestId,req);
    const url = new URL(player,location.href);
    url.searchParams.set(kind,key);
    url.searchParams.set('requestId',requestId);
    if (target) deliver(req,target);
    else if (local) {
      requests.delete(requestId);
      return notice(t('Wait for the player to reconnect.','请等待播放器连接并就绪。'),null,true);
    } else {
      const opened = channel && window.open(url.href,'_blank');
      if (opened) { opened.opener = null; probe(); }
      else {
        const link = el('a','btn',t('Open player','打开播放器'));
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener';
        req.awaitClick = true;
        link.onclick = () => { req.awaitClick = false; probe(); };
        notice(t('Open the player to continue.','请打开播放器继续。'),link);
      }
    }
    setTimeout(() => {
      if (!requests.delete(requestId)) return;
      if (!req.awaitClick) notice(req.sent ? unknown() : t('Player not ready. Choose again.','播放器尚未就绪，请重新选择。'),null,true);
    },20000);
  }
  if (channel) channel.onmessage = ({data:m}) => {
    if (!m || invalid || m.account !== account || (m.to && m.to !== page)) return;
    if (m.type === 'probe' && ready()) announce();
    if (m.type === 'unavailable' && owner?.id === m.from) {
      owner = null;
      updateCandidate();
    }
    if (m.type === 'ready') {
      owner = {id:m.from,until:Date.now()+6500,proof:m.orderedReplacement};
      updateCandidate();
      window.dispatchEvent(new Event('emosonic:probe'));
      for (const req of requests.values()) {
        if (!req.awaitClick && (!m.claim || req.intent.requestId === m.claim)) deliver(req,m.from);
      }
    }
    if (m.type === 'intent') receive(m);
    if (m.type === 'result' && requests.get(m.requestId)?.sent === m.from) finish(m.requestId,m.result);
  };
  if (local) {
    const url = new URL(location.href);
    const fields = Object.keys(kinds).filter(key => url.searchParams.has(key));
    if (fields.length) {
      const kind = fields[0], key = url.searchParams.get(kind), requestId = url.searchParams.get('requestId');
      for (const field of [...fields,'requestId']) url.searchParams.delete(field);
      history.replaceState(history.state,'',url.href);
      if (fields.length === 1 && key) {
        const box = byId('dispatch-candidate');
        const label = document.createTextNode('');
        const accept = el('button','btn');
        pendingLink = {key,requestId,accept,label};
        accept.onclick = () => dispatch(kind,key,'',true);
        box.replaceChildren(label,accept);
        updateCandidate();
        setTimeout(() => {
          if (!pendingLink) return;
          updateCandidate();
          box.hidden = false;
        }, requestId && channel ? 2200 : 0);
      }
    }
    window.addEventListener('emosonic:owner',announce);
    announce();
  }
  window.addEventListener('pagehide', () => {
    requests.clear(); owner = null; clearCandidate();
    if (local) send({type:'unavailable'});
  });
  setInterval(() => { if (!document.hidden) { updateCandidate(); probe(); } },3500);
  probe();

  let devices = [], groups = [], lastGood, publishing = false, stale = false;
  function art(track) {
    const box = el('span','art','♫');
    if (track?.coverUrl) {
      const img = el('img'); img.alt = ''; img.loading = 'lazy';
      img.src = track.coverUrl + (track.coverUrl.includes('?') ? '' : '?size=96');
      box.append(img);
    }
    return box;
  }
  document.addEventListener('error', e => {
    if (e.target.matches?.('.art img')) e.target.remove();
  },true);
  document.querySelectorAll('.art img').forEach(img => { if (img.complete && !img.naturalWidth) img.remove(); });
  function controlUrl(device, kind, key) {
    const url = new URL(control,location.href);
    if (device) {
      url.searchParams.set('clientId',device.clientId);
      url.searchParams.set('deviceSessionId',device.deviceSessionId);
    }
    if (kind) url.searchParams.set(kind,key);
    return url.href;
  }
  function stateName(state) {
    return ({playing:t('Playing','正在播放'),paused:t('Paused','已暂停'),stopped:t('Stopped','已停止'),waiting:t('Waiting for source','等待原播放设备恢复'),member:t('Group member','群播成员')})[state] || t('Idle','待机');
  }
  function deviceLabel(device, players, nameOf = item => item.name) {
    const name = nameOf(device);
    return players.some(other => other.clientId !== device.clientId && nameOf(other) === name)
      ? name + ' (' + device.clientId.slice(-8) + ')' : name;
  }
  function renderSummary() {
    const home = byId('home-devices'), side = byId('side-summary');
    const active = devices.filter(d => d.state === 'playing' || d.state === 'waiting');
    for (const target of [home,side].filter(Boolean)) {
      if (target.contains(document.activeElement) && !stale) continue;
      target.replaceChildren();
      if (stale) target.append(el('small','text-warning-emphasis',t('Out of date · ','状态已过期 · ') + (lastGood || '—')));
      const shown = target === home ? devices : active;
      if (!shown.length && home === target && !stale) target.append(el('small','console-muted',t('No online players','暂无在线播放器')));
      for (const d of shown) {
        const row = el(stale ? 'div':'a','summary-link');
        if (!stale) row.href = controlUrl(d);
        const copy = el('span','song-copy');
        const name = deviceLabel(d,devices);
        row.title = name;
        copy.append(el('strong','',name),el('small','',[d.broadcastId ? t('Group','群播') : '',d.title,d.artist].filter(Boolean).join(' · ')));
        row.append(art(d),copy);
        if (target === home) row.append(el('span','state-flag '+d.state,stateName(d.state)));
        else copy.prepend(el('small','',stateName(d.state)+' · '+t('Control','去中控')));
        target.append(row);
      }
    }
  }
  async function refresh() {
    if (invalid || publishing || document.hidden) return;
    publishing = true;
    try {
      const data = await read(summary, AbortSignal.timeout(10000));
      devices = data.devices;
      groups = data.groups || [];
      lastGood = new Date().toLocaleTimeString();
      stale = false;
    } catch { stale = true; }
    finally { publishing = false; }
    if (invalid) return;
    renderSummary();
    window.dispatchEvent(new CustomEvent('emosonic:devices',{detail:{devices,groups,stale}}));
  }
  window.emoMusic = {read,resolve,validateTracks,dispatch,controlUrl,notice,refresh,art,stateName,deviceLabel,
    orderedTarget: () => !invalid && owner?.until > Date.now() ? owner.proof : null};
  setInterval(refresh,byId('strict-control-root') ? 5000 : 30000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) {refresh(); probe();} });
  window.addEventListener('pageshow', e => {if(e.persisted) {refresh();probe();}});
  refresh();

  const dialog = byId('music-search'), form = byId('library-search');
  let trigger, composing = false, activeQuery, lastResults = [];
  function openSearch(button, mode) {
    if (document.querySelector('.modal.show,.offcanvas.show')) {
      const other = document.querySelector('.modal.show,.offcanvas.show');
      if (other === dialog) return;
      const type = other.classList.contains('modal') ? 'Modal' : 'Offcanvas';
      other.addEventListener('hidden.bs.'+type.toLowerCase(), () => openSearch(button,mode), {once:true});
      bootstrap[type].getOrCreateInstance(other).hide();
      return;
    }
    trigger = button || document.activeElement;
    form.elements.mode.value = mode || 'search';
    bootstrap.Modal.getOrCreateInstance(dialog).show(trigger);
  }
  dialog.addEventListener('shown.bs.modal', () => form.elements.q.focus());
  function cancelQuery() {
    activeQuery?.abort();activeQuery = null;lastResults = [];
    byId('library-results').replaceChildren(); byId('search-notice').textContent = '';
  }
  dialog.addEventListener('hide.bs.modal',cancelQuery);
  dialog.addEventListener('hidden.bs.modal', () => {
    for (const candidate of [trigger,document.querySelector('.app-bar [data-search-open]'),document.querySelector('.side-search')]) {
      if (!candidate || candidate === document.body || !candidate.getClientRects().length
          || getComputedStyle(candidate).visibility !== 'visible') continue;
      candidate.focus();
      if (document.activeElement === candidate) break;
    }
    trigger = null;
  });
  form.addEventListener('compositionstart', () => composing = true);
  form.addEventListener('compositionend', () => composing = false);
  form.addEventListener('input',cancelQuery);
  document.addEventListener('keydown', e => {
    if (!e.isComposing && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();openSearch();
    }
  });
  function results(list, tracks) {
    list.replaceChildren();
    for (const track of tracks) {
      const row = el('div','song-row'), copy = el('div','song-copy');
      const reason = track.reason ? t(...track.reason) : '';
      copy.append(el('strong','',track.title),el('small','',[track.artist,reason].filter(Boolean).join(' · ')));
      const buttons = el('div','row-actions');
      for (const [kind,label] of [['playTrack',t('Play here','网页播放')],['enqueueTrack',t('Enqueue','入队')]]) {
        const button = el('button','btn',label);
        button.type = 'button';
        Object.assign(button.dataset,{play:kind,key:track.id});
        buttons.append(button);
      }
      const link = el('a','btn',t('Choose device','选择设备'));
      link.href = controlUrl(null,'playTrack',track.id);
      buttons.append(link);
      row.append(art(track),copy,buttons);list.append(row);
    }
  }
  window.emoMusic.results = results;
  async function query(path) {
    cancelQuery();
    const current = activeQuery = new AbortController(), info = byId('search-notice');
    info.textContent = t('Searching…','搜索中…');
    try {
      const data = await read(player+'/'+path,current.signal);
      if (current !== activeQuery) return;
      lastResults = data.tracks;
      info.textContent = !lastResults.length ? t('No matches','没有匹配曲目') : data.fallback ? t('Showing close matches','以下为近似匹配') : '';
      results(byId('library-results'),lastResults);
    } catch(error) { if(current === activeQuery) info.textContent = error.message; }
  }
  form.onsubmit = e => {
    e.preventDefault();
    if (!composing && form.elements.q.value.trim()) query(form.elements.mode.value+'?limit=30&q='+encodeURIComponent(form.elements.q.value.trim()));
  };
  window.addEventListener('emosonic:language-change', () => {
    updateCandidate();
    renderSummary();
    if (lastResults.length) results(byId('library-results'),lastResults);
  });
  document.addEventListener('click', async event => {
    const button = event.target.closest('[data-play],[data-search-open],[data-share],[data-similar]');
    if (!button) return;
    const {play,key,revision,searchOpen,share,similar} = button.dataset;
    if (play) dispatch(play,key,revision);
    if (searchOpen !== undefined) openSearch(button,searchOpen);
    if (similar) { openSearch(button);query('similar-tracks/'+encodeURIComponent(similar)); }
    if (share && !button.disabled) {
      button.disabled = true;
      try {
        const data = await (await webFetch(share,{method:'POST'})).json();
        if (!data.shareUrl) throw new Error(data.message);
        const field = el('input','form-control');field.readOnly = true;field.value = data.shareUrl;
        notice(t('Share link created','分享链接已创建'),field);field.select();
        try {await navigator.clipboard.writeText(data.shareUrl);} catch {field.select();}
      } catch(error) {notice(error.message,null,true);}
      finally {button.disabled = false;}
    }
  });
  let playlistQuery;
  byId('playlist-search')?.addEventListener('submit', async e => {
    e.preventDefault();
    const list = byId('playlist-matches');
    playlistQuery?.abort();
    const current = playlistQuery = new AbortController();
    try {
      const {tracks} = await read(document.body.dataset.search+'?q='+encodeURIComponent(e.target.elements.q.value),current.signal);
      if (playlistQuery !== current) return;
      list.replaceChildren();
      if (!tracks.length) list.textContent = t('No matches','没有匹配曲目');
      for (const track of tracks) {
        const add = el('button','btn mb-2 me-2','+ '+track.label);
        add.name = 'track';add.value = track.id;list.append(add);
      }
    } catch (error) { if (playlistQuery === current) list.textContent = error.message; }
  });
  if (location.hash === '#account' && byId('account')) byId('account').open = true;
  matchMedia('(min-width:781px)').addEventListener('change', e => {
    if (e.matches) bootstrap.Offcanvas.getInstance(byId('navigation'))?.hide();
  });
})();
