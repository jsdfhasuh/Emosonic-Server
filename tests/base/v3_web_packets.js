// Exercise the deployed browser wire and HTMLMediaElement adapter without a network or audio.
'use strict';
const v = require('../../supysonic/static/js/emo_v3.js');
const {Player} = require('../../supysonic/static/js/emo_v3_player.js');
global.crypto ??= require('node:crypto').webcrypto;
const input = JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const sent = [];
global.location = {origin:'http://localhost'};
global.io = () => ({connected:true,on(){},emit(name,msg) {sent.push(msg);}});
const profile = {clientId:'web',deviceSessionId:'w1',roles:['player','controller'],
  deviceName:'Browser',capabilities:v.capabilities(true)};
const wire = new v.Wire({},profile,()=>{},()=>{});
wire.wait = async () => {};
wire.ready = true;
wire.offset = Date.now() - performance.now();
const audio = {volume:0.25,muted:false,paused:true,duration:180,currentTime:0,
  listeners:{},addEventListener(name,fn){this.listeners[name]=fn;},
  removeEventListener(name){delete this.listeners[name];},pause(){this.paused=true;},
  load(){this.listeners.loadedmetadata?.();},removeAttribute(){},async play(){this.paused=false;}};
const storage = {getItem(){return this.data;},setItem(key,value){this.data=value;}};
const player = new Player(wire,audio,storage,'browser',async ()=>({streamUrl:'fixture:audio',durationMs:180000}),
  ()=>{},err=>{throw err;});

(async () => {
  if (!input.registered) {
    await wire.request('device.register',{...profile,protocolVersion:v.version});
    await player.local('queue.playNow',{songIds:['A','B','A'],startIndex:2});
    await wire.request('device.list',{},'state');
  } else {
    v.registration(input.registered,profile);
    player.state=input.state;
    player.seq=input.seq;
    if (input.command) {
      const m = input.command;
      const [action,payload] = await player.command(m.action,m.payload,performance.now(),
        wire.generation,player.selection);
      await wire.request(action,payload,'event');
    } else {
      await wire.request('handoff.start',{commandId:'push',source:v.device(profile),
        target:v.device(input.speaker),currentItemId:player.state.currentItemId,
        queueRev:player.state.queueRev,intentRev:player.state.intentRev});
    }
  }
  process.stdout.write(JSON.stringify({sent,state:player.state,seq:player.seq}));
})().catch(error=>{console.error(error.message);process.exitCode=1;});
