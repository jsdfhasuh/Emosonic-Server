/* HTMLMediaElement adapter. The queue and EOF path do not depend on /emo. */
(() => {
  'use strict';
  const v = typeof module !== 'undefined' ? require('./emo_v3.js') : window.EmoV3;
  const {pair,same,check,empty,validate,edit,continuation} = v;
  const basisMatches=(s,b)=>s && b && ['queueRev','intentRev','currentItemId'].every(k=>s[k]===b[k]);
  const copy = s => Object.fromEntries(Object.keys(empty()).map(k => [k,structuredClone(s[k])]));
  function moved(current,snapshot) {
    const s = copy(validate(snapshot));
    s.intentRev = current.intentRev + 1;
    s.queueRev = current.queueRev + Number(JSON.stringify([s.queue.map(i=>i.itemId),s.originalItemIds]) !==
      JSON.stringify([current.queue.map(i=>i.itemId),current.originalItemIds]));
    return s;
  }
  function matches(group,scope,member) {
    return group ? group.groupId === scope?.groupId && group.groupRev === scope.groupRev &&
      same(group.leader,scope.leader) && group.members.find(m => same(member,m))?.membershipId === scope.membershipId : !scope;
  }
  class Player {
    constructor(wire,audio,storage,key,meta,changed,notice) {
      Object.assign(this,{wire,audio,storage,key,meta,changed,notice});
      this.seq = this.run = this.selection = this.plan = 0;
      this.cache = new Map();
      this.plans = new Set();
      this.tail = Promise.resolve();
      this.state = empty();
      this.active = true;
      audio.addEventListener('ended',event => {
        const run = this.run;
        if (!this.active || !audio.ended || event.timeStamp < this.started || !this.loaded) return;
        this.serial(async () => {
          if (run !== this.run || !audio.ended || this.state.playbackStatus !== 'playing') return;
          await this.apply('playback.next',{},true);
        }).catch(notice);
      });
    }
    restore() {
      const stored = JSON.parse(this.storage.getItem(this.key) || 'null');
      if (!stored) return;
      this.state = validate(stored.saved);
      this.backup = stored.backup;
      this.exit = stored.exit;
      if (this.state.currentItemId) this.state.playbackStatus = 'paused';
    }
    write(saved = this.backup && !this.backup.operationId ? this.backup.personal : this.state,backup=this.backup) {
      try {
        const data = JSON.stringify({saved,backup,exit:this.exit});
        if (this.storage.getItem(this.key) === data) return 'equivalent';
        this.storage.setItem(this.key,data);
        check(this.storage.getItem(this.key) === data,'storage_failed');
        return 'written';
      } catch { throw new Error('storage_failed'); }
    }
    serial(fn) {
      const result = this.tail.then(() => { check(this.active);return fn(); });
      this.tail = result.catch(() => {});
      return result;
    }
    sample() {
      if (!this.loading && this.loaded === this.state.currentItemId && this.loaded && !this.audio.ended &&
          Number.isFinite(this.audio.currentTime)) this.state.positionMs = Math.round(this.audio.currentTime*1000);
      return this.state;
    }
    snapshot(progress=false,commandId) {
      const s = this.sample(), w = this.wire;
      const fields = ['queueRev','intentRev','currentItemId','playbackStatus','positionMs','playbackRate'];
      const report = {...pair(w.me),stateSeq:++this.seq,sampledAtServerMs:w.now(),
        ...(progress ? Object.fromEntries(fields.map(k=>[k,s[k]])) : copy(s))};
      if (!progress) {
        const g = this.group;
        Object.assign(report,{volume:Math.round(this.audio.volume*100),muted:this.audio.muted,
          syncGroupId:g?.groupId ?? null,syncRole:g ? same(g.leader,w.me) ? 'leader':'member' : null});
        if (g) {
          report.groupRev = g.groupRev;
          const member = g.members.find(m => same(m,w.me));
          if (member) report.membershipId = member.membershipId;
        }
        if (commandId) report.commandId = commandId;
        if (this.loaded && Number.isFinite(this.audio.duration) && this.audio.duration > 0)
          report.durationMs = Math.round(this.audio.duration*1000);
      }
      return report;
    }
    report(progress=false,commandId,retentionAck) {
      if (!this.wire.ready || !this.active || this.loading) return;
      const report = this.snapshot(progress,commandId);
      if (retentionAck) report.retentionAck = retentionAck;
      if (!progress && same(this.detached?.leader,this.wire.me))
        report.detachedFrom = v.scope(this.detached,this.wire.me).targetGroup;
      this.wire.request('device.state.report',report,'state').catch(e => {
        if (e.message !== 'offline') this.notice(e);
      });
    }
    async load(s,guard,autoplay,preload=false) {
      const audio = this.audio;
      this.resetRate();
      if (!s.currentItemId) {
        guard();audio.pause();audio.removeAttribute('src');audio.load();this.loaded=null;this.run++;
        return;
      }
      const item = s.queue[s.currentIndex];
      if (this.loaded !== s.currentItemId) {
        const track = await this.meta(item.songId);
        guard();
        check(track?.streamUrl,'prepare_failed');
        this.run++;
        audio.pause();
        this.loaded = null;
        await new Promise((resolve,reject) => {
          const done = () => finish(true), failed = () => finish(false);
          const timer = setTimeout(failed,preload ? 8000:15000);
          function finish(success) {
            clearTimeout(timer);
            audio.removeEventListener('loadedmetadata',done);
            audio.removeEventListener('error',failed);
            success ? resolve() : reject(new Error('prepare_failed'));
          }
          audio.addEventListener('loadedmetadata',done);
          audio.addEventListener('error',failed);
          audio.src = track.streamUrl;
          audio.load();
        });
        guard();
        this.loaded = s.currentItemId;
        this.started = performance.now();
        if (Number.isFinite(audio.duration) && audio.duration > 0) item.durationMs = Math.round(audio.duration*1000);
      }
      guard();
      if (Math.abs(audio.currentTime*1000-s.positionMs) > (preload ? 80:20) || audio.ended) {
        this.run++;this.started=performance.now();audio.currentTime=s.positionMs/1000;
      }
      audio.playbackRate=s.playbackRate;
      if (autoplay) {
        if (audio.paused) {guard();await audio.play();}
        check(!audio.paused && !audio.ended && !audio.error && this.loaded === s.currentItemId,'prepare_failed');
      } else if (!preload) audio.pause();
    }
    async apply(action,p,natural=false,guard=()=>check(this.active)) {
      guard();
      if (action === 'device.volume.set') {
        if (p.volume != null) this.audio.volume=p.volume/100;
        if (p.muted != null) this.audio.muted=p.muted;
        if (this.wire.ready) this.wire.request('device.volume.report',{...pair(this.wire.me),
          volume:Math.round(this.audio.volume*100),muted:this.audio.muted},'state').catch(this.notice);
        this.changed();return;
      }
      const prev = this.sample(), next = edit(prev,action,p,natural);
      let blocked = false;
      if (natural || prev.currentItemId !== next.currentItemId || ['playback.play','playback.pause',
          'playback.seek','queue.playItem'].includes(action)) {
        if (this.loaded || next.playbackStatus === 'playing') {
          this.loading = true;
          try {
            await this.load(next,guard,next.playbackStatus === 'playing');
            guard();
          } catch (e) {
            if (e.name !== 'NotAllowedError') throw e;
            next.playbackStatus = 'paused';blocked=true;
          } finally { this.loading = false; }
        }
      } else if (action === 'playback.setRate') this.audio.playbackRate=next.playbackRate;
      this.state=next;
      let saved=false;
      try {this.write();saved=true;} finally {
        if (!saved || !p.source || !p.commandId || same(this.detached?.leader,this.wire.me)) this.report(false,p.commandId);
        this.changed();
      }
      if (blocked && p.source) throw new Error('prepare_failed');
      return {blocked};
    }
    local(action,p) {
      if (action !== 'device.volume.set') {this.selection++;this.invalidate();}
      return this.serial(() => this.apply(action,p));
    }
    async handoff(p,received,guard) {
      const old = copy(this.sample()), previousGroup=this.group;
      const still = () => {
        guard();
        check(same(p.target,this.wire.me));
        check(this.state.intentRev === p.targetIntentRev && this.state.queueRev === p.targetQueueRev &&
          matches(this.group,p.targetGroup,this.wire.me));
      };
      let playing=false, result;
      try {
        still();
        check(!p.offerId,'forbidden');
        const source = p.snapshot;
        const durations = new Map();
        const deadline = () => {still();check(performance.now()-received <= 8000,'timeout');};
        const project = () => continuation(source,this.wire.now() == null ?
          performance.now()-received : this.wire.now()-source.sampledAtServerMs,id => durations.get(id));
        this.loading=true;
        for (let attempt=0;attempt<=source.queue.length;attempt++) {
          deadline();
          let next;
          try { next = project(); }
          catch (error) {
            const missing = source.queue.find(i => !i.durationMs && !durations.has(i.songId));
            if (!missing) throw error;
            durations.set(missing.songId,(await this.meta(missing.songId))?.durationMs);
            continue;
          }
          const item = next.queue[next.currentIndex];
          await this.load(next,deadline,false,true);
          const latest = project();
          if (latest.currentItemId !== item.itemId) continue;
          latest.playbackStatus='playing';
          await this.load(latest,deadline,true,true);
          playing=true;
          // Preserve actual local playback if the control connection dropped after play().
          check(this.active);
          this.state = moved(old,latest);
          this.loading=false;
          this.detached=previousGroup;
          this.group=null;
          this.plan++;
          if (this.backup) this.backup.operationId=p.handoffId;
          const saveResult=this.write(this.sample());
          result = {handoffId:p.handoffId,success:true,playing:true,saveResult,
            itemId:this.state.currentItemId,positionMs:this.state.positionMs,snapshot:this.snapshot()};
          break;
        }
        check(result,'prepare_failed');
      } catch (error) {
        if (!playing && this.active && this.state.intentRev === old.intentRev && this.loaded !== old.currentItemId) {
          try {await this.load(old,()=>check(this.active),old.playbackStatus === 'playing');}
          catch { old.playbackStatus=old.currentItemId?'paused':'idle'; }
          this.state=old;
        }
        result={handoffId:p.handoffId,success:false,playing,code:error.message==='storage_failed'?'storage_failed':'prepare_failed',
          saveResult:playing?'failed':'skipped'};
      } finally {this.loading=false;this.changed();}
      return ['handoff.complete',result];
    }
    async prepare(p,guard) {
      const old = copy(this.sample()), previous = this.backup;
      const identity={groupId:p.groupId,membershipId:p.membershipId};
      const backup={...identity,personal:previous?.personal || old};
      try {
        guard();
        this.write(backup.personal,backup);
        this.backup=backup;this.loading=true;
        const next=moved(old,p.snapshot);
        next.playbackStatus='paused';
        await this.load(next,guard,false);
        guard();
        this.state=next;
        return ['sync.ready',{...identity,success:true}];
      } catch {
        if (this.backup === backup) {
          this.backup=previous;
          this.write();
          if (this.active && old.intentRev === this.state.intentRev)
            await this.load(old,()=>check(this.active),old.playbackStatus==='playing');
        }
        return ['sync.ready',{...identity,success:false,code:'prepare_failed'}];
      } finally {this.loading=false;}
    }
    resetRate() {
      if (!this.rateTimer) return;
      clearTimeout(this.rateTimer);
      this.rateTimer=null;
      this.audio.playbackRate=this.state.playbackRate;
    }
    correct(error) {
      this.resetRate();
      if (Math.abs(error)<=50 || this.audio.paused || this.audio.ended) return;
      const delta=Math.sign(error)*(Math.abs(error)<=120 ? .02 : .04);
      this.audio.playbackRate=this.state.playbackRate+delta;
      this.rateTimer=setTimeout(()=>this.resetRate(),Math.min(4000,Math.abs(error/delta)));
      this.rateTimer.unref?.();
    }
    rememberPlan(id) {
      if (this.plans.size>=256) this.plans.delete(this.plans.values().next().value);
      this.plans.add(id);
    }
    invalidate() {
      this.plan++;
      this.pending=null;
      this.prediction=null;
      clearTimeout(this.scheduled);
      this.scheduled=null;
      this.resetRate();
    }
    cancel(p) {
      if (!p.planId || !matches(this.group,p,this.wire.me)) return;
      this.rememberPlan(p.planId);
      if (this.pending?.planId===p.planId) this.invalidate();
      else if (this.prediction?.planId===p.planId) this.prediction=null;
    }
    sync(p) {
      const g = this.group;
      if (!g || g.groupId!==p.groupId || g.groupRev!==p.groupRev || !same(g.leader,p.leader) ||
          this.backup?.membershipId !== p.membershipId || this.backup.operationId) return;
      let snapshot = p.snapshot;
      const previous=this.lastSync?.groupId===p.groupId && this.lastSync.membershipId===p.membershipId &&
        same(p.leader,this.lastSync.leader) ? this.lastSync.snapshot : null;
      if (p.planId) {
        if (this.plans.has(p.planId) || !basisMatches(previous,p.basis) || !snapshot.queue) return;
        this.rememberPlan(p.planId);
      } else if (previous && (previous.stateSeq>=snapshot.stateSeq || previous.intentRev>snapshot.intentRev)) return;
      // A preview is not a report. Ignore pre-deadline heartbeats which
      // arrive late, but accept the original baseline if the leader failed.
      if (!p.planId && this.prediction && basisMatches(snapshot,this.prediction.basis) &&
          snapshot.sampledAtServerMs<this.prediction.effectiveAtServerMs) return;
      if (!snapshot.queue) {
        const base=this.lastSync;
        if (!base || !same(base.leader,p.leader) || base.groupId!==p.groupId ||
            base.membershipId!==p.membershipId || base.snapshot.queueRev!==snapshot.queueRev ||
            base.snapshot.currentItemId!==snapshot.currentItemId || base.snapshot.intentRev!==snapshot.intentRev) return;
        p={...p,snapshot:{...base.snapshot,...snapshot}};
        snapshot=p.snapshot;
      }
      const key=[p.groupId,p.membershipId,p.leader.deviceSessionId,snapshot.intentRev,snapshot.queueRev,
        snapshot.currentItemId,snapshot.playbackStatus].join('/');
      if (!p.planId) {
        this.lastSync=p;
        this.prediction=null;
        if (this.scheduled && (this.pending?.planId ? basisMatches(snapshot,this.pending.basis) :
            this.pending?.key===key)) return;
      }
      this.pending={...p,key};
      const token=++this.plan, generation=this.wire.generation;
      const guard=()=>check(this.active && token===this.plan && generation===this.wire.generation &&
        this.group && matches(this.group,p,this.wire.me) && this.backup?.membershipId===p.membershipId &&
        !this.backup.operationId);
      const run=async () => {
        if (token!==this.plan || generation!==this.wire.generation) return;
        this.scheduled=null;
        this.pending=null;
        guard();
        if (p.planId && !basisMatches(this.lastSync?.snapshot,p.basis)) return;
        const s = p.planId ? snapshot : this.lastSync.snapshot;
        let next = moved(this.state,s);
        if (s.playbackStatus==='playing') {
          next.positionMs+=Math.max(0,Math.round(((this.wire.now() ?? s.sampledAtServerMs)-s.sampledAtServerMs)*s.playbackRate));
          const duration = s.durationMs || s.queue[s.currentIndex].durationMs;
          if (duration && next.positionMs >= duration) return;
        } else next.playbackStatus=s.currentItemId?'paused':'idle';
        if (this.syncKey===key && this.loaded===next.currentItemId &&
            this.state.playbackStatus===next.playbackStatus && this.state.playbackRate===next.playbackRate) {
          next.intentRev=this.state.intentRev;
          const error=next.positionMs-this.sample().positionMs;
          if (Math.abs(error)<=250) {
            if (next.playbackStatus==='playing') this.correct(error);
            return;
          }
        }
        this.loading=true;
        try {
          await this.load(next,guard,next.playbackStatus==='playing');
          guard();this.state=next;this.syncKey=key;
          if (p.planId) this.prediction=p;
        } finally {this.loading=false;}
        this.report();this.changed();
      };
      clearTimeout(this.scheduled);
      const delay=this.wire.now()==null?0:Math.max(0,p.effectiveAtServerMs-this.wire.now());
      this.scheduled=setTimeout(()=>this.serial(run).catch(this.notice),delay);
    }
    async membership(list) {
      if (!list.complete || !Array.isArray(list.pending) || !Array.isArray(list.retentions)) return;
      const me=this.wire.me, b=this.backup;
      const g=list.groups.find(group=>v.belongs(group,me));
      if (this.exit) {
        const member=g?.members.find(m=>same(m,me));
        if (member && member.membershipId===this.exit.membershipId && g.groupId===this.exit.groupId) {
          this.wire.request('sync.leave',{commandId:v.uuid(),target:v.group(g),member}).catch(this.notice);
          return;
        }
        this.exit=null;this.write();
      }
      if (this.detached && this.detached.groupId===g?.groupId && this.detached.groupRev===g.groupRev) return;
      this.detached=null;
      const previous=this.group;
      if (previous && (!g || previous.groupId!==g.groupId || previous.groupRev!==g.groupRev ||
          !same(previous.leader,g.leader))) this.invalidate();
      this.group=g;
      if (previous && !g) this.releasedGroup=previous;
      if (!previous && g && same(g.leader,me)) {this.state.intentRev++;this.report();}
      const keep=list.retentions.find(k=>k.clientId===me.clientId);
      if (keep && (!b || (keep.operationId===b.operationId && keep.groupId===b.groupId && keep.membershipId===b.membershipId))) {
        if (b) {this.write(this.state,null);this.backup=null;}
        this.report(false,null,keep);
      } else if (b && !list.pending.includes(b.operationId) && !list.pending.includes(b.membershipId)) {
        if (g?.members.some(m=>same(m,me) && m.membershipId===b.membershipId)) {
          if (b.operationId) {delete b.operationId;this.write();}
        } else if (!g) await this.restorePersonal();
      }
      this.changed();
    }
    async restorePersonal() {
      const personal=moved(this.state,this.backup.personal);
      this.invalidate();
      this.audio.pause();this.loaded=null;
      personal.playbackStatus=personal.currentItemId?'paused':'idle';
      this.write(personal,null);
      this.backup=null;this.group=null;this.state=personal;
      this.report();this.changed();
    }
    async command(action,p,received,gen,selection,token) {
      const me=this.wire.me;
      const guard=()=>check(this.active && gen===this.wire.generation && selection===this.selection);
      if (action==='handoff.play') return this.handoff(p,received,guard);
      if (action==='sync.prepare') return this.prepare(p,guard);
      if (action==='sync.promote') {
        const payload={operationId:p.operationId,groupId:p.groupId,membershipId:p.membershipId};
        try {
          guard();
          check(this.backup?.membershipId===p.membershipId && matches(this.group,p,me));
          check(this.state.currentItemId===p.snapshot.currentItemId &&
            this.state.playbackStatus===(p.snapshot.playbackStatus==='playing'?'playing':'paused'));
          this.backup.operationId=p.operationId;
          this.state.intentRev++;
          const saveResult=this.write(this.sample());
          return ['sync.promoted',{...payload,success:true,saveResult,snapshot:this.snapshot()}];
        } catch {return ['sync.promoted',{...payload,success:false,saveResult:'failed',code:'prepare_failed'}];}
      }
      const id={commandId:p.commandId,source:p.source};
      try {
        const valid=()=>{
          guard();
          if (p.planId) check(token===this.plan && basisMatches(this.state,p.basis),'superseded');
          if (action==='playback.pause' && p.offerId)
            check(!this.group && this.state.playbackStatus==='playing' &&
              ['queueRev','intentRev','currentItemId'].every(k=>p[k]===this.state[k]));
          if (action==='handoff.release') {
            check(same(p.target,me) && p.intentRev===this.state.intentRev && p.queueRev===this.state.queueRev);
            const g=this.group || (p.sourceGroup && this.releasedGroup);
            check(g ? same(g.leader,me) && g.groupId===p.sourceGroup?.groupId && g.groupRev===p.sourceGroup.groupRev : !p.sourceGroup);
          } else if (action==='device.volume.set') {
            check(same(p.target,me) && (!p.targetGroup || matches(this.group,p.targetGroup,me)));
          } else if (p.target.kind==='group') {
            check(this.group && same(this.group.leader,me) && this.group.groupId===p.target.groupId &&
              this.group.groupRev===p.target.groupRev);
          } else check(!this.group && same(p.target,me));
        };
        valid();
        if (action==='handoff.release') {
          await this.apply('queue.clear',{mode:'all',queueRev:p.queueRev},false,valid);
        } else await this.apply(action,p,false,valid);
        return ['command.result',{...id,success:true,snapshot:this.snapshot(false,p.commandId)}];
      } catch (e) {
        const code=['target_changed','item_missing','storage_failed','too_large','bad_request','superseded'].includes(e.message)?e.message:'prepare_failed';
        return ['command.result',{...id,success:false,code}];
      }
    }
    async dispatch(action,p,received,gen,selection) {
      // Do not hold the playback queue while waiting for a group deadline.
      let token;
      if (p.planId && !this.plans.has(p.planId) && this.group && same(this.group.leader,this.wire.me) &&
          this.group.groupId===p.target?.groupId && this.group.groupRev===p.target.groupRev) {
        this.rememberPlan(p.planId);
        token=++this.plan;
        this.pending=p;
        const now=this.wire.now();
        if (now!=null && now<p.effectiveAtServerMs)
          await new Promise(resolve=>setTimeout(resolve,p.effectiveAtServerMs-now));
      }
      return this.serial(()=>this.command(action,p,received,gen,selection,token));
    }
    event({action,payload:p,type}) {
      if (action==='device.state.request') return this.report();
      if (action==='sync.plan.cancel') return this.cancel(p);
      if (action==='sync.state.push') return this.serial(()=>this.sync(p)).catch(this.notice);
      if (type!=='command') return;
      const w=this.wire,gen=w.generation;
      const key=JSON.stringify([gen,action,p.source?.clientId,p.source?.deviceSessionId,p.handoffId||p.operationId||p.membershipId||p.commandId]);
      if (!this.cache.has(key)) {
        const received=performance.now(), selection=this.selection;
        this.cache.set(key,this.dispatch(action,p,received,gen,selection));
        setTimeout(()=>this.cache.delete(key),120000).unref?.();
      }
      this.cache.get(key).then(async ([name,payload])=>{
        if (gen!==w.generation || !w.ready) return;
        try {await w.request(name,payload,'event');}
        finally {if (gen===w.generation && name==='handoff.complete') this.report();}
      }).catch(this.notice);
    }
  }
  if (typeof module !== 'undefined') module.exports={Player,moved,matches};
  else window.EmoV3.Player=Player;
})();
