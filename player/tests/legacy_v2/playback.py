# Historical 2.12 test fixture. Never loaded by the daemon.
"""Single authority executor shared by App controls and the local CLI.

Canonical messages are observed outside the execution lock so acknowledgements
can settle an in-flight operation. Audio executions remain strictly serialized.
"""
import asyncio
import copy
from dataclasses import dataclass
import logging
import math
from pathlib import Path
import tempfile
import time
import uuid
import wave

from emosonic_player.announcement import prepare_wave
from .broadcast import Broadcast
from emosonic_player.errors import PlaybackError
from .follow import Follow
from .handoff import Handoff
from emosonic_player.mpv import MpvError
from .protocol import ProtocolError, RateLimitedError
from emosonic_player.volume import SpeakerVolume


logger = logging.getLogger(__name__)


@dataclass
class Announcement:
    run_id: str
    finished: asyncio.Future
    music_sample: dict
    volume_override: bool = False


class Player:
    def __init__(self, wire, engine, media, state_dir=None):
        self.wire, self.engine, self.media = wire, engine, media
        self.context = None
        self.executed = None
        self.applied = 0
        self.sequence = 0
        self.volume_sequence = 0
        self._volume_retry_at = None
        self.volume = SpeakerVolume(state_dir)
        self.run_id = None
        self.lock = asyncio.Lock()
        self.commands = asyncio.Queue(maxsize=128)
        self.invalidated = set()
        # Only our retired authority contexts, for the lifetime of this socket.
        self._closed_contexts = set()
        self._standby_generation = None
        self._accept_contexts = True
        self.error = None
        self._tasks = []
        self.last_sample = None
        self.last_sample_time = None
        self.needs_engine_restart = False
        self.announcement = None
        self._announcement_request = None
        self._track_id = None
        self._track_info = None
        self._track_retry_at = 0
        self.follow = Follow(self, state_dir)
        self.broadcast = Broadcast(self, state_dir)
        self.handoff = Handoff(self, state_dir)

    @property
    def _other_audio(self):
        """A synchronized role currently owns mpv instead of our ordinary queue."""
        return self.follow.active or self.broadcast.blocks_core or self.handoff.busy

    async def start(self):
        self._tasks = [asyncio.create_task(self._commands()), asyncio.create_task(self._engine_events()),
                       asyncio.create_task(self._progress())]

    async def start_engine(self, initial_volume: float) -> None:
        async with self.lock:
            await self.engine.start()
            volume = self.volume.value
            await self.engine.set_volume(initial_volume if volume is None else volume)

    async def close(self):
        self._accept_contexts = False
        self._standby_generation = None
        self._interrupt_announcement()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.handoff.reset()
        await self.follow.close()
        await self.broadcast.disconnected()
        await self.engine.close()

    async def _safe_stop(self, *, require_confirmation=False):
        announcement = self._interrupt_announcement()
        try:
            await self.engine.stop()
            if announcement and announcement.volume_override:
                await self.engine.set_volume(announcement.music_sample['volume'])
        except Exception:
            # close() terminates the owned process even after IPC loss.
            await self.engine.close()
            self.needs_engine_restart = True
            if require_confirmation:
                raise

    def _interrupt_announcement(self):
        if self._announcement_request:
            self._announcement_request.set()
        announcement, self.announcement = self.announcement, None
        if announcement and not announcement.finished.done():
            announcement.finished.set_result('interrupted')
        return announcement

    @staticmethod
    def _music_cursor(context):
        return tuple((context or {}).get(k) for k in
                     ('playbackContextId', 'epoch', 'queueRevision', 'controlVersion'))

    async def _music_sample(self):
        if self.announcement:
            return dict(self.announcement.music_sample)
        return await self.engine.snapshot()

    async def announce_file(self, directory, name, volume=None):
        if volume is not None and (type(volume) not in (int, float)
                                   or not math.isfinite(volume) or not 0 <= volume <= 100):
            raise PlaybackError('announcement volume outside 0..100')
        if self._announcement_request or self.announcement:
            raise PlaybackError('announcement already in progress')
        interrupted = asyncio.Event()
        self._announcement_request = interrupted
        try:
            with tempfile.TemporaryDirectory(prefix='announcement-') as folder:
                clip = Path(folder) / 'speech.wav'
                try:
                    duration = await asyncio.to_thread(prepare_wave, directory, name, clip)
                except (OSError, ValueError, EOFError, wave.Error):
                    raise PlaybackError('invalid announcement WAV') from None
                return await self.announce(str(clip), duration, interrupted, volume=volume)
        finally:
            self._announcement_request = None

    async def announce(self, filename, duration, interrupted=None, *, volume=None):
        async with self.lock:
            if interrupted and interrupted.is_set():
                return {'completed': False, 'reason': 'interrupted'}
            if self.announcement:
                raise PlaybackError('announcement already in progress')
            if self._other_audio or self.broadcast.occupied or self.handoff.source:
                raise PlaybackError('synchronized playback in progress')
            if not self.wire.ready:
                raise PlaybackError('server not connected')
            sample = await self.engine.snapshot()
            music_loaded = self.run_id is not None
            if music_loaded:
                if (sample['run_id'] != self.run_id or sample['position_ms'] is None
                        or not self.executed or self._music_cursor(self.executed) != self._music_cursor(self.context)):
                    raise PlaybackError('music state is changing')
                self.executed['positionMs'] = round(sample['position_ms'])
            cursor = self._music_cursor(self.context)
            generation = self.wire.generation
            speech = Announcement(uuid.uuid4().hex, asyncio.get_running_loop().create_future(),
                                  sample, volume is not None)
            self.announcement = speech
            self.run_id = None
        outcome = 'failed'
        try:
            async with self.lock:
                if self.announcement is speech:
                    await self.engine.load(filename, speech.run_id)
                    if self.announcement is speech:
                        if volume is not None:
                            await self.engine.set_volume(volume)
                        await self.engine.play()
            async with asyncio.timeout(duration + 5):
                outcome = await asyncio.shield(speech.finished)
        except (TimeoutError, RuntimeError):
            outcome = 'failed'
        finally:
            async with self.lock:
                if self.announcement is speech:
                    try:
                        if outcome != 'eof':
                            # mpv closes itself on a failed load/IPC timeout.
                            # Reopen the same configured PCM before restoring music.
                            await self.engine.close()
                            await self.engine.start()
                            await self.engine.set_volume(sample['volume'])
                        elif speech.volume_override:
                            await self.engine.set_volume(sample['volume'])
                        if (music_loaded and self.announcement is speech and self.wire.ready
                                and self.wire.generation == generation and self.executed
                                and self._is_ours(self.context or {}) and self._music_cursor(self.context) == cursor):
                            await self._load(self.executed, paused=True)
                            if self.announcement is not speech:
                                self.run_id = None
                            elif not sample['paused']:
                                await self.engine.play()
                    except Exception:
                        self.run_id = None
                        self.error = 'announcement_restore_failed'
                        await self._safe_stop()
                        raise PlaybackError('music restore failed') from None
                    finally:
                        if self.announcement is speech:
                            self.announcement = None
                else:
                    outcome = 'interrupted'
        if outcome == 'interrupted':
            return {'completed': False, 'reason': 'interrupted'}
        if outcome != 'eof':
            raise PlaybackError('announcement playback failed')
        return {'completed': True}

    def _is_ours(self, context):
        return (context.get('authorityClientId') == self.wire.client_id and
                context.get('authorityDeviceSessionId') == self.wire.device_session_id)

    async def reconcile(self):
        """Restore playback and publish the speaker's volume on each new connection."""
        generation = self.wire.generation
        self.volume_sequence = 0
        self._volume_retry_at = None
        await self._reconcile_playback()
        # A command received during recovery may already have reported the volume.
        if not self.volume_sequence:
            await self._refresh_volume(generation)

    async def _reconcile_playback(self) -> None:
        self._accept_contexts = True
        self._standby_generation = None
        await self.handoff.reset()
        if await self.follow.reconcile():
            async with self.lock:
                self.last_sample = self.last_sample_time = None
                self.sequence = 0
                self.invalidated.clear()
                await self._report('passive', state=self.executed['state'])
                self.error = None
            return
        if await self.broadcast.recover():
            return
        async with self.lock:
            self.run_id = None
            await self._safe_stop(require_confirmation=True)
            self.last_sample = self.last_sample_time = None
            self.applied = self.sequence = 0
            self.invalidated.clear()
            context, restored = await self.handoff.recovery.bind()
            if not restored:
                if self.handoff.recovery.borrowed(context) and self.handoff.recovery.record.get('ending'):
                    self.context = copy.deepcopy(context)
                    if await self._finish_borrowed_queue():
                        return
                await self._resume_ordinary(context)
            self.error = None

    async def _resume_ordinary(self, context):
        self.context = copy.deepcopy(context)
        self.executed = copy.deepcopy(context)
        self.applied = context['controlVersion']
        if context['state'] == 'stopped':
            await self._report('passive', state='stopped')
        elif context.get('queueSongIds'):
            await self._load(context, paused=True)
            await self._report('passive', state='paused')
        elif getattr(self.wire, 'negotiated', {}).get('effectiveAtPlayback'):
            await self._report('passive', state='idle')

    async def _ensure_context(self, original=None):
        generation = self.wire.generation
        fields = {'deviceSessionId': self.wire.device_session_id, 'queueSongIds': [], 'positionMs': 0, 'state': 'idle'}
        if original and original['queueSongIds']:
            fields.update({k: original[k] for k in ('queueSongIds', 'currentIndex', 'positionMs', 'state')})
        response = await self.wire.request('playback.context.ensure', fields, reply_actions={'playback.context.ensure'})
        context = response['payload']
        if (not self._accept_contexts or not self.wire.ready or self.wire.generation != generation
                or not self._is_ours(context) or context['playbackContextId'] in self._closed_contexts):
            raise PlaybackError('invalid authority context during reconciliation')
        return context

    async def _context_closed(self, context_id, generation):
        context = self.context or {}
        if generation != self.wire.generation or not self._accept_contexts or not self.wire.ready:
            return
        if context_id == context.get('playbackContextId') and self._is_ours(context):
            self._closed_contexts.add(context_id)
        elif context_id not in self._closed_contexts or self._standby_generation != generation:
            return
        # A CLI close ACK can arrive while the closed event is stopping mpv.
        # Both callers wait for the same audio transition.
        async with self.lock:
            context = self.context or {}
            if (generation != self.wire.generation or not self._accept_contexts or not self.wire.ready
                    or context_id != context.get('playbackContextId') or not self._is_ours(context)):
                return
            await self._release_closed_context(generation)

    async def _release_closed_context(self, generation):
        self.context = self.executed = self.run_id = None
        self.last_sample = self.last_sample_time = None
        self.applied = 0
        self._standby_generation = generation
        self.error = 'context_closed'
        if not self._other_audio:
            await self._safe_stop()
        await self._restore_standby()

    async def _restore_standby(self):
        # Called under the execution lock. A synchronized role retains its own
        # mpv run and recovery transaction. The progress loop retries once free.
        generation = self._standby_generation
        if (generation != self.wire.generation or not self.wire.ready or not self._accept_contexts
                or self._other_audio or self.broadcast.occupied or self.handoff.source
                or self.needs_engine_restart):
            return
        if (not self.handoff.recovery.record and self.executed and self.executed.get('queueSongIds')
                and self.executed['playbackContextId'] not in self._closed_contexts):
            self._standby_generation = None
            return
        try:
            context, restored = await self.handoff.recovery.bind()
            if not restored:
                if self.handoff.recovery.borrowed(context) and self.handoff.recovery.record.get('ending'):
                    self.context = copy.deepcopy(context)
                    if await self._finish_borrowed_queue():
                        return
                    if (self.run_id and self._music_cursor(self.executed) == self._music_cursor(context)
                            and self.applied == context['controlVersion']):
                        # A newer play/queue selection superseded the deferred EOF during Broadcast.
                        self._standby_generation = None
                        return
                await self._resume_ordinary(context)
        except Exception:
            if self._standby_generation == generation and self.wire.generation == generation:
                self.error = 'standby_recovery_failed'
            return
        self._standby_generation = None
        self.error = None

    async def disconnected(self):
        self._accept_contexts = False
        self._standby_generation = None
        self._volume_retry_at = None
        self._closed_contexts.clear()
        await self.handoff.reset()
        await self.follow.disconnected()
        await self.broadcast.disconnected()
        self.run_id = None
        self.error = 'server_disconnected'
        await self._safe_stop()
        while not self.commands.empty():
            try:
                self.commands.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def on_event(self, message):
        generation = self.wire.generation
        if await self.handoff.on_event(message):
            return
        if await self.follow.on_event(message):
            return
        if await self.broadcast.on_event(message):
            return
        action = message.get('action')
        p = message.get('payload', {})
        if action in ('queue.context.sync', 'playback.context.status', 'playback.context.ensure'):
            context = p.get('playbackContext', p)
            if context.get('playbackContextId') in self._closed_contexts:
                return
            if not self._is_ours(context):
                if self.context and context.get('playbackContextId') == self.context['playbackContextId']:
                    self.run_id = None
                    self.error = 'authority_changed'
                    self.context = copy.deepcopy(context)
                    self.executed = None
                    await self._safe_stop()
                return
            if self.context and context['playbackContextId'] == self.context['playbackContextId']:
                if context.get('version', 0) < self.context.get('version', 0):
                    return
                if context.get('epoch') != self.context.get('epoch'):
                    self.run_id = None
                    self.executed = None
                    self.error = 'context_epoch_changed'
                    await self._safe_stop()
            if self.announcement and self._music_cursor(context) != self._music_cursor(self.context):
                await self._safe_stop()
            self.context = copy.deepcopy(context)
        elif action == 'playback.context.closed':
            await self._context_closed(p['playbackContextId'], generation)
        elif action == 'playback.control.settled':
            version = p.get('commandControlVersion')
            self.invalidated.add((p.get('playbackContextId'), p.get('epoch'), version))
            if (self.context and p.get('playbackContextId') == self.context['playbackContextId']
                    and p.get('epoch') == self.context['epoch']
                    and version > self.applied):
                self.run_id = None
                self.error = 'execution_settled'
                await self._safe_stop()
        elif message.get('type') == 'command':
            if action in ('player.play', 'player.pause', 'player.seek', 'player.next',
                          'player.prev', 'queue.playItem', 'device.setVolume', 'playback.context.prepare'):
                try:
                    self.commands.put_nowait((self.wire.generation, copy.deepcopy(message)))
                except asyncio.QueueFull:
                    await self.disconnected()
                    await self.wire.close()

    async def _commands(self):
        while True:
            generation, message = await self.commands.get()
            try:
                async with self.lock:
                    if generation != self.wire.generation or not self.wire.ready:
                        continue
                    await self._execute(message, generation)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.error = 'execution_failed'
                self.run_id = None
                await self._safe_stop()

    async def _refresh_volume(self, generation: int) -> None:
        async with self.lock:
            if not self.wire.ready or generation != self.wire.generation:
                return
            try:
                actual = (await self._music_sample()).get('volume')
                if type(actual) not in (int, float) or not 0 <= actual <= 100:
                    raise PlaybackError('invalid volume sample')
            except (MpvError, PlaybackError) as exc:
                logger.warning('Speaker volume readback deferred: %s', exc)
                self._volume_retry_at = time.monotonic() + 5
                return
        # Do not hold the audio lock while waiting for the initial confirmation.
        await self._send_volume(round(actual), generation)

    async def _send_volume(self, volume: int, generation: int) -> None:
        if not self.wire.ready or generation != self.wire.generation:
            return
        self._volume_retry_at = None
        self.volume_sequence += 1
        seq = self.volume_sequence
        try:
            await self.wire.send_confirmed('device.volume.update', {
                'deviceSessionId': self.wire.device_session_id,
                'volume': volume, 'clientSeq': seq},
                'device.volume.update', lambda m: (
                    m.get('payload', {}).get('deviceSessionId') == self.wire.device_session_id and
                    m['payload'].get('sourceClientId') == self.wire.client_id and
                    m['payload'].get('clientSeq') == seq and
                    m['payload'].get('volume') == volume))
        except ProtocolError as exc:
            if generation == self.wire.generation and seq == self.volume_sequence:
                delay = exc.retry_after_seconds if isinstance(exc, RateLimitedError) else 5
                self._volume_retry_at = time.monotonic() + delay
                logger.warning('Speaker volume report deferred: %s', exc)

    async def _execute(self, message, generation):
        action, p = message['action'], message['payload']
        if p.get('playbackContextId') in self._closed_contexts:
            return
        if self._other_audio and action != 'device.setVolume':
            return
        if action == 'playback.context.prepare':
            await self._prepare_context(p)
            return
        if action == 'device.setVolume':
            await self.engine.set_volume(p['volume'])
            actual = (await self.engine.snapshot())['volume']
            if actual is None or not math.isfinite(actual) or abs(actual - p['volume']) > .1:
                raise PlaybackError('volume confirmation mismatch')
            self.volume.remember(round(actual))
            if self.announcement:
                self.announcement.music_sample['volume'] = actual
            await self._send_volume(round(actual), generation)
            return
        if not self.executed or not self.context or not self._is_ours(self.context):
            raise PlaybackError('no confirmed authority')
        if p['playbackContextId'] != self.executed['playbackContextId']:
            raise PlaybackError('different context')
        version = p['controlVersion']
        key = (p['playbackContextId'], self.executed['epoch'], version)
        if version <= self.applied or key in self.invalidated:
            return
        if p.get('dependsOnControlVersion', self.applied) != self.applied or version != self.applied + 1:
            raise PlaybackError('control dependency is not committed')
        if self._announcement_request:
            self._announcement_request.set()
        if self.announcement:
            await self._safe_stop()
        target = copy.deepcopy(self.executed)
        if action == 'queue.playItem':
            target.update(queueSongIds=p['queueSongIds'], currentIndex=p['queueIndex'],
                          queueRevision=p['queueRevision'], positionMs=0, state='playing')
        elif action in ('player.next', 'player.prev'):
            old = target['currentIndex']
            new = old + (1 if action == 'player.next' else -1)
            target['currentIndex'] = max(0, min(new, len(target['queueSongIds']) - 1))
            target['positionMs'] = 0
            target['state'] = 'stopped' if new >= len(target['queueSongIds']) else 'playing'
        else:
            target['positionMs'] = p.get('positionMs', target.get('positionMs', 0))
            if action == 'player.play':
                target['state'] = 'playing'
            elif action == 'player.pause':
                target['state'] = 'paused'
        target['controlVersion'] = version
        previous = self.executed
        deadline = p.get('effectiveAtServerMs')
        error_code = 'playback_failed'
        try:
            if deadline is not None:
                if (type(deadline) is not int or type(p.get('serverTimeMs')) is not int
                        or deadline - p['serverTimeMs'] < 250):
                    raise PlaybackError('invalid effective-at schedule')
                delay = (deadline - self.wire.server_time_ms()) / 1000
                if delay > 0:
                    await asyncio.sleep(delay)
                if p['playbackContextId'] in self._closed_contexts:
                    return
                if (generation != self.wire.generation or key in self.invalidated
                        or not self.wire.ready or self._other_audio
                        or self._music_cursor(self.executed) != self._music_cursor(previous)):
                    raise PlaybackError('scheduled command superseded')
                if self.wire.server_time_ms() - deadline > 1000:
                    error_code = 'effective_at_missed'
                    raise PlaybackError('missed effective-at deadline')
            async with asyncio.timeout(min(30, max(.1, p['executionTimeoutMs'] / 1000))):
                if target['state'] == 'stopped':
                    self.run_id = None
                    await self._safe_stop()
                elif (not self.run_id or action in ('player.next', 'player.prev', 'queue.playItem')):
                    await self._load(target, paused=True)
                    if target['state'] == 'playing':
                        if deadline is not None:
                            late = max(0, self.wire.server_time_ms() - deadline)
                            if late > 1000:
                                error_code = 'effective_at_missed'
                                raise PlaybackError('missed effective-at deadline')
                            if late:
                                await self.engine.seek(target['positionMs'] + late)
                        await self.engine.play()
                else:
                    if action == 'player.pause':
                        await self.engine.pause()
                    if (action == 'player.seek' or
                            (action in ('player.play', 'player.pause') and 'positionMs' in p)):
                        late = (max(0, self.wire.server_time_ms() - deadline)
                                if deadline is not None and target['state'] == 'playing' else 0)
                        await self.engine.seek(target['positionMs'] + late)
                    if action == 'player.play':
                        await self.engine.play()
                if p['playbackContextId'] in self._closed_contexts:
                    return
                if generation != self.wire.generation or key in self.invalidated:
                    raise PlaybackError('execution invalidated')
                self.executed = target
                await self._report('remoteCommand', command_version=version,
                                   state=target['state'])
                if generation != self.wire.generation or key in self.invalidated:
                    raise PlaybackError('confirmation invalidated')
                self.applied = version
                self.error = None
        except Exception:
            self.run_id = None
            await self._safe_stop()
            self.executed = previous
            if (generation == self.wire.generation and self.wire.ready and key not in self.invalidated
                    and p['playbackContextId'] not in self._closed_contexts):
                try:
                    await self._report('remoteCommand', command_version=version,
                                       state='paused' if previous.get('queueSongIds') else 'idle',
                                       failed=True, error_code=error_code)
                except Exception:
                    pass
            raise

    async def _prepare_context(self, payload):
        # Core idle-context initialization is NOT Handoff playback.prepare.
        context = self.context
        if (not context or not self._is_ours(context) or
                payload['playbackContextId'] != context['playbackContextId'] or
                payload['controlVersion'] != context['controlVersion']):
            raise PlaybackError('prepare context/version mismatch')
        try:
            if not context.get('queueSongIds'):
                queue = payload.get('initialQueueSongIds', [])
                if not queue or len(queue) != len(set(queue)):
                    raise PlaybackError('valid initial queue required')
                await self._sync_queue(queue, payload['currentIndex'], payload.get('positionMs', 0))
                # Canonical queue initialization automatically settles Core prepare.
                # Do not start audio until a subsequent routed player command.
            else:
                await self.wire.send_confirmed('playback.context.prepared', {
                    'playbackContextId': context['playbackContextId'],
                    'deviceSessionId': self.wire.device_session_id,
                    'intentId': payload['intentId'], 'ready': True},
                    'playback.context.prepared', lambda m: (
                        m.get('payload', {}).get('intentId') == payload['intentId']))
        except Exception:
            await self._safe_stop()
            await self.wire.send_confirmed('playback.context.prepared', {
                'playbackContextId': context['playbackContextId'],
                'deviceSessionId': self.wire.device_session_id,
                'intentId': payload['intentId'], 'ready': False,
                'errorCode': 'queue_required' if not payload.get('initialQueueSongIds') else 'restore_failed'}, 'playback.context.prepared',
                lambda m: m.get('payload', {}).get('intentId') == payload['intentId'])
            raise

    async def _load(self, context, paused):
        if context['playbackContextId'] in self._closed_contexts:
            raise PlaybackError('playback context closed')
        queue = context['queueSongIds']
        index = context['currentIndex']
        run = uuid.uuid4().hex
        self.run_id = None
        await self.engine.load(self.media.stream_url(queue[index]), run,
                               position_ms=context.get('positionMs', 0))
        if context['playbackContextId'] in self._closed_contexts:
            raise PlaybackError('playback context closed')
        self.run_id = run
        if not paused:
            await self.engine.play()

    async def _sample_feedback(self, origin, state=None, failed=False, *, periodic=False):
        context = self.executed
        if not context or context['playbackContextId'] in self._closed_contexts:
            raise PlaybackError('missing execution context')
        generation = self.wire.generation
        try:
            sample = await self.engine.snapshot()
            if periodic and (context is not self.executed or not self.run_id
                    or sample['run_id'] != self.run_id or sample['position_ms'] is None
                    or generation != self.wire.generation or not self._accept_contexts
                    or not self.wire.ready or context['playbackContextId'] in self._closed_contexts):
                return
            self.last_sample = sample
            self.last_sample_time = self.wire.server_time_ms()
            sampled = sample.get('position_sampled_monotonic')
            if sampled is not None:
                elapsed = asyncio.get_running_loop().time() - sampled
                self.last_sample_time -= max(0, round(elapsed * 1000))
        except Exception:
            if periodic and self.run_id and self.engine.eof_run_id == self.run_id:
                # The engine event loop consumes this EOF and advances the queue.
                return
            if not failed and state != 'stopped':
                raise
            sample = self.last_sample or {'position_ms': context.get('positionMs', 0), 'paused': True, 'buffering': False}
        self.sequence += 1
        state = state or ('paused' if sample['paused'] or sample['buffering'] else 'playing')
        position = sample.get('position_ms')
        if position is None:
            if state == 'playing':
                raise PlaybackError('no actual position sample')
            position = context.get('positionMs', 0)
        payload = {'playbackContextId': context['playbackContextId'],
                   'deviceSessionId': self.wire.device_session_id, 'origin': origin,
                   'state': state, 'positionMs': round(position) if state != 'idle' else 0,
                   'positionSampledAtServerMs': self.last_sample_time or self.wire.server_time_ms(),
                   'playbackRate': sample.get('speed') or 1.0, 'clientSeq': self.sequence,
                   'appliedControlVersion': self.applied}
        if state == 'stopped' and context.get('state') == 'stopped' and self.run_id is None:
            # An unloaded mpv has no playhead or rate for the selected song.
            payload.update(positionMs=context['positionMs'], playbackRate=context.get('playbackRate', 1.0))
        if state != 'idle':
            payload['trackId'] = context['queueSongIds'][context['currentIndex']]
        if periodic:
            # The local cursor stays valid even when a progress sample cannot be delivered.
            context.update(state=state, positionMs=payload['positionMs'])
        return payload

    async def _send_feedback(self, payload):
        def matches(message):
            proof = message.get('payload', {})
            if any(proof.get(key) != payload[key] for key in ('playbackContextId', 'deviceSessionId', 'clientSeq')):
                return False
            if payload.get('executionStatus') == 'failed':
                return (proof.get('commandControlVersion') == payload['commandControlVersion']
                        and proof.get('executionStatus') == 'failed')
            return proof.get('appliedControlVersion') == payload['appliedControlVersion']

        return await self.wire.send_confirmed('playback.update', payload, 'playback.update', matches)

    async def _report_progress(self):
        async with self.lock:
            if not self.run_id or not self.wire.ready or self.announcement or self._other_audio:
                return
            payload = await self._sample_feedback('passive', periodic=True)
        # The immutable sample has its own sequence. A late reply cannot change the player.
        if payload is not None:
            await self._send_feedback(payload)

    async def _report(self, origin, command_version=None, state=None, failed=False,
                      error_code='playback_failed'):
        context = self.executed
        generation = self.wire.generation
        payload = await self._sample_feedback(origin, state, failed)
        if origin == 'remoteCommand':
            payload.update(executionStatus='failed' if failed else 'committed',
                           commandControlVersion=command_version,
                           appliedControlVersion=self.applied if failed else command_version)
            if failed:
                payload['errorCode'] = error_code
        confirmation = await self._send_feedback(payload)
        proof = confirmation['payload']
        # The confirmation continues the SAME audio run. Do not replace run_id.
        # Fetch canonical cursors; concurrent later accepted controls may be ahead
        # of this applied cursor and must not replace the executed snapshot.
        response = await self.wire.request('playback.context.status',
            {'playbackContextId': context['playbackContextId']}, type='state',
            reply_actions={'playback.context.status'})
        canonical = response['payload']['playbackContext']
        if (not self._accept_contexts or not self.wire.ready or generation != self.wire.generation
                or context['playbackContextId'] in self._closed_contexts
                or not self._is_ours(canonical) or canonical['epoch'] != context['epoch']):
            raise PlaybackError('confirmation authority changed')
        self.context = copy.deepcopy(canonical)
        if failed:
            self.applied = proof['appliedControlVersion']
            self.executed = copy.deepcopy(canonical)
        elif canonical['controlVersion'] == payload['appliedControlVersion']:
            self.executed.update(copy.deepcopy(canonical))
        self.executed.update(positionMs=proof['positionMs'], state=proof['state'])


    async def _engine_events(self):
        while True:
            event = await self.engine.events.get()
            try:
                async with self.lock:
                    speech = self.announcement
                    if speech and (event.run_id == speech.run_id or
                                   (event.kind == 'disconnected' and event.run_id is None and
                                    event.process_generation == getattr(self.engine, 'process_generation', -1))):
                        if not speech.finished.done():
                            speech.finished.set_result(event.kind)
                        continue
                    if (event.kind == 'disconnected' and self.run_id is None and
                            event.process_generation == getattr(self.engine, 'process_generation', -1)):
                        self.needs_engine_restart = True
                        self.error = 'audio_unavailable'
                        await self._safe_stop()
                        continue
                    if event.run_id != self.run_id or not self.run_id:
                        continue
                    if self._other_audio:
                        if (event.kind == 'eof' and self.follow.active and self.follow.restored
                                and self.follow.phase == 'release_pending'):
                            # The original track may finish while the stop ACK is
                            # missing. Keep its exact run until writes are allowed.
                            self.follow.pending_eof = event, self._music_cursor(self.executed)
                            recovery = self.handoff.recovery
                            if (recovery.borrowed(self.executed)
                                    and self.executed['currentIndex'] + 1 == len(self.executed['queueSongIds'])):
                                recovery.save(dict(recovery.record, ending=self._borrowed_selection(self.executed)))
                        continue
                    if event.kind != 'eof':
                        self.needs_engine_restart = True
                        self.error = 'audio_unavailable'
                        self.run_id = None
                        await self._safe_stop()
                        if self.wire.ready and self.executed:
                            await self._report('passive', state='stopped')
                        continue
                    self.run_id = None  # consume once, including duplicate song IDs
                    if (not self.wire.ready or not self.context or self.context['controlVersion'] != self.applied
                            or self.context['playbackContextId'] in self._closed_contexts):
                        continue
                    queue = self.executed['queueSongIds']
                    next_index = self.executed['currentIndex'] + 1
                    if next_index == len(queue):
                        if self.handoff.recovery.borrowed(self.executed):
                            recovery = self.handoff.recovery
                            recovery.save(dict(recovery.record, ending=self._borrowed_selection(self.executed)))
                            await self._finish_borrowed_queue()
                        else:
                            await self._report_natural_end()
                        continue
                    await self._sync_queue(queue, next_index)
                    await self._load(self.executed, paused=False)
                    await self._report('passive', state='playing')
            except asyncio.CancelledError:
                raise
            except Exception:
                self.error = 'queue_advance_failed'
                await self._safe_stop()

    async def _report_natural_end(self) -> None:
        # mpv may still expose the last audible position, or none at all, after EOF.
        self.executed.update(state='stopped', positionMs=0)
        await self._report('passive', state='stopped')

    @staticmethod
    def _borrowed_selection(context):
        return [context[key] for key in ('epoch', 'controlVersion', 'queueRevision', 'currentIndex')]

    async def _finish_borrowed_queue(self):
        """End only the queue occurrence whose native run reached its final EOF. Called under lock."""
        recovery, context = self.handoff.recovery, self.context
        if not recovery.borrowed(context) or not self.wire.ready:
            return False
        ending = recovery.record.get('ending')
        if ending != self._borrowed_selection(context):
            if ending:
                record = dict(recovery.record)
                del record['ending']
                recovery.save(record)
            return False
        generation = self.wire.generation
        context_id = context['playbackContextId']
        if self.broadcast.is_source(context_id):
            # Closing a source is forbidden while the group owns it. Report the terminal
            # fact now, then let the standby loop recheck the exact selection after stop.
            self._standby_generation = generation
            self.executed = copy.deepcopy(context)
            self.applied = context['controlVersion']
            await self._report_natural_end()
            return True
        try:
            await self.wire.request('playback.context.close', {
                'playbackContextId': context_id, 'expectedEpoch': context['epoch'], 'baseVersion': context['version']})
        except ProtocolError:
            # An update may have advanced the version, or the close ACK may have been lost.
            if self.wire.ready and self.wire.generation == generation:
                self._standby_generation = generation
            return True
        if (self.wire.ready and self.wire.generation == generation and self.context
                and self.context['playbackContextId'] == context_id):
            self._closed_contexts.add(context_id)
            await self._release_closed_context(generation)
        return True

    async def _sync_queue(self, queue, index, position_ms=0):
        context = copy.deepcopy(self.context)
        expected_revision = context['queueRevision'] + 1
        payload = {
            'playbackContextId': context['playbackContextId'],
            'deviceSessionId': self.wire.device_session_id,
            'queueSongIds': queue, 'currentIndex': index, 'positionMs': position_ms,
            'positionSampledAtServerMs': self.wire.server_time_ms(),
            'baseQueueRevision': context['queueRevision'],
            'baseControlVersion': context['controlVersion']}
        result = await self.wire.send_confirmed('queue.context.sync', payload,
            'queue.context.sync', lambda m: (
                m.get('payload', {}).get('playbackContextId') == context['playbackContextId'] and
                m['payload'].get('queueRevision') == expected_revision and
                m['payload'].get('queueSongIds') == queue and
                m['payload'].get('currentIndex') == index), type='state')
        canonical = result['payload']
        if (context['playbackContextId'] in self._closed_contexts or not self._is_ours(canonical)
                or canonical['epoch'] != context['epoch']):
            raise PlaybackError('queue authority changed')
        self.context = copy.deepcopy(canonical)
        self.executed = copy.deepcopy(canonical)
        self.applied = canonical['controlVersion']


    async def _progress(self):
        while True:
            await asyncio.sleep(1 if (self.executed or {}).get('state') == 'playing' else 2)
            if (self._volume_retry_at is not None and time.monotonic() >= self._volume_retry_at
                    and self.wire.ready and not self.lock.locked()):
                await self._refresh_volume(self.wire.generation)
            if self._standby_generation is not None and not self.lock.locked():
                async with self.lock:
                    await self._restore_standby()
            if self.lock.locked() or not self.run_id or not self.wire.ready or self._other_audio:
                continue
            run, generation, applied = self.run_id, self.wire.generation, self.applied
            try:
                await self._report_progress()
            except asyncio.CancelledError:
                raise
            except RateLimitedError as exc:
                logger.warning('Progress report rate limited, retrying after %.2fs',
                               exc.retry_after_seconds)
                await asyncio.sleep(exc.retry_after_seconds)
            except Exception as exc:
                # A control can legitimately advance the version of a passive sample in flight.
                if isinstance(exc, ProtocolError) and str(exc) in {
                        'conflict', 'canonical_timeout', 'request_timeout', 'send_failed',
                        'not_connected', 'connection_lost', 'server_error', 'internal_error'}:
                    logger.warning('Progress report deferred: %s', exc)
                    continue
                async with self.lock:
                    if ((run, generation, applied) == (self.run_id, self.wire.generation, self.applied)
                            and not self.announcement and not self._other_audio):
                        self.error = 'state_confirmation_failed'
                        self.run_id = None
                        await self._safe_stop()

    async def cli(self, action, params):
        if action == 'status':
            return {'connected': self.wire.ready, 'context': self.context,
                    'appliedControlVersion': self.applied, 'error': self.error,
                    'follow': self.follow.status(), 'broadcast': self.broadcast.status(),
                    'handoffPending': self.handoff.busy,
                    'announcing': self.announcement is not None, 'audio': await self._music_sample()}
        if action == 'follow-status':
            return self.follow.status()
        if action == 'broadcast-status' and not self.wire.ready:
            return self.broadcast.status()
        if action == 'queue':
            return {'songs': (self.context or {}).get('queueSongIds', []),
                    'index': (self.context or {}).get('currentIndex')}
        if self._announcement_request and action in ('pause', 'stop', 'play', 'resume', 'next', 'prev', 'seek'):
            self._announcement_request.set()
        if action in ('pause', 'stop') and (self.announcement or self._announcement_request):
            async with self.lock:
                if self.announcement:
                    await self._safe_stop()
                if not (self.context or {}).get('queueSongIds'):
                    return {'accepted': True}
        if not self.wire.ready:
            raise PlaybackError('server not connected')
        if action == 'devices':
            devices = await self.wire.request('device.list', {}, type='state', reply_actions={'device.list'})
            return [{k: d[k] for k in ('clientId', 'deviceSessionId', 'deviceName', 'roles',
                                        'capabilities') if k in d}
                    for d in devices['payload']['devices']]
        if action == 'contexts':
            result = await self.wire.request('playback.context.list', {
                'authorityClientId': params['client_id'],
                'authorityDeviceSessionId': params['session_id']}, type='state',
                reply_actions={'playback.context.list'})
            return result['payload']['contexts']
        if action == 'follow-stop':
            return await self.follow.stop()
        if action == 'handoff-cancel':
            return await self.handoff.cancel()
        if action == 'follow':
            if self.broadcast.occupied or self.handoff.busy or self._announcement_request:
                raise PlaybackError('another playback operation is in progress')
            return await self.follow.start(params['context'])
        if action == 'handoff':
            if self.follow.active or self.broadcast.occupied or self._announcement_request:
                raise PlaybackError('another playback operation is in progress')
            return await self.handoff.start(params['target'])
        if action.startswith('broadcast-'):
            if self.follow.active or self.handoff.busy or self._announcement_request:
                raise PlaybackError('another playback operation is in progress')
            return await self.broadcast.cli(action, params)
        if self.broadcast.occupied and action in ('pause', 'resume', 'stop'):
            command = {'pause': 'broadcast-pause', 'resume': 'broadcast-play', 'stop': 'broadcast-stop'}
            return await self.broadcast.cli(command[action], {})
        if (self._other_audio and
                action in ('play', 'pause', 'resume', 'stop', 'seek', 'next', 'prev')):
            raise PlaybackError('finish synchronized playback before controlling the local queue')
        if action == 'search':
            return await self.media.search(params['query'])
        if action == 'playlists':
            return await self.media.playlists()
        if action == 'play':
            generation = self.wire.generation
            cursor = self._music_cursor(self.context)
            if 'playlist' in params:
                queue = await self.media.playlist(params['playlist'])
            elif 'album' in params:
                queue = await self.media.album(params['album'])
            else:
                queue = [params['song']]
            if not queue:
                raise PlaybackError('empty selection')
            if len(queue) != len(set(queue)):
                raise PlaybackError('current server contract rejects duplicate song IDs')
            async with self.lock:
                if (self._other_audio or not self.wire.ready or generation != self.wire.generation
                        or cursor != self._music_cursor(self.context)):
                    raise PlaybackError('playback changed while loading selection')
                self.run_id = None
                await self._safe_stop()
                await self._sync_queue(queue, 0)
            # A routed queue.playItem establishes the execution transaction.
            return await self._control('queue.playItem', queueIndex=0,
                                       baseQueueRevision=self.context['queueRevision'])
        if action in ('pause', 'resume', 'next', 'prev', 'seek'):
            extra = {}
            if action == 'seek':
                value = params['seconds']
                if isinstance(value, str) and value.startswith(('+', '-')):
                    sample = await self._music_sample()
                    value = (sample.get('position_ms') or 0) / 1000 + float(value)
                extra['positionMs'] = max(0, round(float(value) * 1000))
            return await self._control('player.' + ('play' if action == 'resume' else action), **extra)
        if action == 'volume':
            volume = float(params['value'])
            if not math.isfinite(volume) or not volume.is_integer() or not 0 <= volume <= 100:
                raise PlaybackError('volume outside 0..100')
            await self.wire.request('device.setVolume', {'targetClientId': self.wire.client_id,
                'targetDeviceSessionId': self.wire.device_session_id, 'volume': int(volume)})
            return {'accepted': True}
        if action == 'stop':
            # Protocol has no player.stop. Closing context is the canonical stop.
            context = self.context
            if not context or not self._is_ours(context):
                raise PlaybackError('no confirmed authority')
            generation = self.wire.generation
            await self.wire.request('playback.context.close', {
                'playbackContextId': context['playbackContextId'], 'expectedEpoch': context['epoch'],
                'baseVersion': context['version']})
            await self._context_closed(context['playbackContextId'], generation)
            return {'stopped': True}
        raise PlaybackError('unsupported CLI action')

    async def ha_status(self):
        result = await self.cli('status', {})
        context = result['context'] or {}
        queue, index = context.get('queueSongIds', []), context.get('currentIndex')
        track_id = queue[index] if type(index) is int and 0 <= index < len(queue) else None
        if self.follow.active:
            context = self.follow.source or {}
            track_id = self.follow.track
            result['context'] = dict(context, trackId=track_id, state=self.follow.phase)
            result['appliedControlVersion'] = (self.follow.fact or {}).get('appliedControlVersion')
        elif self.broadcast.blocks_core:
            overlay = self.broadcast.status()
            track_id = overlay.get('mirrorTrackId')
            result['context'] = overlay.get('mirrorContext', {})
            result['appliedControlVersion'] = result['context'].get('controlVersion')
        if not track_id or not self.wire.ready:
            return result
        if track_id != self._track_id or (self._track_info is None and time.monotonic() >= self._track_retry_at):
            self._track_id = track_id
            self._track_info = None
            self._track_retry_at = time.monotonic() + 30
            try:
                async with asyncio.timeout(2):
                    response = await self.media.get('getSong', id=track_id)
                song = response.get('song') or {}
                if self._track_id == track_id and song.get('id') == track_id:
                    self._track_info = {k: song[k] for k in ('id', 'title', 'artist', 'album') if k in song}
            except (RuntimeError, TimeoutError):
                pass  # The HA entity can still display the canonical song ID.
        result['track'] = self._track_info if self._track_id == track_id else None
        return result

    async def _control(self, action, **extra):
        if self._other_audio:
            raise PlaybackError('finish synchronized playback before controlling the local queue')
        context = self.context
        if not context or not context.get('queueSongIds'):
            raise PlaybackError('queue is empty')
        await self.wire.request(action, {'playbackContextId': context['playbackContextId'],
                               'baseControlVersion': context['controlVersion'], **extra})
        return {'accepted': True, 'note': 'use status to observe committed execution'}
