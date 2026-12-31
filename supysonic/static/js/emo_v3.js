/* Device-centric /emo contract. Used by the player and the controller. */
(() => {
  'use strict';
  const version = '3.0.0';
  const uuid = () => crypto.getRandomValues(new Uint32Array(4)).join('-');
  const capabilities = player => Object.fromEntries(
    ['canPlay','canPause','canSeek','canSetVolume','canHandoff','canSyncPlay'].map(k => [k,player]));
  const pair = d => ({clientId:d.clientId,deviceSessionId:d.deviceSessionId});
  const same = (a,b) => !!a && !!b && a.clientId === b.clientId && a.deviceSessionId === b.deviceSessionId;
  const device = d => ({kind:'device',...pair(d)});
  const group = g => ({kind:'group',groupId:g.groupId,groupRev:g.groupRev});
  const belongs = (g,d) => same(g.leader,d) || g.members.some(m => same(m,d));
  function scope(g,d) {
    if (!g) return {};
    const member = g.members.find(m => same(m,d));
    return {targetGroup:{groupId:g.groupId,groupRev:g.groupRev,leader:pair(g.leader),
      ...(member && {membershipId:member.membershipId})}};
  }
  function check(ok,code='target_changed') {
    if (!ok) throw new Error(code);
  }
  function registration(message,me) {
    const p = message.payload;
    check(message.action === 'system.ack' && message.type === 'system' &&
      p.action === 'device.register' && p.protocolVersion === version && same(p,me) &&
      Number.isSafeInteger(p.serverTimeMs) && p.serverTimeMs > 0 &&
      typeof message.connectionNonce === 'string' && message.connectionNonce.length &&
      Number.isSafeInteger(message.connectionEpoch) && message.connectionEpoch > 0 &&
      Object.keys(p).every(k => ['action','clientId','deviceSessionId','protocolVersion',
        'negotiatedCapabilities','serverTimeMs','diagnostics'].includes(k)), 'not_supported');
    const agreed = p.negotiatedCapabilities;
    check(agreed && Object.keys(agreed).length === 6 &&
      Object.keys(me.capabilities).every(k => typeof agreed[k] === 'boolean' &&
        (!agreed[k] || me.capabilities[k])) &&
      (agreed.canPlay || !(agreed.canHandoff || agreed.canSyncPlay)), 'capability_unavailable');
    return agreed;
  }

  class Wire {
    constructor(config,me,onEvent,onConnection) {
      Object.assign(this,{config,me:structuredClone(me),onEvent,onConnection});
      this.pending = new Map();
      this.results = new Map();
      this.generation = 0;
      this.socket = io(location.origin + '/emo',{path:'/emo/ws',transports:['polling'],autoConnect:false});
      this.socket.on('message', m => this.receive(m));
      this.socket.on('disconnect', () => this.drop());
      this.socket.on('connect_error', () => this.onConnection('offline'));
      this.socket.on('connect', () => this.login());
    }
    drop() {
      ++this.generation;
      this.ready = false;
      this.nonce = this.epoch = this.offset = null;
      clearInterval(this.timer);
      for (const map of [this.pending,this.results]) {
        for (const req of map.values()) req.reject(new Error('offline'));
        map.clear();
      }
      this.onConnection('offline');
    }
    async login() {
      const gen = ++this.generation;
      this.onConnection('connecting');
      try {
        const resp = await fetch(this.config.authPasswordUrl, {method:'POST',cache:'no-store',
          credentials:'same-origin',headers:{'X-Emo-CSRF-Token':this.config.csrfToken,'X-Requested-With':'fetch'}});
        check(resp.ok && resp.headers.get('X-Web-Account') === document.body.dataset.account, 'unauthorized');
        const ticket = await resp.json();
        if (gen !== this.generation) return;
        check(ticket.userName === this.config.userName && ticket.oneTimePassword?.startsWith('browser-otp:'),'unauthorized');
        const auth = await this.request('auth.login',{u:ticket.userName,p:ticket.oneTimePassword},'auth');
        check(auth.authenticated && gen === this.generation,'unauthorized');
        const reply = await this.request('device.register',{...this.me,protocolVersion:version});
        if (gen !== this.generation) return;
        this.offset = reply.serverTimeMs - performance.now();
        this.ready = true;
        this.onConnection('ready',reply);
        const heartbeat = async () => {
          const before = performance.now();
          try {
            const p = await this.request('system.ping',{},'system');
            if (gen === this.generation && Number.isSafeInteger(p.serverTimeMs)) {
              const after = performance.now();
              this.samples.push([after-before,p.serverTimeMs-(before+after)/2]);
              this.samples = this.samples.slice(-5);
              this.offset = this.samples.slice().sort((a,b) => a[0]-b[0])[0][1];
            }
          } catch {
            if (gen === this.generation) this.socket.disconnect().connect();
          }
        };
        this.samples = [];
        this.timer = setInterval(heartbeat,5000);
        heartbeat();
      } catch(error) {
        if (gen !== this.generation) return;
        this.socket.disconnect();
        this.onConnection(error.message);
      }
    }
    now() { return this.offset == null ? null : Math.round(performance.now()+this.offset); }
    receive(m) {
      if (!m?.payload || typeof m.payload !== 'object') return;
      if (this.nonce && (this.nonce !== m.connectionNonce || this.epoch !== m.connectionEpoch)) return;
      const p = m.payload, req = this.pending.get(m.requestId);
      if (req && ['system.ack','system.error','system.pong'].includes(m.action)) {
        try {
          check(m.type === 'system' && (m.action === 'system.pong' ?
            req.action === 'system.ping' : p.action === req.action),'bad_request');
          if (m.action === 'system.error') {
            throw Object.assign(new Error(p.code || 'bad_request'),{target:p.target});
          }
          if (req.action === 'device.register') {
            this.agreed = registration(m,this.me);
            this.nonce = m.connectionNonce;
            this.epoch = m.connectionEpoch;
          }
          req.resolve(p);
        } catch(error) { req.reject(error); }
        return;
      }
      if (!this.ready) return;
      if (m.action === 'command.result' && same(p.source,this.me)) {
        const result = this.results.get(p.commandId);
        if (p.success) result?.resolve(p);
        else result?.reject(new Error(p.code || 'prepare_failed'));
      }
      this.onEvent(m);
    }
    wait(map,id,action,ms) {
      return new Promise((resolve,reject) => {
        const finish = fn => value => { clearTimeout(timer);map.delete(id);fn(value); };
        const timer = setTimeout(() => finish(reject)(new Error('timeout')),ms);
        map.set(id,{action,resolve:finish(resolve),reject:finish(reject)});
      });
    }
    async request(action,payload,type='command') {
      check(this.socket.connected && (this.ready || action === 'auth.login' || action === 'device.register'),'offline');
      const requestId = uuid();
      const packet = {type,action,payload,requestId};
      check(new TextEncoder().encode(JSON.stringify(packet)).length <= 1048576,'too_large');
      const reply = this.wait(this.pending,requestId,action,10000);
      this.socket.emit('message',packet);
      return reply;
    }
    async execute(action,payload) {
      const commandId = payload.commandId || uuid();
      // Execution can race its delivery ACK. Never turn a missing ACK into another command.
      const result = this.wait(this.results,commandId,action,14000);
      this.request(action,{...payload,commandId}).catch(error => {
        if (error.message !== 'timeout') this.results.get(commandId)?.reject(error);
      });
      return result;
    }
  }

  const empty = () => ({queue:[],originalItemIds:[],currentIndex:-1,currentItemId:null,positionMs:0,
    playbackRate:1,repeatMode:'off',shuffle:false,playbackStatus:'idle',queueRev:0,intentRev:0});
  function validate(s) {
    const ids = new Set(s.queue.map(i => i.itemId));
    check(ids.size === s.queue.length && ids.size <= 4000 &&
      s.queue.every(i => typeof i.itemId === 'string' && i.itemId && typeof i.songId === 'string' && i.songId) &&
      s.originalItemIds.length === ids.size && new Set(s.originalItemIds).size === ids.size &&
      s.originalItemIds.every(id => ids.has(id)) &&
      (ids.size ? s.queue[s.currentIndex]?.itemId === s.currentItemId &&
        ['playing','paused','stopped'].includes(s.playbackStatus) :
        s.currentIndex === -1 && s.currentItemId === null && s.playbackStatus === 'idle' && s.positionMs === 0) &&
      s.playbackRate >= 0.5 && s.playbackRate <= 2 && ['all','one','off'].includes(s.repeatMode) &&
      typeof s.shuffle === 'boolean' && Number.isSafeInteger(s.positionMs) && s.positionMs >= 0,'bad_request');
    return s;
  }
  function recalculate(s,index,positionMs=0) {
    s.currentItemId = s.queue[index]?.itemId ?? null;
    s.currentIndex = index;
    s.positionMs = positionMs;
    if (index < 0) s.playbackStatus = 'idle';
    return s;
  }
  function advance(s,delta,natural) {
    let index = s.currentIndex + delta;
    if (natural && s.repeatMode === 'one') index = s.currentIndex;
    if (index < 0 || index >= s.queue.length) {
      if (s.repeatMode !== 'all') {
        if (natural) { s.playbackStatus = 'stopped';s.positionMs = 0; }
        return s;
      }
      index = (index+s.queue.length)%s.queue.length;
    }
    return recalculate(s,index);
  }
  function continuation(snapshot,elapsedMs,duration) {
    const s = validate(structuredClone(snapshot));
    check(s.currentItemId,'prepare_failed');
    if (s.playbackStatus !== 'playing') return s;
    s.positionMs += Math.max(0,Math.round(elapsedMs*s.playbackRate));
    for (let step=0;step<=s.queue.length;step++) {
      const item = s.queue[s.currentIndex];
      const length = item.durationMs || (item.itemId === snapshot.currentItemId && snapshot.durationMs) || duration(item.songId);
      check(Number.isFinite(length) && length > 0,'prepare_failed');
      if (s.positionMs < length) return s;
      if (s.repeatMode === 'one') {s.positionMs %= length;return s;}
      const remaining = s.positionMs-length;
      advance(s,1,true);
      check(s.playbackStatus === 'playing','prepare_failed');
      s.positionMs = remaining;
    }
    throw new Error('prepare_failed');
  }
  function edit(current,action,p={},natural=false) {
    const s = structuredClone(current), q = s.queue, original = s.originalItemIds;
    const index = id => {
      const i = q.findIndex(x => x.itemId === id);
      check(i >= 0,'item_missing');
      return i;
    };
    if (!natural) s.intentRev++;
    const shuffle = () => {
      if (s.shuffle) {
        for (let i=q.length-1;i>0;i--) {
          const j = Math.floor(Math.random()*(i+1));
          [q[i],q[j]] = [q[j],q[i]];
        }
      } else {
        const order = new Map(original.map((id,i) => [id,i]));
        q.sort((a,b) => order.get(a.itemId)-order.get(b.itemId));
      }
    };
    if (action === 'queue.playNow' || action === 'queue.append' || action === 'queue.insertNext') {
      check(Array.isArray(p.songIds) && p.songIds.length,'bad_request');
      const items = p.songIds.map(songId => ({songId,itemId:uuid()}));
      const ids = items.map(i => i.itemId);
      if (action === 'queue.playNow') {
        check(items[p.startIndex],'item_missing');
        q.splice(0,q.length,...items);original.splice(0,original.length,...ids);
        s.playbackStatus = 'playing';
        s.shuffle = p.shuffle ?? s.shuffle;
        s.repeatMode = p.repeatMode ?? s.repeatMode;
        recalculate(s,p.startIndex);
        if (s.shuffle) shuffle();
      } else {
        const insert = action === 'queue.insertNext';
        if (insert) check((p.currentItemId ?? null) === s.currentItemId,'item_missing');
        q.splice(insert ? s.currentIndex+1 : q.length,0,...items);
        original.splice(insert ? original.indexOf(s.currentItemId)+1 : original.length,0,...ids);
        if (!s.currentItemId) {recalculate(s,0);s.playbackStatus='paused';}
      }
    } else if (action === 'queue.clear') {
      check(p.queueRev === s.queueRev);
      if (p.mode === 'keepCurrent') {
        check(s.currentItemId && s.currentItemId === p.currentItemId);
        q.splice(0,q.length,q[s.currentIndex]);original.splice(0,original.length,s.currentItemId);
      } else {
        check(p.mode === 'all' && !('currentItemId' in p));
        q.length = original.length = 0;recalculate(s,-1);
      }
    } else if (action === 'queue.remove') {
      const i = index(p.itemId);
      q.splice(i,1);original.splice(original.indexOf(p.itemId),1);
      if (s.currentItemId === p.itemId) recalculate(s,Math.min(i,q.length-1));
    } else if (action === 'queue.reorder') {
      check(p.beforeItemId !== p.itemId,'bad_request');
      const [item] = q.splice(index(p.itemId),1);
      q.splice(p.beforeItemId == null ? q.length : index(p.beforeItemId),0,item);
      original.splice(original.indexOf(p.itemId),1);
      original.splice(p.beforeItemId == null ? original.length : original.indexOf(p.beforeItemId),0,p.itemId);
    } else if (action === 'queue.playItem') {
      recalculate(s,index(p.itemId));s.playbackStatus='playing';
    } else if (action === 'playback.setRate') s.playbackRate = p.playbackRate;
    else if (action === 'playback.setMode') {
      if (p.repeatMode != null) s.repeatMode = p.repeatMode;
      if (p.shuffle != null && p.shuffle !== s.shuffle) {s.shuffle=p.shuffle;shuffle();}
    } else {
      check(q.length,'item_missing');
      if (action === 'playback.play') s.playbackStatus = 'playing';
      else if (action === 'playback.pause') s.playbackStatus = 'paused';
      else if (action === 'playback.seek') {check(p.currentItemId === s.currentItemId);s.positionMs=p.positionMs;}
      else if (action === 'playback.next' || action === 'playback.prev') advance(s,action.endsWith('next') ? 1 : -1,natural);
      else throw new Error('not_supported');
    }
    if (q.length) s.currentIndex = index(s.currentItemId);
    if (q.length !== current.queue.length || q.some((v,i) => v.itemId !== current.queue[i].itemId || original[i] !== current.originalItemIds[i])) s.queueRev++;
    return validate(s);
  }
  const api = {version,uuid,capabilities,pair,same,device,group,belongs,scope,check,registration,Wire,empty,validate,continuation,edit};
  if (typeof module !== 'undefined') module.exports = api;
  else window.EmoV3 = api;
})();
