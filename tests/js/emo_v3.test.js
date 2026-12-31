'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const v = require('../../supysonic/static/js/emo_v3.js');
const {Player} = require('../../supysonic/static/js/emo_v3_player.js');
const e = require('../../specs/emosonic_v3_examples.json');
const now = e.snapshot.sampledAtServerMs;
const wait = ms => new Promise(resolve => setTimeout(resolve,ms));
const id = v.pair;
const member = e.group.members[0];
const command = (player,action,p) => player.command(action,p,performance.now(),player.wire.generation,player.selection);

class Audio extends EventTarget {
  paused=true;
  ended=false;
  duration=180;
  volume=.6;
  muted=false;
  currentTime=0;
  plays=0;
  loads=0;
  load() {
    this.loads++;
    this.currentTime=0;this.ended=false;
    queueMicrotask(()=>this.dispatchEvent(new Event('loadedmetadata')));
  }
  removeAttribute(key) { delete this[key]; }
  pause() { this.paused=true; }
  async play() { this.plays++;this.paused=false; }
  end() { this.ended=this.paused=true;this.dispatchEvent(new Event('ended')); }
}

function fixture(me=e.register) {
  const sent=[], errors=[],store=new Map();
  const wire={me:id(me),ready:true,now:()=>now,generation:1,
    request:async(action,p,type)=>sent.push({action,p,type})};
  const storage={setItem:(k,v)=>store.set(k,v),getItem:k=>store.get(k)};
  const audio=new Audio();
  const player=new Player(wire,audio,storage,'personal',
    async song=>({streamUrl:'test/'+song,durationMs:180000}),()=>{},error=>errors.push(error));
  return {wire,storage,sent,audio,player,errors};
}

test('V3 registration binds exact device, capabilities, nonce, epoch and action',()=>{
  const ack={type:'system',action:'system.ack',payload:e.registerAck,connectionNonce:'n',connectionEpoch:1};
  assert.deepEqual(v.registration(ack,e.register),v.capabilities(true));
  for(const change of [{action:'device.list'},{deviceSessionId:'stale'},{protocolVersion:'2.12.0'},
    {negotiatedCapabilities:{...v.capabilities(true),unknown:true}},{unknown:1}]) {
    assert.throws(()=>v.registration({...ack,payload:{...ack.payload,...change}},e.register));
  }
  assert.throws(()=>v.registration({...ack,connectionEpoch:0},e.register));
  assert.throws(()=>v.registration({...ack,connectionNonce:null},e.register));
});

test('a command result arriving before the ACK wins once and an old connection cannot finish it',async()=>{
  const wire=Object.assign(Object.create(v.Wire.prototype),{me:e.register,nonce:'n',epoch:2,
    ready:true,pending:new Map(),results:new Map(),onEvent:()=>{}});
  let finish;
  wire.request=()=>new Promise(resolve=>{finish=resolve;});
  const result=wire.execute('playback.pause',{commandId:'c'});
  const packet={type:'event',action:'command.result',connectionNonce:'n',connectionEpoch:1,
    payload:{source:id(e.register),commandId:'c',success:true}};
  wire.receive(packet);assert.equal(wire.results.size,1);
  wire.receive({...packet,connectionEpoch:2});finish();
  assert.equal((await result).success,true);assert.equal(wire.results.size,0);
});

test('repeated songs retain individual identity through order, shuffle, removal and edits',()=>{
  const moved=v.edit(e.snapshot,'queue.reorder',e.reorder);
  assert.deepEqual(moved.originalItemIds,['a1','a2','b']);
  assert.equal(moved.currentItemId,'a2');assert.equal(moved.currentIndex,1);
  const shuffled=v.edit(moved,'playback.setMode',{shuffle:true});
  const restored=v.edit(shuffled,'playback.setMode',{shuffle:false});
  assert.deepEqual(restored.queue.map(i=>i.itemId),moved.originalItemIds);
  const next=v.edit(moved,'queue.remove',{itemId:'a2'});
  assert.equal(next.currentItemId,'b');assert.equal(next.positionMs,0);
  assert.equal(v.edit(e.snapshot,'queue.remove',{itemId:'a2'}).currentItemId,'b');
  assert.throws(()=>v.edit(next,'queue.remove',{itemId:'a2'}),/item_missing/);
  assert.throws(()=>v.edit(moved,'queue.insertNext',{songIds:['A'],currentItemId:'a1'}),/item_missing/);
  const appended=v.edit(v.empty(),'queue.append',{songIds:['A','A']});
  assert.equal(appended.playbackStatus,'paused');assert.notEqual(appended.queue[0].itemId,appended.queue[1].itemId);
});

test('clear keeps the sampled occurrence only, full clear survives a natural transition',()=>{
  const kept=v.edit(e.snapshot,'queue.clear',e.keep);
  assert.equal(kept.positionMs,74000);assert.deepEqual(kept.originalItemIds,['a2']);
  const advanced=v.edit(e.snapshot,'playback.next',{},true);
  assert.equal(advanced.intentRev,12);
  assert.throws(()=>v.edit(advanced,'queue.clear',e.keep),/target_changed/);
  const cleared=v.edit(advanced,'queue.clear',{mode:'all',queueRev:9});
  assert.equal(cleared.currentIndex,-1);assert.equal(cleared.playbackStatus,'idle');
  assert.throws(()=>v.edit(advanced,'queue.clear',{mode:'all',queueRev:8}));
});

test('natural EOF repeats one, stops without repeat and does not depend on the socket',async()=>{
  const {player,audio,wire,sent}=fixture();wire.ready=false;
  await player.local('queue.playNow',{songIds:['A','B'],startIndex:0,repeatMode:'one'});
  const first=player.state.currentItemId,initial=player.state.intentRev;
  audio.ended=true;audio.paused=true;
  // Setting currentTime on real media clears ended.
  Object.defineProperty(audio,'currentTime',{get(){return this.position||0;},set(v){this.position=v;this.ended=false;}});
  audio.end();await player.tail;
  assert.equal(player.state.currentItemId,first);assert.equal(player.state.intentRev,initial);
  await player.local('playback.next',{});
  assert.equal(player.state.currentIndex,1);
  await player.local('playback.setMode',{repeatMode:'off'});
  wire.generation++;
  audio.end();await player.tail;
  assert.equal(player.state.playbackStatus,'stopped');assert.equal(sent.length,0);
});

test('handoff projects to actual start across the tail, handles paused and refuses indeterminate duration',()=>{
  const tail={...e.snapshot,positionMs:178000};
  const next=v.continuation(tail,2500);
  assert.equal(next.currentItemId,'a1');assert.equal(next.positionMs,500);
  assert.equal(v.continuation({...tail,repeatMode:'one'},2500).currentItemId,'a2');
  assert.equal(v.continuation({...tail,playbackStatus:'paused'},2500).positionMs,178000);
  assert.throws(()=>v.continuation({...tail,repeatMode:'off'},2500),/prepare_failed/);
  assert.throws(()=>v.continuation({...tail,queue:tail.queue.map(i=>({...i,durationMs:null}))},2500,()=>null));
});

test('handoff start deadline is measured locally, independent of server time',async()=>{
  const {player,audio,wire}=fixture();
  wire.now=()=>now+300;
  const [name,result]=await player.handoff(e.play,performance.now()-7900,()=>{});
  assert.equal(name,'handoff.complete');assert.equal(result.success,true);
  assert.equal(result.saveResult,'written');assert.equal(result.positionMs,74300);
  assert.equal(result.snapshot.volume,60);assert.equal(audio.plays,1);
  const fresh=fixture();
  const [,late]=await fresh.player.handoff(e.play,performance.now()-8100,()=>{});
  assert.equal(late.success,false);assert.equal(fresh.audio.plays,0);
});

test('missing clock falls back to local preparation time, and unsuccessful storage cannot be success',async()=>{
  const {player,wire,storage}=fixture();wire.now=()=>null;
  storage.setItem=()=>{throw new Error('quota');};
  const [,result]=await player.handoff(e.play,performance.now()-150,()=>{});
  assert.equal(result.success,false);assert.equal(result.playing,true);assert.equal(result.saveResult,'failed');
  assert.ok(player.state.positionMs>=74149);
});

test('duplicate deliveries of a handoff never replay the same audio',async()=>{
  const {player,sent,audio}=fixture();
  for(let i=0;i<2;i++) player.event({type:'command',action:'handoff.play',payload:e.play});
  await player.tail;await wait(0);
  assert.equal(audio.plays,1);
  const replies=sent.filter(s=>s.action==='handoff.complete');
  assert.equal(replies.length,2);assert.deepEqual(replies[0].p,replies[1].p);
});

test('release follows natural progress, never a new manual play or changed scope',async()=>{
  const {player}=fixture(e.snapshot);
  player.state=v.edit(e.snapshot,'playback.next',{},true);
  assert.equal((await command(player,'handoff.release',e.release))[1].success,true);
  assert.equal(player.state.playbackStatus,'idle');
  player.state=v.edit(e.snapshot,'playback.next');
  assert.equal((await command(player,'handoff.release',e.release))[1].success,false);
  player.state=structuredClone(e.snapshot);player.group=e.group;
  assert.equal((await command(player,'handoff.release',e.release))[1].success,false);
});

test('departure pause binds the previous queue, intent and playing item and rejects groups',async()=>{
  const {player}=fixture(e.snapshot);player.state=structuredClone(e.snapshot);
  const pause={...e.release,offerId:'offer',currentItemId:'a2'};
  for(const bad of [{queueRev:8},{intentRev:11},{currentItemId:'a1'}])
    assert.equal((await command(player,'playback.pause',{...pause,...bad}))[1].success,false);
  player.group=e.group;
  assert.equal((await command(player,'playback.pause',pause))[1].success,false);
  player.group=null;
  assert.equal((await command(player,'playback.pause',pause))[1].success,true);
  assert.equal(player.state.playbackStatus,'paused');
});

test('sync retains the personal queue and heartbeats do not replace a scheduled action',async()=>{
  const {player,audio,errors}=fixture(member);
  await player.local('queue.append',{songIds:['private']});
  const p={...e.group,membershipId:member.membershipId,snapshot:e.snapshot,effectiveAtServerMs:now+30};
  const [,ready]=await command(player,'sync.prepare',p);assert.equal(ready.success,true);
  const list={complete:true,pending:[],retentions:[],groups:[e.group]};
  const attached=player.serial(()=>player.membership(list));
  player.event({action:'sync.state.push',payload:p});
  await attached;await player.tail;
  const scheduled=player.scheduled;
  player.sync({...p,snapshot:e.progress});assert.equal(player.scheduled,scheduled);
  await wait(60);await player.tail;
  assert.equal(player.state.playbackStatus,'playing');assert.equal(audio.plays,1);
  const intent=player.state.intentRev;
  player.sync({...p,snapshot:{...e.progress,stateSeq:48,positionMs:80000},effectiveAtServerMs:now});
  await wait(5);await player.tail;
  assert.equal(player.state.intentRev,intent);assert.equal(audio.currentTime,80);
  player.sync({...p,snapshot:{...e.progress,stateSeq:49,currentItemId:'a1'}});
  assert.equal(player.lastSync.snapshot.stateSeq,48);
  await player.membership({...list,groups:[]});
  assert.equal(player.state.queue[0].songId,'private');assert.equal(player.state.playbackStatus,'paused');
  assert.equal(errors.length,0);
});

const basis=Object.fromEntries(['queueRev','intentRev','currentItemId'].map(k=>[k,e.snapshot[k]]));
const sync={...e.group,membershipId:member.membershipId,snapshot:e.snapshot,effectiveAtServerMs:now};
async function synced() {
  const f=fixture(member), p=f.player;
  await command(p,'sync.prepare',sync);
  await p.membership({complete:true,pending:[],retentions:[],groups:[e.group]});
  p.sync(sync);
  await wait(5);await p.tail;
  return f;
}

test('adjust small sync drift transiently without reloading, seeking or changing the logical rate',async()=>{
  const {audio,player}=await synced(),rate=e.snapshot.playbackRate,position=e.snapshot.positionMs;
  const intent=player.state.intentRev;
  let seq=60;
  for (const [error,delta] of [[90,.02],[-220,-.04],[30,0],[251,0]]) {
    player.sync({...sync,snapshot:{...e.progress,stateSeq:++seq,positionMs:position+error}});
    await wait(5);await player.tail;
    assert.equal(audio.playbackRate,rate+delta);
    assert.equal(player.state.playbackRate,rate);
    assert.equal(player.state.intentRev,intent);
    assert.equal(audio.currentTime,(position+(error===251?251:0))/1000);
    assert.equal(audio.loads,1);
  }
});

test('member honours the deadline, cancellation and actual leader state without double execution',async()=>{
  const {player,audio}=await synced();
  const prediction={...sync,basis,planId:'pause',effectiveAtServerMs:now+30,
    snapshot:{...e.snapshot,intentRev:13,playbackStatus:'paused',sampledAtServerMs:now+30}};
  player.sync(prediction);
  const scheduled=player.scheduled;
  player.sync({...sync,snapshot:e.progress});
  assert.equal(player.scheduled,scheduled);
  assert.equal(audio.paused,false);
  player.event({action:'sync.plan.cancel',payload:{...prediction,membershipId:'wrong'}});
  assert.equal(player.scheduled,scheduled);
  player.event({action:'sync.plan.cancel',payload:prediction});
  player.sync(prediction);
  await wait(50);await player.tail;
  assert.equal(audio.paused,false);
  player.sync({...prediction,planId:'next'});
  assert.equal(audio.paused,false);
  await wait(50);await player.tail;
  assert.equal(audio.paused,true);
  const intent=player.state.intentRev;
  player.sync({...sync,snapshot:{...prediction.snapshot,stateSeq:53}});
  await wait(5);await player.tail;
  assert.equal(player.state.intentRev,intent);
  assert.equal(audio.loads,1);
});

test('scheduled leader command leaves local actions available, rechecks intent and only reports through result',async()=>{
  const {player,audio,sent}=fixture(e.group.leader);
  player.group=e.group;
  player.state=structuredClone(e.snapshot);
  await player.load(player.state,()=>{},true);
  const payload={basis,planId:'pause',target:v.group(e.group),source:id(member),commandId:'one',effectiveAtServerMs:now+30};
  player.event({action:'playback.pause',type:'command',payload});
  await player.local('device.volume.set',{volume:60});
  assert.equal(audio.paused,false);
  player.event({action:'sync.plan.cancel',payload:{...e.group,planId:'pause'}});
  await wait(50);await player.tail;
  assert.equal(sent.at(-1).p.code,'superseded');
  assert.equal(audio.paused,false);
  player.event({action:'playback.pause',type:'command',payload:{...payload,commandId:'two',planId:'pause2'}});
  await player.local('queue.playItem',{itemId:e.snapshot.currentItemId});
  await wait(50);await player.tail;
  assert.equal(sent.at(-1).p.success,false);
  assert.equal(audio.paused,false);
  sent.length=0;
  player.event({action:'playback.pause',type:'command',payload:{...payload,commandId:'three',planId:'pause3',
    basis:{...basis,intentRev:player.state.intentRev}}});
  assert.equal(audio.paused,false);
  await wait(50);await player.tail;
  assert.equal(audio.paused,true);
  assert.equal(sent.length,1);
  assert.equal(sent[0].p.success,true);
});

test('a newer pause, seek, equivalent-song selection or same-item replay wins over a pending start',async()=>{
  const paused={...sync,snapshot:{...e.snapshot,playbackStatus:'paused'}};
  for (const change of [{playbackStatus:'paused'}, {positionMs:32000},
    {currentItemId:'a1',currentIndex:0,positionMs:0},{positionMs:0}]) {
    const {player,audio}=await synced();
    player.sync({...paused,snapshot:{...paused.snapshot,stateSeq:47,intentRev:13}});
    await wait(5);await player.tail;
    const plan={...sync,basis:{...basis,intentRev:13},planId:'play',effectiveAtServerMs:now+25,
      snapshot:{...e.snapshot,stateSeq:47,intentRev:14,sampledAtServerMs:now+25}};
    player.sync(plan);
    const replacement={...e.snapshot,stateSeq:48,intentRev:14,...change};
    player.sync({...sync,snapshot:replacement});
    player.sync(plan);
    await wait(45);await player.tail;
    assert.equal(player.state.currentItemId,replacement.currentItemId);
    assert.equal(player.state.playbackStatus,replacement.playbackStatus);
    assert.equal(player.state.positionMs,replacement.positionMs);
    assert.equal(audio.plays,replacement.playbackStatus==='paused'?1:2);
  }
});

test('a failed preview cannot replace the authority of the previous leader report',async()=>{
  const {player,audio}=await synced();
  const plan={...sync,basis,planId:'failed',snapshot:{...e.snapshot,intentRev:13,playbackStatus:'paused'}};
  player.sync(plan);await wait(5);await player.tail;
  assert.equal(audio.paused,true);
  assert.equal(player.lastSync.snapshot.intentRev,basis.intentRev);
  player.cancel(plan);
  player.sync({...sync,snapshot:{...e.snapshot,stateSeq:70}});
  await wait(5);await player.tail;
  assert.equal(audio.paused,false);
  assert.equal(audio.loads,1);
});

test('retention binds the membership and exact operation, and promotion advances intent',async()=>{
  const {player,sent}=fixture(member);
  player.state=structuredClone(e.snapshot);player.group=e.group;
  player.backup={groupId:e.group.groupId,membershipId:'m2',personal:v.empty()};
  const [,reply]=await command(player,'sync.promote',{...e.group,membershipId:'m2',operationId:'h3',snapshot:e.snapshot});
  assert.equal(reply.success,true);assert.equal(reply.snapshot.intentRev,13);
  const list={groups:[],complete:true,pending:['h3']};
  await player.membership({...list,retentions:[{...e.retention,operationId:'other'}]});
  assert.ok(player.backup);
  await player.membership({...list,retentions:[e.retention]});
  assert.equal(player.backup,null);assert.equal(player.state.currentItemId,'a2');
  assert.deepEqual(sent.at(-1).p.retentionAck,e.retention);
});
