/* Both existing shells render the same selected device or group and dispatch the same messages. */
(() => {
  'use strict';
  const id = name => document.getElementById(name), t=window.i18nText;
  const text = (key,value) => { if (id(key)) id(key).textContent=value ?? '—'; };
  const audio=id('strict-player-audio'),root=id('strict-player-root') || id('strict-control-root');
  const conf=JSON.parse(id('emo-bootstrap').textContent), account=document.body.dataset.account;
  const v=window.EmoV3, {pair,same,device,group,scope,belongs,uuid,check}=v;
  const {stableIdentity,PlayerOwnerLock}=window.EmoPlayerOwner;
  const storage=audio?localStorage:sessionStorage;
  const me={
    clientId:stableIdentity(storage,audio?'emosonic.webPlayer.clientId.v2':'emosonic.webControl.clientId.v2',audio?'web-player-':'web-control-'),
    deviceSessionId:stableIdentity(storage,'emosonic.v3.session.'+account+(audio?'.player':'.console'),'web-session-'),
    roles:audio?['player','controller']:['controller'],capabilities:v.capabilities(!!audio),
    deviceName:audio?'Web Player':'Web Control'
  };
  const key='emosonic.webPlayer.v3.'+account+'.'+me.clientId;
  const meta=Object.create(null), wire=new v.Wire(conf,me,event,connection);
  const player=audio && new v.Player(wire,audio,localStorage,key,async songId=>{
    await ensure([songId]);return meta[songId];
  },render,notice);
  const lock=audio && new PlayerOwnerLock({onLost:revoke});
  const draft=[],candidates=new Map(), logs=[];
  let devices=[],groups=[],selection=audio?device(me):null,revision=-1,choice=0,full,loading,invalid=false;
  let armed, initial=true, renderedDevices, refreshTask;
  const displayName = device => device?.alias?.trim() || device?.deviceName?.trim() || device?.clientId || '—';
  const online = d => devices.find(x=>same(x,d));
  const memberOf = d => groups.find(g=>belongs(g,d));
  const selectedGroup=()=>groups.find(g=>g.groupId===selection?.groupId);
  const local=()=>audio && (selection?.kind==='device' && same(selection,me) ||
    !wire.ready && player.group && selection?.groupId===player.group.groupId);
  const selectedDevice=()=>local()?me:selection?.kind==='group'?online(selectedGroup()?.leader):online(selection);
  const current=()=>local()?player.sample():full && same(full,selectedDevice())?full:null;
  const capture=()=>JSON.stringify([account,choice,selection,local()?null:wire.generation]);
  const active=guard=>!invalid && guard===capture() && (!audio || lock.acquired);
  const fmt=ms=>Number.isFinite(ms)?Math.floor(ms/60000)+':'+String(Math.floor(ms/1000)%60).padStart(2,'0'):'—';
  function notice(error) {
    if (invalid) return;
    const message=({busy:t('Switching to ','正在切到')+displayName(online(error.target) || error.target),
      target_changed:t('Target changed','播放对象已变化'),offline:t('Device unavailable','设备暂不可用'),
      item_missing:t('Track removed','这首歌已经移除'),storage_failed:t('Save failed','保存失败'),
      timeout:t('Result unknown','结果暂未确认'),prepare_failed:t('Could not start playback','未能起播'),
      not_supported:t('Incompatible server','服务端版本不兼容')})[error?.message] ||
      (typeof error==='string'?error:t('Could not complete','操作未完成'));
    if (window.emoMusic) emoMusic.notice(message);
    else {const box=id(audio?'strict-player-error':'strict-control-error');box.textContent=message;box.classList.remove('d-none');}
    if (['target_changed','item_missing','timeout'].includes(error?.message) && wire.ready) refresh();
  }
  const safe=fn=>(...args)=>Promise.resolve().then(()=>fn(...args)).catch(notice);
  function bind(name,fn,type='click') {if (id(name)) id(name)['on'+type]=safe(fn);}
  function btn(label,fn,style='btn btn-sm') {
    const b=document.createElement('button');b.type='button';b.className=style;b.textContent=label;
    b.onclick=safe(e=>{e.stopPropagation();return fn();});return b;
  }
  function debug(action) {
    logs.unshift(new Date().toLocaleTimeString()+' · '+action);logs.length=Math.min(logs.length,20);
    text(audio?'strict-player-log':'strict-control-log',logs.join('\n'));
  }
  async function ensure(ids) {
    const missing=Array.from(new Set(ids.filter(song=>song && !meta[song])));
    for (let start=0;start<missing.length;start+=50) {
      const params=new URLSearchParams();
      for (const value of missing.slice(start,start+50)) params.append('ids',value);
      const data=await emoMusic.read(root.dataset.metaUrl+'?'+params);
      check(!invalid);Object.assign(meta,data);
    }
  }
  function select(target,manual=true) {
    if (manual && candidates.size) notice(t('Selection cancelled','已取消待播'));
    choice++;selection=target;full=null;renderedDevices=null;armed=null;candidates.clear();
    render();hydrate();
  }
  const choose=d=>select(memberOf(d)?group(memberOf(d)):device(d));
  function hydrate() {
    const d=selectedDevice(),s=d?.state;
    if (local()) {
      const ids=player.state.queue.map(i=>i.songId);
      if (ids.some(song=>!meta[song])) ensure(ids).then(render).catch(notice);
      return;
    }
    if (!wire.ready || !d || !Number.isSafeInteger(s?.queueRev) ||
        (full && same(d,full) && full.queueRev===s.queueRev)) return;
    const guard=capture(), token=guard+'#'+s.queueRev;
    if (loading===token) return;
    loading=token;
    wire.request('device.list',{target:device(d),queueRev:s.queueRev},'state').then(async reply=>{
      if (!active(guard) || loading!==token || selectedDevice()?.state?.queueRev!==s.queueRev) return;
      check(reply.complete && same(reply.snapshot,d) && reply.snapshot.queueRev===s.queueRev);
      full=v.validate(reply.snapshot);
      render();
      await ensure(full.queue.map(i=>i.songId));if(active(guard))render();
    }).catch(notice).finally(()=>{if (loading===token)loading=null;});
  }
  function updateList(p) {
    if (invalid || !p.complete || p.revision<revision) return;
    revision=p.revision;
    devices=p.devices.filter(d=>d.roles.includes('player'));
    groups=p.groups;
    if (initial) {
      const query=new URLSearchParams(location.search);
      const requested=online({clientId:query.get('clientId'),deviceSessionId:query.get('deviceSessionId')});
      if (!audio && requested) choose(requested);
      initial=false;
    }
    if (player && lock.acquired) player.serial(()=>player.membership(p)).catch(notice);
    const g=selectedGroup();
    if (g) selection=group(g);
    if (selection?.kind==='device' && memberOf(selection) && !(local() && player.exit))
      select(group(memberOf(selection)),false);
    if (full && (!same(full,selectedDevice()) || full.queueRev!==selectedDevice()?.state?.queueRev)) full=null;
    else if (full && selectedDevice().state.stateSeq>full.stateSeq) merge(selectedDevice().state);
    if (candidates.size && (!selectedDevice() || Array.from(candidates.values()).some(d=>!online(d) || memberOf(d)))) {
      candidates.clear();armed=null;
    }
    render();hydrate();
  }
  function refresh() {
    if (!wire.ready || refreshTask) return refreshTask;
    const gen=wire.generation;
    refreshTask=wire.request('device.list',{},'state').then(p=>{if (wire.generation===gen) updateList(p);})
      .catch(e=>debug(e.message)).finally(()=>{if (gen===wire.generation) refreshTask=null;});
    return refreshTask;
  }
  function merge(p) {
    if (Array.isArray(p.queue)) full=v.validate(p);
    else if (full && full.queueRev===p.queueRev) {
      const i=full.queue.findIndex(x=>x.itemId===p.currentItemId);
      if (i<0 && p.currentItemId) full=null;
      else full={...full,...p,currentIndex:i};
    } else full=null;
  }
  function event(m) {
    const p=m.payload;
    if (m.action==='device.list.changed') return updateList(p);
    if (m.action==='device.state.changed' || m.action==='device.volume.report') {
      const d=online(p);
      if (!d) return refresh();
      if (p.stateSeq!=null && d.state?.stateSeq>=p.stateSeq) return;
      d.state={...d.state,...p};
      if (same(d,selectedDevice()) && !local() && m.action==='device.state.changed') {
        merge(p);
        if (candidates.size && p.currentItemId && (!armed || p.commandId && p.commandId!==armed)) {
          candidates.clear();armed=null;
        }
        hydrate();
      }
      render();return;
    }
    debug(m.action);
    if (player && lock.acquired) player.event(m);
  }
  function connection(status,reply) {
    const ready=status==='ready';
    debug(status);
    const label=ready?t('Connected','已连接'):status==='connecting'?t('Connecting','连接中'):t('Offline','已离线');
    text(audio?'stage-network':'strict-control-connection',label);
    text('strict-connection-state',label);
    id('strict-retry-connection').hidden=ready || status==='connecting' || invalid;
    const prefix=audio?'strict-':'strict-control-';
    for (const [k,value] of Object.entries({'client-id':me.clientId,'device-id':me.deviceSessionId,protocol:v.version,
        schema:reply?.diagnostics?.schemaHash,build:reply?.diagnostics?.serverBuildCommit,
        capabilities:Object.keys(wire.agreed || {}).filter(k=>wire.agreed[k]).join(', ')})) text(prefix+k,value);
    if (ready) {
      if (player) me.capabilities={...wire.agreed};
      player?.report();refresh();
    }
    else {
      player?.invalidate();
      devices=[];groups=[];full=null;revision=-1;refreshTask=null;renderedDevices=null;armed=null;candidates.clear();
      if (status==='not_supported') notice(new Error(status));
      render();
    }
  }
  function revoke() {
    invalid=true;
    if (player) {player.active=false;player.plan++;audio.pause();lock.release();id('strict-owner-warning').classList.remove('d-none');}
    wire.socket.disconnect();root.inert=true;
  }
  async function syncJoin(g,leader,members,playCommandId) {
    const prior=choice;
    const reply=await wire.execute(g?'sync.join':'sync.start',{...(g?{target:group(g)}:{leader:pair(leader)}),
      members:members.map(pair),...(playCommandId && {playCommandId})});
    await refresh();
    const joined=groups.find(x=>x.groupId===(g?.groupId || reply.groupId));
    if (joined && prior===choice) select(group(joined),false);
  }
  function join(d) {
    const leader=selectedDevice(),g=selectedGroup();
    check(leader && !same(leader,d));
    if (g || current()?.currentItemId) return syncJoin(g,leader,[d]);
    check(current() && current().queue.length===0);
    if (candidates.has(d.clientId)) candidates.delete(d.clientId);
    else {check(candidates.size<20,'too_large');candidates.set(d.clientId,pair(d));}
    renderedDevices=null;render();
  }
  async function stop(g,d) {
    const prior=choice, self=same(d,me),selected=selectedGroup()?.groupId===g.groupId;
    const member=d && (g.members.find(m=>same(d,m)) || pair(g.leader));
    if (!wire.ready && self && player.backup) {
      player.exit={groupId:g.groupId,membershipId:player.backup.membershipId};
      await player.serial(()=>player.restorePersonal());select(device(me));return;
    }
    const result=await wire.execute(d?'sync.leave':'sync.stop',{target:group(g),...(member && {member})});
    await refresh();
    if (prior!==choice) return;
    if (self && !same(g.leader,me)) select(device(me),false);
    else if (selected && !selectedGroup()) {
      const successor=same(g.leader,d)?result.target:g.leader;
      if (online(successor)) select(device(successor),false);
    }
  }
  async function handoff(d) {
    const s=current(),prior=choice;
    check(s?.currentItemId);
    await wire.execute('handoff.start',{source:selection,target:device(d),queueRev:s.queueRev,intentRev:s.intentRev,
      currentItemId:s.currentItemId,...scope(memberOf(d),d),...(local() && {snapshot:player.snapshot()})});
    if (prior===choice && online(d)) select(device(d),false);
    await refresh();
  }
  async function dispatch(action,params={}) {
    check(!invalid && selectedDevice());
    const commandId=uuid(), guard=capture(), prior=choice, g=selectedGroup(), leader=selectedDevice();
    const play=action==='queue.playNow' && candidates.size;
    if (play) armed=commandId;
    if (local() && !wire.ready && player.backup && action!=='device.volume.set') {
      if (player.group) await stop(player.group,me);
      else {
        player.exit={groupId:player.backup.groupId,membershipId:player.backup.membershipId};
        await player.serial(()=>player.restorePersonal());
      }
    }
    const result=local()?await player.local(action,{...params,commandId}):
      await wire.execute(action,{target:selection,commandId,...params});
    if (play && armed===commandId && active(guard) && !result?.blocked && candidates.size) {
      const members=Array.from(candidates.values());candidates.clear();armed=null;
      await syncJoin(null,leader,members,commandId);
    } else if (active(guard) && candidates.size && ['queue.append','queue.insertNext'].includes(action)) {
      candidates.clear();armed=null;notice(t('Selection cancelled','已取消待播'));
    }
    if (g && ['queue.remove','queue.clear'].includes(action) && prior===choice) {
      await refresh();
      if (prior===choice && !selectedGroup() && online(g.leader)) select(device(g.leader),false);
    }
    render();return result;
  }
  function volume(d,value) {
    if (same(d,me)) return player.local('device.volume.set',{volume:value});
    return wire.execute('device.volume.set',{target:device(d),volume:value,...scope(memberOf(d),d)});
  }
  function editQueue(s,index,op) {
    const itemId=s.queue[index].itemId;
    if (op==='remove') return dispatch('queue.remove',{itemId});
    if (op==='play') return dispatch('queue.playItem',{itemId});
    return dispatch('queue.reorder',{itemId,beforeItemId:s.queue[index+(op==='up'?-1:2)]?.itemId ?? null});
  }
  function actions(row,d) {
    const g=memberOf(d),focus=selectedGroup(),leader=selectedDevice(),self=same(d,me);
    if (leader && !same(leader,d) && current()?.currentItemId && d.capabilities.canHandoff && leader.capabilities.canHandoff) {
      const label=g && g===focus?t('Play solo','改为独播'):self?t('Move here','切换播放到本机'):t('Switch playback','切换播放');
      const action=btn(label,()=>handoff(d));
      action.title=t('From ','来自')+displayName(leader)+t(' · Starts playback',' · 接手后播放');
      row.append(action);
    }
    if (g) {
      const lead=same(d,g.leader);
      row.append(btn(lead?t('Pass leadership','退出并交棒'):t('Leave sync','退出同步'),()=>stop(g,d)));
      if (focus && !same(d,me) && audio) {
        for (const delta of [-5,5]) {
          if (d.capabilities.canSetVolume && d.state?.volume!=null) row.append(btn(delta>0?'+':'−',()=>volume(d,Math.min(100,Math.max(0,d.state.volume+delta)))));
        }
      }
    } else if (leader && !same(d,leader) && leader.capabilities.canSyncPlay && d.capabilities.canSyncPlay && current()) {
      row.append(btn((candidates.has(d.clientId)?'✓ ':'')+t('Join sync','加入同步'),()=>join(d)));
    }
  }
  function renderDevices() {
    const list=audio && lock.acquired?[{...me,state:player.state},...devices.filter(d=>!same(me,d))]:devices;
    const target=selectedDevice(),g=selectedGroup();
    const token=JSON.stringify([choice,groups,selection,!!current(),!!current()?.currentItemId,Array.from(candidates),
      list.map(d=>[pair(d),displayName(d),d.state?.volume,d.state?.playbackStatus,d.state?.currentSongId,d.state?.currentItemId])]);
    if (token===renderedDevices) return;
    renderedDevices=token;
    const box=id('sync-devices'),summary=id('group-summary');
    box.replaceChildren();summary.replaceChildren();
    const banner=candidates.size?t('Waiting for your selection','待播 · 请选择歌曲')+' · '+candidates.size:
      (g?t('Sync · ','一起听 · '):'')+displayName(target);
    summary.append(banner);text('mixer-summary',banner);
    if (player?.backup && player.group && !wire.ready) {
      const prior=player.group;
      summary.append(btn(t('Leave sync on this player','本机退出同步'),()=>stop(prior,me)));
    }
    if (candidates.size) summary.append(btn(t('Cancel','取消'),()=>select(selection)));
    for (const groupInfo of groups) {
      const name=displayName(online(groupInfo.leader)||groupInfo.leader);
      const row=document.createElement('div');row.className='row-actions';
      if (g!==groupInfo) {
        row.append(btn(name+' · '+t('Control group','控制此组'),()=>select(group(groupInfo))));
        if (target && !memberOf(target) && target.capabilities.canSyncPlay)
          row.append(btn(t('Join ','加入')+name+t(' group','组'),()=>syncJoin(groupInfo,null,[target])));
      }
      row.append(btn(name+' · '+t('Stop sync','结束同步'),()=>stop(groupInfo)));
      summary.append(row);
    }
    id('strict-device-list')?.replaceChildren();
    id('mixer-devices')?.replaceChildren();
    text('strict-player-count',list.length);text('strict-player-label',list.length);
    if (!audio) id('mixer-empty').hidden=!!list.length;
    for (const d of list) {
      const selected=g?belongs(g,d):same(d,target),label=displayName(d),self=same(d,me);
      const row=document.createElement('div');row.className='row-actions mb-2';
      const click=()=>candidates.size && !memberOf(d)?(same(d,target)?undefined:join(d)):choose(d);
      row.append(btn(label+(selected?' ✓':''),click,'btn'));
      if (!selected && !memberOf(d)) row.append(btn(self?t('Control here','切回本机控制'):t('Control','控制设备'),()=>choose(d)));
      actions(row,d);box.append(row);
      if (audio) continue;
      id('strict-device-list').append(btn(label+(selected?' ✓':''),click,'btn w-100 text-start'));
      const card=id('mixer-template').content.firstElementChild.cloneNode(true);
      const find=sel=>card.querySelector(sel),s=d.state || {};
      find('h3').textContent=label;find('.state-flag').textContent=emoMusic.stateName(s.playbackStatus);
      find('.identity').textContent=memberOf(d)?t('Sync group','一起听'):t('Solo','独播');
      const track=meta[s.currentSongId];
      find('.song').textContent=track?.title || s.currentSongId || '—';
      find('.singer').textContent=track?.artist || '';
      find('.device-art').append(emoMusic.art(track));
      find('.toggle-player').disabled=!s.currentItemId;
      find('.toggle-player').textContent=s.playbackStatus==='playing'?'Ⅱ':'▶';
      find('.toggle-player').onclick=safe(()=>wire.execute(s.playbackStatus==='playing'?'playback.pause':'playback.play',
        {target:memberOf(d)?group(memberOf(d)):device(d)}));
      const slider=find('input');
      slider.disabled=!d.capabilities.canSetVolume;slider.value=s.volume??0;
      find('output').textContent=s.volume==null?'—':s.volume+'%';
      slider.onchange=safe(()=>volume(d,Number(slider.value)));
      find('.choose-source').textContent=selected?t('Selected','控制中'):t('Control','控制设备');
      find('.choose-source').onclick=safe(click);
      find('.open-player').onclick=()=>{choose(d);id('precision-tab').click();};
      actions(find('.sync-actions'),d);
      id('mixer-devices').append(card);
    }
    if (!audio) {
      const ids=list.map(d=>d.state?.currentSongId).filter(x=>x && !meta[x]);
      if (ids.length) ensure(ids).then(()=>{if (ids.some(x=>meta[x])) {renderedDevices=null;render();}}).catch(notice);
    }
  }
  function render() {
    if (!window.emoMusic || invalid) return;
    renderDevices();
    const d=selectedDevice(),s=current(),q=s?.queue || [],i=s?.currentIndex ?? -1,track=meta[q[i]?.songId];
    const name=d?displayName(d):t('Unavailable','目标不可用');
    const playing=s?.playbackStatus==='playing',position=s?.positionMs || 0;
    const duration=q[i]?.durationMs || track?.durationMs || 0;
    const volumeDevice=selectedGroup()?(audio && belongs(selectedGroup(),me)?me:null):d;
    const volumeValue=same(volumeDevice,me)?Math.round(audio.volume*100):volumeDevice?.state?.volume;
    const slider=id(audio?'strict-volume':'strict-device-volume');
    slider.disabled=!volumeDevice?.capabilities.canSetVolume;
    if (document.activeElement!==slider) slider.value=volumeValue ?? 0;
    text(audio?'volume-value':'strict-device-volume-value',volumeValue==null?'—':volumeValue+'%');
    const progress=id(audio?'strict-progress':'remote-position');
    if (document.activeElement!==progress) progress.value=duration?position/duration*1000:0;
    progress.disabled=!duration;
    id('strict-clear-queue').disabled=!q.length;
    id('queue-shuffle').setAttribute('aria-pressed',String(!!s?.shuffle));
    id('queue-shuffle').classList.toggle('active',!!s?.shuffle);
    text('queue-repeat',({one:t('Repeat one','单曲循环'),all:t('Repeat all','列表循环')})[s?.repeatMode] || t('Repeat off','不循环'));
    id('queue-rate').value=s?.playbackRate || 1;
    const guard=capture();
    const action=safe((index,op)=>{check(active(guard));return editQueue(s,index,op);});
    if (audio) {
      text('strict-position',fmt(position)+' / '+fmt(duration));
      for (const key of ['prev','next','play','pause']) id('strict-'+key).disabled=!q.length;
      renderPlayer({queue:q.map(x=>x.songId),itemIds:q.map(x=>x.itemId),identity:guard,index:i,trackMeta:meta,
        playing,targetLabel:(selectedGroup()?t('Sync · ','一起听 · '):'')+name},
        {busy:!s,format:fmt,play:index=>action(index,'play'),edit:action});
    } else {
      const status=s?emoMusic.stateName(s.playbackStatus):'—';
      for (const suffix of ['','-summary']) {text('strict-selected-player'+suffix,name);text('strict-selected-state'+suffix,status);}
      text('strict-control-disabled-reason',slider.disabled?t('Use individual volume','请分设备调音'):'');
      text('selected-client-id',d?.clientId);text('strict-selected-context',selection?.groupId);
      text('strict-selected-queue-revision',s?.queueRev);text('strict-selected-control-version',s?.intentRev);
      id('strict-context-empty').hidden=!!d;id('strict-context-active').classList.toggle('d-none',!d);
      id('strict-initial-queue').classList.remove('d-none');
      text('strict-now-title',track?.title || q[i]?.songId);text('strict-now-artist',track?.artist);
      const cover=id('strict-now-cover');cover.classList.toggle('d-none',!track?.coverUrl);
      if (track?.coverUrl) cover.src=track.coverUrl;
      text('strict-selected-position',fmt(position));text('strict-selected-duration',fmt(duration));
      id('strict-playback-progress').style.width=(duration?position/duration*100:0)+'%';
      text('strict-queue-summary',q.length);
      document.querySelectorAll('.control-command').forEach(b=>b.disabled=!q.length);
      for (const key of ['strict-initial-submit','queue-append','queue-insert']) id(key).disabled=!draft.length || !s;
      id('queue-insert').hidden=!q.length || !!candidates.size;
      id('queue-append').hidden=!!candidates.size;
      id('remote-replace').disabled=!d;
      const list=id('strict-control-queue'),token=JSON.stringify([guard,s?.queueRev,i,q.map(x=>meta[x.songId]?.title)]);
      if (list.dataset.version===token) return;
      list.dataset.version=token;list.replaceChildren();
      q.forEach((item,index)=>{
        const row=document.createElement('li');row.className='song-row'+(i===index?' is-current':'');
        row.append(btn(meta[item.songId]?.title||item.songId,()=>action(index,'play'),'btn song-copy text-start'));
        if (index) row.append(btn('↑',()=>action(index,'up')));
        if (index<q.length-1) row.append(btn('↓',()=>action(index,'down')));
        row.append(btn('−',()=>action(index,'remove')));list.append(row);
      });
    }
  }
  function commit(tracks,append,guard=capture()) {
    check(active(guard));emoMusic.validateTracks(tracks);
    for (const track of tracks) meta[track.id]=track;
    return dispatch(append?'queue.append':'queue.playNow',{songIds:tracks.map(x=>x.id),...(!append && {startIndex:0})})
      .then(result=>({queued:append,blocked:!!result?.blocked}));
  }
  if (audio) window.emoPlayer={ready:()=>lock.acquired && !invalid,
    capture,current:active,commit,revoke,render,append:safe(tracks=>commit(tracks,true))};
  async function start() {
    if (audio) {
      if (!await lock.acquire()) {revoke();return;}
      audio.volume=.7;
      try {player.restore();} catch {notice(new Error('storage_failed'));}
      window.dispatchEvent(new Event('emosonic:owner'));
      bind('strict-reset-device',()=>{
        if (confirm(t('Reset this player?','重置网页设备？'))) {
          revoke();storage.removeItem(key);storage.removeItem('emosonic.webPlayer.clientId.v2');location.reload();
        }
      });
      setInterval(()=>{
        if (!lock.acquired || player.loading || player.state.playbackStatus!=='playing') return;
        player.report(true);render();
      },1000);
      setInterval(()=>{if(lock.acquired && !player.loading && player.state.playbackStatus==='playing') {
        try {player.sample();player.write();} catch(e){notice(e);}
      }},10000);
    }
    for(const op of ['play','pause','next','prev']) {
      const button=id('strict-'+op)||document.querySelector('[data-control="player.'+op+'"]');
      button.onclick=safe(()=>dispatch('playback.'+op));
    }
    bind('strict-retry-connection',()=>wire.socket.connect());
    bind('strict-refresh-devices',refresh);
    bind('mixer-manage',()=>id('precision-tab').click());
    bind('queue-rate',e=>dispatch('playback.setRate',{playbackRate:Number(e.target.value)}),'change');
    bind('queue-shuffle',()=>dispatch('playback.setMode',{shuffle:!current()?.shuffle}));
    bind('queue-repeat',()=>dispatch('playback.setMode',{repeatMode:({one:'off',all:'one',off:'all'})[current()?.repeatMode]}));
    bind('strict-clear-queue',()=>{
      const s=current(),guard=capture(),dialog=id('clear-choice');
      const send=mode=>{
        check(active(guard) && current()?.queueRev===s.queueRev);
        if (mode==='keepCurrent') check(current().currentItemId===s.currentItemId);
        return dispatch('queue.clear',{mode,queueRev:s.queueRev,...(mode==='keepCurrent' && {currentItemId:s.currentItemId})});
      };
      if (s.queue.length===1) return send('all');
      text('clear-message',displayName(selectedDevice())+' · '+s.queue.length+t(' tracks',' 首'));
      dialog.returnValue='cancel';
      dialog.onclose=safe(()=>{if (dialog.returnValue!=='cancel') return send(dialog.returnValue);});
      dialog.showModal();
    });
    const seek=ms=>dispatch('playback.seek',{currentItemId:current().currentItemId,positionMs:Math.max(0,Math.round(ms))});
    bind('strict-seek-back',()=>seek(current().positionMs-15000));
    bind('strict-seek-forward',()=>seek(current().positionMs+15000));
    bind(audio?'strict-progress':'remote-position',e=>{
      const s=current(),item=s.queue[s.currentIndex];
      return seek(Number(e.target.value)*(item.durationMs || meta[item.songId]?.durationMs)/1000);
    },'change');
    bind(audio?'strict-volume':'strict-device-volume',e=>volume(selectedGroup()?me:selectedDevice(),Number(e.target.value)),'change');
    const search=async ()=>{
      const q=id(audio?'strict-search':'strict-library-query').value;
      const {tracks}=await emoMusic.read(root.dataset.searchUrl+'?q='+encodeURIComponent(q));
      if (audio) {
        const box=id('strict-search-results');box.replaceChildren();
        for(const track of tracks) {
          const row=document.createElement('li');row.className='song-row';
          row.append(btn(track.label||track.title,()=>commit([track],false),'btn song-copy text-start'));
          if (!candidates.size) {
            row.append(btn('+',()=>commit([track],true)));
            if (current()?.currentItemId) row.append(btn(t('Play next','下一首播放'),()=>dispatch('queue.insertNext',
              {songIds:[track.id],currentItemId:current().currentItemId})));
          }
          box.append(row);
        }
      } else id('strict-library-results').replaceChildren(...tracks.map(track=>new Option(track.label,track.id)));
    };
    bind('strict-search-button',search);
    if (audio) id('strict-search').onkeydown=e=>{if(e.key==='Enter')safe(search)();};
    else {
      id('strict-library-search').onsubmit=e=>{e.preventDefault();safe(search)();};
      bind('strict-library-add',()=>{
        const option=id('strict-library-results').selectedOptions[0];
        if(!option)return;
        draft.push(option.value);const row=document.createElement('li');row.textContent=option.text;
        id('strict-initial-tracks').append(row);render();
      });
      for(const [key,action] of [['strict-initial-submit','queue.playNow'],['queue-append','queue.append'],['queue-insert','queue.insertNext']]) {
        bind(key,async()=>{
          await dispatch(action,{songIds:draft.slice(),...(action==='queue.playNow' && {startIndex:0}),
            ...(action==='queue.insertNext' && {currentItemId:current().currentItemId})});
          draft.length=0;id('strict-initial-tracks').replaceChildren();render();
        });
      }
      const params=new URLSearchParams(location.search);
      const kind=['playTrack','playSmartCard','playPlaylist','playAlbum','playMood'].find(k=>params.has(k));
      if (kind) {
        id('remote-candidate').hidden=false;text('remote-title',params.get(kind));text('remote-replace',t('Play','播放'));
        bind('remote-replace',async()=>{
          const guard=capture(),tracks=await emoMusic.resolve({kind,key:params.get(kind)});
          await commit(tracks,false,guard);id('remote-candidate').hidden=true;
        });
      }
    }
    window.addEventListener('emosonic:account-changed',revoke);
    window.addEventListener('emosonic:language-change',()=>{renderedDevices=null;render();});
    window.addEventListener('pagehide',()=>{if(player && lock.acquired && !player.loading){player.sample();player.write();}revoke();});
    window.addEventListener('pageshow',e=>{if(e.persisted)location.reload();});
    render();hydrate();wire.socket.connect();
    setInterval(refresh,15000);
  }
  document.addEventListener('DOMContentLoaded',safe(start));
})();
