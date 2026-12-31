"""One mpv executor, one local queue. Socket.IO is an optional reporting/control channel."""
import asyncio
from collections import deque
from copy import deepcopy
import logging
from pathlib import Path
import tempfile
import time
import uuid
import wave

from .announcement import prepare_wave
from .errors import PlaybackError
from .mpv import MpvError
from .protocol import ProtocolError
from .queue_v3 import QueueFile, adopt, continuation, edit, empty, require
from .volume import SpeakerVolume

logger = logging.getLogger(__name__)


def pair(d: dict) -> dict:
    return dict(clientId=d['clientId'], deviceSessionId=d['deviceSessionId'])


def member(g, me):
    return next((m for m in (g or {}).get('members', []) if pair(m) == me), None)


def group_target(g: dict) -> dict:
    return dict(kind='group', groupId=g['groupId'], groupRev=g['groupRev'])


def same_basis(state, basis):
    return state and basis and all(state[k] == basis.get(k) for k in ('queueRev', 'intentRev', 'currentItemId'))


def scope(g, me):
    if not g:
        return None
    role = member(g, me)
    return dict(groupId=g['groupId'], groupRev=g['groupRev'], leader=pair(g['leader']),
                **({'membershipId': role['membershipId']} if role else {}))


class Player:
    @staticmethod
    def session(directory, server, user, client) -> str:
        return QueueFile(directory, server, user, client).read().get('deviceSessionId') or 'instance-'+uuid.uuid4().hex

    def __init__(self, wire, engine, media, state_dir=None):
        self.wire, self.engine, self.media = wire, engine, media
        self.me = wire.identity
        self.volume = SpeakerVolume(state_dir)
        self.storage = QueueFile(state_dir, wire.server_url, wire.username, wire.client_id)
        saved = self.storage.read()
        self.state = saved.get('saved', empty())
        if self.state['currentItemId']:
            self.state['playbackStatus'] = 'paused'
        self.backup, self.exit = saved.get('backup'), saved.get('exit')
        self.group = self.released = self.detached = self.run_id = self.loaded = None
        self.revision = -1
        self.lock = asyncio.Lock()
        self.tasks = set()
        self.cache = {}
        self.needs_engine_restart = False
        self.seq = self.selection = self.plan = 0
        self.scheduled = self.last_sync = self.announcement = None
        self.pending = self.applied = self.prediction = self.rate_timer = None
        self.plan_ids = deque(maxlen=256)
        self.actual_volume = self.muted = None
        self._track = {}

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.warning('speaker operation failed (%s)', type(task.exception()).__name__)

    async def start_engine(self, initial_volume):
        async with self.lock:
            await self.engine.start()
            await self.engine.set_volume(initial_volume if self.volume.value is None else self.volume.value)
            await self.sample()

    async def start(self):
        self._spawn(self._engine_events())
        self._spawn(self._progress())

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        try:
            await self.sample()
            self.save()
        finally:
            await self.engine.close()

    def save(self) -> str:
        saved = self.backup['personal'] if self.backup and not self.backup.get('operationId') else self.state
        return self.storage.write(self.wire.device_session_id, saved, self.backup, self.exit)

    async def reconcile(self):
        self.revision = -1
        self.report()
        generation = self.wire.generation
        view = await self.wire.request('device.list', {}, 'state')
        async with self.lock:
            if generation == self.wire.generation:
                await self.membership(view)

    async def disconnected(self):
        self.revision = -1
        self.plan += 1
        self.pending = self.prediction = None
        async with self.lock:
            await self._reset_rate()

    async def sample(self) -> dict:
        if self.announcement:
            return self.announcement['sample']
        actual = await self.engine.snapshot()
        if self.run_id and actual.get('run_id') == self.run_id:
            if actual.get('position_ms') is not None:
                self.state['positionMs'] = max(0, round(actual['position_ms']))
            if actual.get('duration_ms') and self.state['currentIndex'] >= 0:
                self.state['queue'][self.state['currentIndex']]['durationMs'] = round(actual['duration_ms'])
        if actual.get('volume') is not None:
            self.actual_volume = round(actual['volume'])
        self.muted = actual.get('muted')
        return actual

    def snapshot(self, progress=False, command_id=None) -> dict:
        self.seq += 1
        s = self.state
        data = dict(self.me, stateSeq=self.seq, sampledAtServerMs=self.wire.server_time_ms() or 0)
        if progress:
            data.update({k: s[k] for k in ('queueRev', 'intentRev', 'currentItemId', 'playbackStatus',
                                            'positionMs', 'playbackRate')})
            return data
        data.update(deepcopy(s))
        if self.actual_volume is not None:
            data['volume'] = self.actual_volume
        if self.muted is not None:
            data['muted'] = self.muted
        data.update(syncGroupId=None, syncRole=None)
        if self.group:
            m = member(self.group, self.me)
            data.update(syncGroupId=self.group['groupId'], groupRev=self.group['groupRev'],
                        syncRole='member' if m else 'leader')
            if m:
                data['membershipId'] = m['membershipId']
        if command_id:
            data['commandId'] = command_id
        return data

    def _send(self, action, payload, kind='event'):
        if not self.wire.ready:
            return
        generation = self.wire.generation

        async def send():
            for attempt in range(2):
                if generation != self.wire.generation or not self.wire.ready:
                    return
                try:
                    await self.wire.request(action, payload, kind)
                    return
                except ProtocolError as exc:
                    if str(exc) != 'timeout' or attempt or action not in ('handoff.complete', 'sync.promoted'):
                        logger.info('speaker %s feedback not confirmed (%s)', action, exc)
                        return
        self._spawn(send())

    def report(self, progress=False, command_id=None, retention=None):
        if not self.wire.ready:
            return
        data = self.snapshot(progress, command_id)
        if retention:
            data['retentionAck'] = retention
        if self.detached and self.detached['leader'] == self.me and not progress:
            data['detachedFrom'] = scope(self.detached, self.me)
        self._send('device.state.report', data, 'state')

    async def _progress(self):
        count = 0
        while True:
            await asyncio.sleep(1)
            try:
                async with self.lock:
                    if self.state['playbackStatus'] != 'playing' or self.announcement:
                        continue
                    await self.sample()
                    self.report(True)
                    count += 1
                    if count % 15 == 0 and not self.backup:
                        self.save()
            except (MpvError, PlaybackError) as exc:
                logger.warning('speaker progress unavailable (%s)', type(exc).__name__)

    async def _engine_events(self):
        while True:
            event = await self.engine.events.get()
            async with self.lock:
                if event.process_generation != self.engine.process_generation:
                    continue
                if self.announcement and self.announcement['id'] == event.run_id:
                    done = self.announcement['done']
                    if not done.done():
                        done.set_result(event.kind)
                    continue
                if event.kind == 'disconnected':
                    self.needs_engine_restart = True
                if not self.run_id or event.run_id != self.run_id:
                    continue
                self.loaded = self.run_id = None
                try:
                    if event.kind == 'eof' and self.state['playbackStatus'] == 'playing':
                        await self.apply('playback.next', {}, natural=True)
                        continue
                except (PlaybackError, MpvError, ValueError):
                    logger.warning('speaker could not advance')
                self.state['playbackStatus'] = 'stopped'
                self.report()

    async def _load(self, state, guard, *, prepare=False, seek=False):
        guard()
        await self._reset_rate()
        item_id = state['currentItemId']
        if not item_id:
            if self.run_id:
                await self.engine.stop()
            self.loaded = self.run_id = None
            return
        if self.loaded != item_id or not self.run_id:
            song_id = state['queue'][state['currentIndex']]['songId']
            run = uuid.uuid4().hex
            self.loaded = self.run_id = None
            await self.engine.load(self.media.stream_url(song_id), run, state['positionMs'])
            self.loaded, self.run_id = item_id, run
        elif seek:
            await self.engine.seek(state['positionMs'])
        guard()
        await self.engine.set_speed(state['playbackRate'])
        if prepare:
            return
        guard()
        sample = await self.engine.snapshot()
        guard()
        if state['playbackStatus'] == 'playing':
            if sample.get('paused') is not False:
                await self.engine.play()
        elif not sample.get('paused'):
            await self.engine.pause()

    async def _interrupt(self):
        if self.announcement:
            speech, self.announcement = self.announcement, None
            if not speech['done'].done():
                speech['done'].set_result('interrupted')
            await self.engine.stop()
            if speech['sample'].get('volume') is not None:
                await self.engine.set_volume(speech['sample']['volume'])

    async def apply(self, action, p, guard=lambda: None, *, natural=False):
        guard()
        if action == 'device.volume.set':
            if 'volume' in p:
                require(type(p['volume']) is int and 0 <= p['volume'] <= 100, 'bad_request')
                await self.engine.set_volume(p['volume'])
                self.volume.remember(p['volume'])
            if 'muted' in p:
                await self.engine.set_mute(p['muted'])
            await self.sample()
            if self.actual_volume is not None:
                self._send('device.volume.report', dict(self.me, volume=self.actual_volume,
                    **({'muted': self.muted} if self.muted is not None else {})), 'state')
            return
        await self._interrupt()
        if not natural:
            await self.sample()
        guard()
        old = self.state
        next_state = edit(old, action, p, natural)
        if (natural or old['currentItemId'] != next_state['currentItemId']
                or action in ('queue.playItem', 'playback.play', 'playback.pause', 'playback.seek')):
            if self.run_id or next_state['playbackStatus'] == 'playing':
                await self._load(next_state, guard, seek=action in ('queue.playItem', 'playback.seek'))
        elif action == 'playback.setRate' and self.run_id:
            await self.engine.set_speed(next_state['playbackRate'])
        self.state = next_state
        needs_report = True
        try:
            result = self.save()
            if action == 'queue.clear' and p['mode'] == 'all':
                require(result in ('written', 'equivalent'), 'storage_failed')
            # Successful remote commands already return the full snapshot.
            # Local actions and detached leaders still need separate evidence.
            needs_report = not p.get('commandId') or (self.detached and self.detached['leader'] == self.me)
        finally:
            if needs_report:
                self.report(command_id=p.get('commandId'))

    async def _project(self, source, received):
        for _ in range(len(source['queue'])+1):
            now = self.wire.server_time_ms()
            elapsed = now-source['sampledAtServerMs'] if now is not None else (time.monotonic()-received)*1000
            try:
                return continuation(source, elapsed)
            except PlaybackError as exc:
                if str(exc) != 'duration_missing':
                    raise
                duration = source.get('durationMs')
                if duration:
                    source['queue'][source['currentIndex']]['durationMs'] = duration
                missing = next((item for item in source['queue'][source['currentIndex']:]+source['queue'][:source['currentIndex']]
                                if not item.get('durationMs')), None)
                require(missing, 'prepare_failed')
                song = (await self.media.get('getSong', id=missing['songId']))['song']
                require(song.get('id') == missing['songId'] and song.get('duration'), 'prepare_failed')
                missing['durationMs'] = round(song['duration']*1000)
        raise PlaybackError('prepare_failed')

    async def _handoff(self, p, received, guard):
        playing = False
        old = deepcopy(self.state)
        ident = dict(handoffId=p['handoffId'])

        def valid():
            guard()
            require(pair(p['target']) == self.me and p.get('targetGroup') == scope(self.group, self.me)
                    and (self.state['queueRev'], self.state['intentRev']) ==
                    (p['targetQueueRev'], p['targetIntentRev']) and not p.get('offerId'))
            require(time.monotonic()-received <= 8, 'timeout')

        try:
            valid()
            await self._interrupt()
            await self.sample()
            old = deepcopy(self.state)
            source = deepcopy(p['snapshot'])
            for _ in range(len(source['queue'])+1):
                next_state = await self._project(source, received)
                valid()
                await self._load(next_state, valid, prepare=True)
                actual = await self.engine.snapshot()
                latest = await self._project(source, received)
                if self.loaded != latest['currentItemId']:
                    continue
                latest['playbackStatus'] = 'playing'
                seek = abs((actual.get('position_ms') or 0)-latest['positionMs']) > 150
                await self._load(latest, valid, seek=seek)
                playing = True
                actual = await self.engine.snapshot()
                require(actual.get('run_id') == self.run_id and actual.get('paused') is False
                        and not actual.get('buffering') and actual.get('position_ms') is not None,
                        'prepare_failed')
                # A disconnect after mpv started must not discard local playback.
                latest['positionMs'] = round(actual['position_ms'])
                self.state = adopt(old, latest)
                self.detached, self.group = self.group, None
                self.plan += 1
                if self.backup:
                    self.backup['operationId'] = p['handoffId']
                saved = self.save()
                require(saved in ('written', 'equivalent'), 'storage_failed')
                return dict(ident, success=True, playing=True, saveResult=saved,
                            itemId=self.state['currentItemId'], positionMs=self.state['positionMs'],
                            snapshot=self.snapshot())
            raise PlaybackError('prepare_failed')
        except (RuntimeError, ValueError, KeyError, TimeoutError) as exc:
            if not playing and self.loaded != old['currentItemId'] and self.state['intentRev'] == old['intentRev']:
                try:
                    await self.engine.start()
                    await self._load(old, lambda: None)
                except MpvError:
                    self.needs_engine_restart = True
            return dict(ident, success=False, playing=playing,
                        saveResult='failed' if playing else 'skipped',
                        code='storage_failed' if str(exc) == 'storage_failed' else 'prepare_failed')

    async def _prepare(self, p, guard):
        identity = dict(groupId=p['groupId'], membershipId=p['membershipId'])
        original = self.backup
        try:
            guard()
            await self.sample()
            self.backup = dict(identity, personal=original['personal'] if original else deepcopy(self.state))
            require(self.save() != 'skipped', 'storage_failed')
            next_state = adopt(self.state, p['snapshot'])
            next_state['playbackStatus'] = 'paused'
            await self._load(next_state, guard, seek=True)
            guard()
            self.state = next_state
            return dict(identity, success=True)
        except (RuntimeError, ValueError, KeyError):
            self.backup = original
            try:
                self.save()
            except PlaybackError:
                logger.warning('could not persist the previous personal queue')
            if self.loaded != self.state['currentItemId']:
                try:
                    await self.engine.start()
                    await self._load(self.state, lambda: None)
                except MpvError:
                    self.needs_engine_restart = True
            return dict(identity, success=False, code='prepare_failed')

    async def _restore(self):
        personal = adopt(self.state, self.backup['personal'])
        personal['playbackStatus'] = 'paused' if personal['currentItemId'] else 'idle'
        self.plan += 1
        await self.engine.stop()
        self.run_id = self.loaded = None
        self.storage.write(self.wire.device_session_id, personal, None, self.exit)
        self.state, self.backup, self.group = personal, None, None
        self.report()

    async def membership(self, view):
        if (not view.get('complete') or 'pending' not in view or 'retentions' not in view
                or view['revision'] < self.revision):
            return
        self.revision = view['revision']
        g = next((g for g in view['groups'] if g['leader'] == self.me or member(g, self.me)), None)
        m = member(g, self.me)
        if self.exit:
            if m and self.exit['membershipId'] == m['membershipId'] and self.exit['groupId'] == g['groupId']:
                self._send('sync.leave', dict(commandId=uuid.uuid4().hex, target=group_target(g), member=m), 'command')
                return
            self.exit = None
            self.save()
        if g and self.detached and group_target(g) == group_target(self.detached):
            return
        self.detached = None
        previous, self.group = self.group, g
        if previous != g:
            self.plan += 1
            self.pending = self.applied = self.prediction = None
            await self._reset_rate()
        if previous and not g:
            self.released = previous
        if not previous and g and not m:
            self.state['intentRev'] += 1
        keep = next((k for k in view['retentions'] if k['clientId'] == self.me['clientId']), None)
        b = self.backup
        if keep and (not b or all(b.get(k) == keep[k] for k in ('groupId', 'membershipId', 'operationId'))):
            if b:
                self.storage.write(self.wire.device_session_id, self.state, None, self.exit)
                self.backup = None
            self.report(retention=keep)
        elif b and not {b.get('operationId'), b['membershipId']}.intersection(view['pending']):
            if m and m['membershipId'] == b['membershipId']:
                if b.pop('operationId', None):
                    self.save()
            elif not g:
                await self._restore()
        if previous != self.group:
            self.report()

    async def _reset_rate(self):
        if self.rate_timer:
            self.rate_timer.cancel()
            self.rate_timer = None
            if self.run_id and not self.announcement:
                await self.engine.set_speed(self.state['playbackRate'])

    async def _correct(self, error):
        await self._reset_rate()
        if abs(error) <= 50 or not self.run_id or self.announcement:
            return
        delta = (0.02 if abs(error) <= 120 else 0.04) * (1 if error > 0 else -1)
        await self.engine.set_speed(self.state['playbackRate'] + delta)
        run_id = self.run_id

        async def restore():
            await asyncio.sleep(min(4, abs(error/delta)/1000))
            async with self.lock:
                if self.rate_timer is asyncio.current_task():
                    self.rate_timer = None
                    if run_id == self.run_id and not self.announcement:
                        await self.engine.set_speed(self.state['playbackRate'])
        self.rate_timer = self._spawn(restore())

    def _cancel(self, p):
        if not self.group or not p.get('planId'):
            return
        if any(p.get(k) != v for k, v in scope(self.group, self.me).items()):
            return
        self.plan_ids.append(p['planId'])
        if self.pending and self.pending.get('planId') == p['planId']:
            self.plan += 1
            self.pending = None
        if self.prediction and self.prediction['planId'] == p['planId']:
            self.prediction = None

    async def _wait_for_sync(self, effective_at_ms):
        now = self.wire.server_time_ms()
        if now is None or effective_at_ms <= now:
            return
        # asyncio can wake a timer one clock tick early. Keep the original
        # deadline so a new clock sample cannot postpone an existing plan.
        deadline = time.monotonic() + (effective_at_ms - now) / 1000
        while (remaining := deadline - time.monotonic()) > 0:
            await asyncio.sleep(remaining)

    def _sync(self, p):
        if (not self.backup or self.backup.get('operationId') or not self.group or
                self.backup['membershipId'] != p['membershipId'] or
                any(self.group[k] != p[k] for k in ('groupId', 'groupRev', 'leader'))):
            return
        s = p['snapshot']
        previous = self.last_sync
        key = tuple(p[k] for k in ('groupId', 'membershipId', 'leader'))
        prior = previous[1] if previous and previous[0] == key else None
        if p.get('planId'):
            if (p['planId'] in self.plan_ids or not same_basis(prior, p.get('basis')) or 'queue' not in s):
                return
            self.plan_ids.append(p['planId'])
        elif prior and (prior['stateSeq'] >= s['stateSeq'] or prior['intentRev'] > s['intentRev']):
            return
        elif (self.prediction and same_basis(s, self.prediction['basis'])
              and s['sampledAtServerMs'] < self.prediction['effectiveAtServerMs']):
            return
        if 'queue' not in s:
            if not previous or previous[0] != key or any(
                    previous[1][field] != s[field] for field in ('queueRev', 'intentRev', 'currentItemId')):
                return
            s = {**previous[1], **s}
        baseline = (s['intentRev'], s['queueRev'], s['currentItemId'], s['playbackStatus'])
        if not p.get('planId'):
            self.last_sync = (key, s, baseline)
            self.prediction = None
            if self.pending and self.scheduled and not self.scheduled.done() and (
                    same_basis(s, self.pending['basis']) if self.pending.get('planId')
                    else self.pending.get('baseline') == baseline):
                return
        self.pending = dict(p, baseline=baseline)
        self.plan += 1
        plan, generation = self.plan, self.wire.generation

        def valid():
            require(self.plan == plan and generation == self.wire.generation and self.backup
                    and not self.backup.get('operationId') and self.group and
                    all(self.group[k] == p[k] for k in ('groupId', 'groupRev', 'leader'))
                    and self.backup['membershipId'] == p['membershipId'])

        async def run():
            await self._wait_for_sync(p['effectiveAtServerMs'])
            async with self.lock:
                if self.plan != plan or generation != self.wire.generation:
                    return
                self.pending = None
                valid()
                if p.get('planId') and not same_basis(self.last_sync[1], p['basis']):
                    return
                snapshot = s if p.get('planId') else self.last_sync[1]
                await self.sample()
                state = adopt(self.state, snapshot)
                if state['playbackStatus'] == 'playing':
                    now = self.wire.server_time_ms()
                    if now is not None:
                        state['positionMs'] += max(0, round((now-snapshot['sampledAtServerMs'])*state['playbackRate']))
                    duration = snapshot.get('durationMs') or state['queue'][state['currentIndex']].get('durationMs')
                    if duration and state['positionMs'] >= duration:
                        return
                else:
                    state['playbackStatus'] = 'paused' if state['currentItemId'] else 'idle'
                error = state['positionMs']-self.state['positionMs']
                if (self.applied == (key, baseline) and self.loaded == state['currentItemId'] and
                        self.state['playbackStatus'] == state['playbackStatus'] and
                        self.state['playbackRate'] == state['playbackRate']):
                    state['intentRev'] = self.state['intentRev']
                    if abs(error) <= 250:
                        if state['playbackStatus'] == 'playing':
                            await self._correct(error)
                        return
                await self._load(state, valid, seek=abs(error) > 50)
                valid()
                self.state = state
                self.applied = (key, baseline)
                if p.get('planId'):
                    self.prediction = p
                self.report()
        self.scheduled = self._spawn(run())

    async def on_event(self, message):
        action, p, gen = message['action'], message['payload'], self.wire.generation
        if action == 'sync.plan.cancel':
            self._cancel(p)
            return
        if action in ('device.list.changed', 'device.state.request', 'sync.state.push'):
            async def update():
                async with self.lock:
                    if gen == self.wire.generation:
                        if action == 'device.list.changed':
                            await self.membership(p)
                        elif action == 'sync.state.push':
                            self._sync(p)
                        else:
                            await self.sample()
                            self.report()
            self._spawn(update())
            return
        if message['type'] != 'command':
            return
        now, selection = time.monotonic(), self.selection
        source = p.get('source', {})
        key = (gen, action, source.get('clientId'), source.get('deviceSessionId'),
               p.get('handoffId') or p.get('operationId') or p.get('membershipId') or p.get('commandId'))
        self.cache = {k: entry for k, entry in self.cache.items() if now-entry[0] < 120}
        if key not in self.cache:
            self.cache[key] = (now, self._spawn(self._execute(action, p, gen, now, selection)))
        task = self.cache[key][1]

        async def answer():
            name, result = await task
            if gen == self.wire.generation:
                self._send(name, result)
                if name == 'handoff.complete':
                    self.report()
        self._spawn(answer())

    async def _execute(self, action, p, gen, received, selection):
        token = None
        if (p.get('planId') and p['planId'] not in self.plan_ids and self.group and
                self.group['leader'] == self.me and group_target(self.group) == p.get('target')):
            self.plan_ids.append(p['planId'])
            self.plan += 1
            token, self.pending = self.plan, p
            await self._wait_for_sync(p['effectiveAtServerMs'])

        def guard():
            require(gen == self.wire.generation and selection == self.selection)
            if p.get('planId'):
                require(self.plan == token and same_basis(self.state, p.get('basis')), 'superseded')

        async with self.lock:
            if action == 'handoff.play':
                return 'handoff.complete', await self._handoff(p, received, guard)
            if action == 'sync.prepare':
                return 'sync.ready', await self._prepare(p, guard)
            if action == 'sync.promote':
                result = {k: p[k] for k in ('operationId', 'membershipId', 'groupId')}
                try:
                    guard()
                    require(self.backup and self.group and self.backup['membershipId'] == p['membershipId']
                            and all(self.group[k] == p[k] for k in ('groupId', 'groupRev', 'leader'))
                            and self.state['currentItemId'] == p['snapshot']['currentItemId']
                            and self.state['playbackStatus'] ==
                            ('playing' if p['snapshot']['playbackStatus'] == 'playing' else 'paused'))
                    await self.sample()
                    guard()
                    self.backup['operationId'] = p['operationId']
                    self.state['intentRev'] += 1
                    result['saveResult'] = self.save()
                    require(result['saveResult'] != 'skipped')
                    result.update(success=True, snapshot=self.snapshot())
                except RuntimeError:
                    result.update(success=False, saveResult='failed', code='prepare_failed')
                return 'sync.promoted', result

            def valid():
                guard()
                target = p['target']
                if action == 'playback.pause' and 'offerId' in p:
                    require(not self.group and self.state['playbackStatus'] == 'playing'
                            and all(p[k] == self.state[k] for k in ('queueRev', 'intentRev', 'currentItemId')))
                if action == 'handoff.release':
                    group = self.group or (p.get('sourceGroup') and self.released)
                    require(pair(target) == self.me and
                            (not group and not p.get('sourceGroup') or group and group['leader'] == self.me and
                             all(group[k] == p['sourceGroup'][k] for k in ('groupId', 'groupRev'))) and
                            self.state['queueRev'] == p['queueRev'] and self.state['intentRev'] == p['intentRev'])
                elif action == 'device.volume.set':
                    require(pair(target) == self.me and ('targetGroup' not in p or
                            p['targetGroup'] == scope(self.group, self.me)))
                elif target['kind'] == 'group':
                    require(self.group and self.group['leader'] == self.me and group_target(self.group) == target)
                else:
                    require(not self.group and pair(target) == self.me)

            result = dict(commandId=p['commandId'], source=p['source'])
            try:
                valid()
                if action == 'handoff.release':
                    await self.apply('queue.clear', dict(queueRev=p['queueRev'], mode='all',
                                                         commandId=p['commandId']), valid)
                else:
                    await self.apply(action, p, valid)
                result.update(success=True, snapshot=self.snapshot(command_id=p['commandId']))
            except (RuntimeError, KeyError, ValueError, TypeError) as exc:
                code = str(exc) if isinstance(exc, PlaybackError) else 'prepare_failed'
                result.update(success=False, code=code)
            return 'command.result', result

    async def cli(self, action, params):
        if action == 'status':
            async with self.lock:
                actual = await self.sample()
                return dict(connected=self.wire.ready, state=deepcopy(self.state), group=self.group,
                            announcing=bool(self.announcement), audio=actual)
        if action == 'queue':
            return dict(songs=[i['songId'] for i in self.state['queue']], index=self.state['currentIndex'])
        if action == 'search':
            return await self.media.search(params['query'])
        if action == 'playlists':
            return await self.media.playlists()
        if action == 'sync-status':
            return self.group
        if action == 'sync-leave' and self.backup:
            async with self.lock:
                self.exit = {k: self.backup[k] for k in ('groupId', 'membershipId')}
                g = self.group
                await self._restore()
                if g:
                    self._send('sync.leave', dict(commandId=uuid.uuid4().hex, target=group_target(g),
                                                   member=member(g, self.me)), 'command')
            return {'accepted': True}
        if action in ('devices', 'handoff', 'sync-start', 'sync-join', 'sync-stop', 'sync-leave'):
            view = await self.wire.request('device.list', {}, 'state')
            devices = {d['clientId']: d for d in view['devices'] if 'player' in d['roles']}
            if action == 'devices':
                return list(devices.values())
            payload = {'commandId': uuid.uuid4().hex}
            if action == 'handoff':
                target = pair(devices[params['target']])
                group = next((g for g in view['groups'] if g['leader'] == target or member(g, target)), None)
                source = group_target(self.group) if self.group else dict(kind='device', **self.me)
                leader = self.group['leader'] if self.group else self.me
                state = devices[leader['clientId']]['state']
                payload.update(source=source, target=dict(kind='device', **target),
                               **{k: state[k] for k in ('queueRev', 'intentRev', 'currentItemId')})
                if group:
                    payload['targetGroup'] = scope(group, target)
                return await self.wire.request('handoff.start', payload)
            if action == 'sync-start':
                payload['leader'] = self.me
            else:
                require(self.group)
                payload['target'] = group_target(self.group)
            if action in ('sync-start', 'sync-join'):
                payload['members'] = [pair(devices[k]) for k in params['participants']]
            if action == 'sync-leave':
                payload['member'] = self.me
            return await self.wire.request(action.replace('-', '.'), payload)
        if action != 'volume':
            self.selection += 1
        selection = self.selection
        if action == 'play':
            if 'playlist' in params:
                songs = await self.media.playlist(params['playlist'])
            elif 'album' in params:
                songs = await self.media.album(params['album'])
            else:
                songs = [params['song']]
            command, payload = 'queue.playNow', dict(songIds=songs, startIndex=0)
        elif action == 'volume':
            value = float(params['value'])
            require(value.is_integer() and 0 <= value <= 100, 'bad_request')
            command, payload = 'device.volume.set', dict(volume=int(value))
        elif action == 'seek':
            value = str(params['seconds'])
            pos = float(value)*1000 + (self.state['positionMs'] if value.startswith(('+', '-')) else 0)
            command, payload = 'playback.seek', dict(currentItemId=self.state['currentItemId'], positionMs=max(0, round(pos)))
        elif action == 'stop':
            command, payload = 'queue.clear', dict(mode='all', queueRev=self.state['queueRev'])
        else:
            require(action in ('pause', 'resume', 'next', 'prev'), 'not_supported')
            command, payload = 'playback.'+('play' if action == 'resume' else action), {}
        if self.group and self.wire.ready and action != 'volume':
            return await self.wire.request(command, dict(payload, target=group_target(self.group), commandId=uuid.uuid4().hex))
        async with self.lock:
            require(selection == self.selection)
            if self.backup and not self.wire.ready and action != 'volume':
                self.exit = {k: self.backup[k] for k in ('groupId', 'membershipId')}
                await self._restore()
            await self.apply(command, payload)
        return {'accepted': True}

    async def ha_status(self):
        result = await self.cli('status', {})
        s = result['state']
        if s['currentItemId']:
            song = s['queue'][s['currentIndex']]['songId']
            if self._track.get('id') != song:
                try:
                    async with asyncio.timeout(2):
                        data = (await self.media.get('getSong', id=song))['song']
                        self._track = {k: data[k] for k in ('id', 'title', 'artist', 'album') if k in data}
                except (RuntimeError, TimeoutError):
                    logger.info('speaker metadata unavailable')
            if self._track.get('id') == song:
                result['track'] = self._track
        return result

    async def announce_file(self, directory, name, volume=None):
        require(volume is None or type(volume) in (float, int) and 0 <= volume <= 100, 'bad_request')
        with tempfile.TemporaryDirectory(prefix='announcement-') as folder:
            clip = Path(folder) / 'speech.wav'
            try:
                duration = await asyncio.to_thread(prepare_wave, directory, name, clip)
            except (OSError, ValueError, EOFError, wave.Error):
                raise PlaybackError('invalid announcement WAV') from None
            async with self.lock:
                require(not self.group and not self.announcement, 'busy')
                sample = await self.sample()
                speech = dict(id=uuid.uuid4().hex, sample=sample, done=asyncio.get_running_loop().create_future())
                self.announcement = speech
                self.run_id = self.loaded = None
            try:
                async with self.lock:
                    if self.announcement is speech:
                        await self.engine.load(str(clip), speech['id'])
                        if volume is not None:
                            await self.engine.set_volume(volume)
                        await self.engine.play()
                async with asyncio.timeout(duration + 5):
                    outcome = await asyncio.shield(speech['done'])
            finally:
                async with self.lock:
                    if self.announcement is speech:
                        await self._interrupt()
                        if self.state['currentItemId']:
                            await self._load(self.state, lambda: None)
            return {'completed': outcome == 'eof'}
