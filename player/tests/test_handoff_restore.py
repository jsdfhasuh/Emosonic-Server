"""An occupied speaker lends its output, then recovers its own ordinary queue."""
import asyncio
import copy
import tempfile
import unittest
from unittest.mock import patch

from emosonic_player.mpv import PlaybackEvent
from emosonic_player.playback import Player
from emosonic_player.protocol import ProtocolError

from test_playback import FakeEngine, FakeMedia, FakeWire, context


class SpeakerEngine(FakeEngine):
    async def set_speed(self, rate):
        self.sample['speed'] = rate


class RestoreWire(FakeWire):
    """One active speaker binding, with explicit server-side transfer and close."""
    server_url = 'https://music.test'
    username = 'listener'
    handoff_restore = True
    negotiated = {'effectiveAtPlayback': True, 'playbackPrepare': True}

    async def request(self, action, payload, **kwargs):
        if action not in ('playback.context.list', 'playback.context.ensure', 'playback.context.status',
                          'playback.context.close'):
            return await super().request(action, payload, **kwargs)
        self.requests.append((action, copy.deepcopy(payload)))
        if action == 'playback.context.list':
            return {'payload': {'contexts': [copy.deepcopy(self.canonical)] if self.canonical else []}}
        if action == 'playback.context.ensure':
            if self.canonical is None:
                queue = payload['queueSongIds']
                index = payload.get('currentIndex')
                self.canonical = dict(context(), playbackContextId='restored', lifecycle='active', controlVersion=1,
                                      queueSongIds=list(queue), currentIndex=index, positionMs=payload['positionMs'],
                                      state=payload['state'], trackId=queue[index] if queue else None)
            return {'payload': copy.deepcopy(self.canonical)}
        if not self.canonical or self.canonical['playbackContextId'] != payload['playbackContextId']:
            raise ProtocolError('context_closed')
        if action == 'playback.context.status':
            return {'payload': {'playbackContext': copy.deepcopy(self.canonical), 'deviceStates': []}}
        if (payload['expectedEpoch'], payload['baseVersion']) != (self.canonical['epoch'], self.canonical['version']):
            raise ProtocolError('conflict')
        self.canonical = None
        return {'payload': {'action': action}}

    async def send_confirmed(self, action, payload, confirmation_action, predicate, **kwargs):
        if action != 'playback.handoff.complete':
            return await super().send_confirmed(action, payload, confirmation_action, predicate, **kwargs)
        self.emitted.append((action, copy.deepcopy(payload)))
        self.canonical = dict(context(), playbackContextId=payload['playbackContextId'], epoch=5, version=11,
                              controlVersion=6, lifecycle='active', queueRevision=3,
                              queueSongIds=list(self.player.handoff.target.prepare['queueSongIds']),
                              currentIndex=payload['queueIndex'], trackId=payload['trackId'], state='playing',
                              positionMs=payload['positionMs'], playbackRate=payload['playbackRate'])
        message = {'action': confirmation_action, 'type': 'state', 'payload': {
            'handoffId': payload['handoffId'], 'status': 'completed', 'newAuthorityClientId': self.client_id,
            'newAuthorityDeviceSessionId': self.device_session_id}}
        assert predicate(message)
        return message


class HandoffRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.state_dir.cleanup)
        self.wire = RestoreWire()
        self.attach_player()
        self.original_queue = [f'own-{n}' for n in range(10)]
        self.original_queue[1] = 'second-track'
        await self.set_original('paused', 0)

    def attach_player(self):
        self.engine = SpeakerEngine()
        self.player = Player(self.wire, self.engine, FakeMedia(), self.state_dir.name)
        self.wire.player = self.player

    async def asyncTearDown(self):
        await self.player.close()

    async def restart_player(self):
        await self.player.close()
        self.wire.generation += 1
        self.attach_player()
        await self.player.reconcile()

    async def set_original(self, state, position):
        # The canonical progress sample can lag the native playhead.
        original = dict(context(), playbackContextId='original', lifecycle='active', state=state,
                        currentIndex=1, trackId='second-track', queueSongIds=self.original_queue,
                        positionMs=position if state == 'stopped' else 125, playbackRate=1.5, controlVersion=15)
        self.wire.canonical = copy.deepcopy(original)
        self.player.context, self.player.executed = copy.deepcopy(original), copy.deepcopy(original)
        self.player.applied = original['controlVersion']
        if state == 'stopped':
            await self.engine.stop()
            self.player.run_id = None
        else:
            await self.player._load(original, paused=state == 'paused')
            await self.engine.seek(position)
            await self.engine.set_speed(1.5)

    async def dispatch(self, action, fields):
        await self.player.on_event({'action': action, 'type': 'command', 'payload': fields})

    async def prepare(self, index=0, *, task='borrowed', handoff='transfer'):
        queue = ['borrow-one', 'borrow-two'] if task == 'borrowed' else [task + '-one', task + '-two']
        await self.dispatch('playback.prepare', {
            'playbackContextId': task, 'prepareId': 'prepare-' + handoff, 'handoffId': handoff,
            'sourceClientId': 'desktop', 'authorityClientId': 'desktop', 'authorityDeviceSessionId': 'pc',
            'deviceSessionId': self.wire.device_session_id, 'queueSongIds': queue, 'currentIndex': index,
            'trackId': queue[index], 'positionMs': 1500, 'positionSampledAtServerMs': self.wire.server_time_ms(),
            'playbackRate': 1.0, 'controlVersion': 5, 'sourceEpoch': 4, 'sourceVersion': 10,
            'sourceQueueRevision': 3})
        replies = [p for action, p in self.wire.emitted if action == 'playback.ready']
        return replies[-1]['ready']

    async def commit(self, *, task='borrowed', handoff='transfer'):
        now = self.wire.server_time_ms()
        await self.dispatch('player.play', {
            'playbackContextId': task, 'handoffId': handoff, 'sourceClientId': 'desktop',
            'controlVersion': 6, 'effectiveAtServerMs': now, 'serverTimeMs': now - 300,
            'positionMs': 1600, 'playbackRate': 1.0})

    async def transfer(self, index=0):
        self.assertTrue(await self.prepare(index))
        self.assertTrue(self.engine.sample['paused'])
        await self.commit()
        self.assertEqual(self.player.context['playbackContextId'], 'borrowed')
        self.assertFalse(self.engine.sample['paused'])
        self.assertEqual(self.engine.loads[-1][0], FakeMedia().stream_url(['borrow-one', 'borrow-two'][index]))

    async def close_borrowed(self, task='borrowed'):
        self.wire.canonical = None
        await self.wire.deliver('playback.context.closed', {'playbackContextId': task})

    def assert_original(self, state, position):
        for actual in (self.player.executed, self.wire.canonical):
            self.assertEqual(actual['queueSongIds'], self.original_queue)
            self.assertEqual(actual['currentIndex'], 1)
            self.assertEqual(actual['state'], state)
        self.assertEqual(self.player.executed['positionMs'], position)
        self.assertEqual(self.player.executed['playbackRate'], 1.5)
        if state == 'stopped':
            self.assertIsNone(self.engine.run)
            return
        self.assertEqual(self.engine.loads[-1][0], FakeMedia().stream_url('second-track'))
        self.assertEqual(self.engine.sample['position_ms'], position)
        self.assertEqual(self.engine.sample['speed'], 1.5)
        self.assertEqual(self.engine.sample['paused'], state == 'paused')

    async def test_closed_restores_paused_ten_track_queue_once(self):
        await self.transfer()
        await self.close_borrowed()
        self.assert_original('paused', 0)
        restored_run = self.engine.run
        await self.wire.deliver('playback.context.closed', {'playbackContextId': 'borrowed'})
        self.assertEqual(self.engine.run, restored_run)
        self.assert_original('paused', 0)

    async def test_successive_transfers_preserve_only_the_first_queue_through_restart_and_final_eof(self):
        await self.set_original('paused', 3100)
        await self.transfer()
        first = copy.deepcopy(self.player.handoff.recovery.record['original'])
        await self.engine.pause()
        await self.engine.seek(4321)
        for previous, task in [('borrowed', 'phone'), ('phone', 'laptop')]:
            self.assertTrue(await self.prepare(1, task=task, handoff=task))
            await self.commit(task=task, handoff=task)
            active_run = self.player.run_id
            await self.wire.deliver('playback.context.closed', {'playbackContextId': previous})
            self.assertEqual(self.player.run_id, active_run)
            self.assertFalse(self.engine.sample['paused'])
            self.assertEqual(self.player.executed['trackId'], task + '-two')
            record = self.player.handoff.recovery.record
            self.assertEqual(record['original'], first)
            self.assertEqual(record['borrowed'], task)
            self.assertNotIn('rollback', record)
        await self.restart_player()
        self.assertEqual(self.player.context['playbackContextId'], 'laptop')
        await self.player.start()
        await self.engine.play()
        await self.engine.events.put(PlaybackEvent('eof', self.player.run_id, 1))
        async with asyncio.timeout(2):
            while self.player.handoff.recovery.record:
                await asyncio.sleep(0)
        self.assert_original('paused', 3100)
        self.assertEqual([p['playbackContextId'] for action, p in self.wire.requests
                          if action == 'playback.context.close'], ['laptop'])

    async def test_replacement_cancel_restores_measured_borrowed_playhead_then_close_restores_original(self):
        await self.transfer(index=1)
        await self.engine.seek(4321)
        await self.engine.set_speed(1.25)
        self.assertTrue(await self.prepare(task='phone', handoff='second'))
        await self.wire.deliver('playback.handoff.cancel', {'handoffId': 'second', 'playbackContextId': 'phone'})
        self.assertEqual(self.player.executed['trackId'], 'borrow-two')
        self.assertEqual(self.engine.sample['position_ms'], 4321)
        self.assertEqual(self.engine.sample['speed'], 1.25)
        self.assertFalse(self.engine.sample['paused'])
        await self.close_borrowed()
        self.assert_original('paused', 0)

    async def test_restart_during_replacement_recovers_paused_borrow_then_can_replace_again(self):
        await self.transfer()
        await self.engine.pause()
        await self.engine.seek(4567)
        self.assertTrue(await self.prepare(task='phone', handoff='second'))
        await self.restart_player()
        self.assertEqual(self.player.executed['playbackContextId'], 'borrowed')
        self.assertEqual(self.engine.sample['position_ms'], 4567)
        self.assertTrue(self.engine.sample['paused'])
        self.assertTrue(await self.prepare(task='phone', handoff='retry'))
        await self.commit(task='phone', handoff='retry')
        await self.close_borrowed('phone')
        self.assert_original('paused', 0)

    async def test_restart_after_server_commit_before_local_adoption_keeps_winner(self):
        await self.transfer()
        self.assertTrue(await self.prepare(task='phone', handoff='second'))
        with patch.object(self.player.handoff, '_adopt'):
            await self.commit(task='phone', handoff='second')
        await self.restart_player()
        self.assertEqual(self.player.executed['trackId'], 'phone-one')
        self.assertNotIn('rollback', self.player.handoff.recovery.record)
        await self.close_borrowed('phone')
        self.assert_original('paused', 0)

    async def test_failed_replacement_checkpoint_cannot_interrupt_current_audio(self):
        await self.transfer()
        run = self.player.run_id
        with patch.object(self.player.handoff.recovery, 'save', side_effect=OSError('disk full')):
            self.assertFalse(await self.prepare(task='phone', handoff='second'))
        self.assertEqual(self.engine.run, run)
        self.assertFalse(self.engine.sample['paused'])
        await self.close_borrowed()
        self.assert_original('paused', 0)

    async def test_failed_playback_proof_stops_incoming_audio_before_cancel_and_resumes_previous_task(self):
        await self.transfer()
        await self.engine.seek(2876)
        self.assertTrue(await self.prepare(task='phone', handoff='second'))
        self.engine.sample['buffering'] = True
        request = self.wire.request
        runs_at_cancel = []

        async def check_cancel(action, fields, **kwargs):
            if action == 'playback.handoff.cancel':
                runs_at_cancel.append(self.engine.run)
                self.engine.sample['buffering'] = False
            return await request(action, fields, **kwargs)

        with patch.object(self.wire, 'request', side_effect=check_cancel):
            await self.commit(task='phone', handoff='second')
        self.assertEqual(runs_at_cancel, [None])
        self.assertEqual(self.player.executed['trackId'], 'borrow-one')
        self.assertFalse(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['position_ms'], 2876)
        await self.close_borrowed()
        self.assert_original('paused', 0)

    async def test_replacement_after_restart_with_originally_idle_speaker_returns_to_idle(self):
        idle = dict(self.wire.canonical, state='idle', queueSongIds=[], positionMs=0, playbackRate=1.0)
        del idle['trackId'], idle['currentIndex']
        self.wire.canonical = idle
        await self.restart_player()
        await self.transfer()
        self.wire.canonical.update(state='paused', positionMs=0)
        await self.restart_player()
        await self.engine.set_speed(1.0)
        self.assertTrue(await self.prepare(task='phone', handoff='second'))
        await self.commit(task='phone', handoff='second')
        await self.close_borrowed('phone')
        self.assertEqual(self.player.executed['state'], 'idle')
        self.assertEqual(self.player.executed['queueSongIds'], [])
        self.assertIsNone(self.player.handoff.recovery.record)

    async def test_closed_restores_original_playing_at_measured_position(self):
        await self.set_original('playing', 4321)
        await self.transfer()
        await self.close_borrowed()
        self.assert_original('playing', 4321)

    async def test_closed_preserves_stopped_selection_without_reloading_it(self):
        await self.set_original('stopped', 7210)
        await self.transfer()
        loads = len(self.engine.loads)
        await self.close_borrowed()
        self.assert_original('stopped', 7210)
        self.assertEqual(len(self.engine.loads), loads)
        reports = [p for action, p in self.wire.emitted if action == 'playback.update']
        self.assertEqual(reports[-1]['playbackRate'], 1.5)

    async def test_cancel_restores_current_task_before_commit(self):
        await self.set_original('playing', 2430)
        self.assertTrue(await self.prepare())
        await self.wire.deliver('playback.handoff.cancel', {'handoffId': 'transfer', 'playbackContextId': 'borrowed'})
        self.assert_original('playing', 2430)
        self.assertEqual(self.wire.canonical['playbackContextId'], 'original')

    async def test_lost_complete_confirmation_keeps_the_confirmed_native_run(self):
        self.assertTrue(await self.prepare())
        native_run = self.engine.run
        loads = len(self.engine.loads)
        send = self.wire.send_confirmed

        async def drop_complete_confirmation(action, fields, *args, **kwargs):
            confirmation = await send(action, fields, *args, **kwargs)
            if action == 'playback.handoff.complete':
                raise ProtocolError('request_timeout')
            return confirmation

        with patch.object(self.wire, 'send_confirmed', side_effect=drop_complete_confirmation), \
             patch.object(self.engine, 'stop', wraps=self.engine.stop) as stop:
            await self.commit()
            self.assertEqual(self.wire.canonical['playbackContextId'], 'borrowed')
            await self.wire.deliver('playback.context.status', {'playbackContext': self.wire.canonical,
                                                                'deviceStates': []})
            stop.assert_not_awaited()
        self.assertEqual(self.engine.run, native_run)
        self.assertEqual(self.player.run_id, native_run)
        self.assertEqual(len(self.engine.loads), loads)
        self.assertFalse(self.engine.sample['paused'])
        self.assertEqual(self.player.executed['playbackContextId'], 'borrowed')
        await self.close_borrowed()
        self.assert_original('paused', 0)

    async def test_preload_failure_leaves_original_audio_and_binding(self):
        await self.set_original('playing', 3456)
        original_load = self.engine.load

        async def load(url, run, position_ms=0):
            if url == FakeMedia().stream_url('borrow-one'):
                raise OSError('cannot open incoming track')
            return await original_load(url, run, position_ms)

        with patch.object(self.engine, 'load', side_effect=load) as attempted:
            self.assertFalse(await self.prepare())
        self.assertIn(FakeMedia().stream_url('borrow-one'), [args.args[0] for args in attempted.await_args_list])
        self.assert_original('playing', 3456)
        self.assertEqual(self.player.context['playbackContextId'], 'original')

    async def test_restart_keeps_borrowed_binding_then_restores_on_close(self):
        await self.transfer()
        await self.restart_player()
        self.assertEqual(self.player.executed['playbackContextId'], 'borrowed')
        await self.close_borrowed()
        self.assert_original('paused', 0)

    async def test_offline_close_is_recovered_after_process_restart(self):
        await self.transfer()
        self.wire.canonical = None
        await self.restart_player()
        self.assert_original('paused', 0)

    async def test_restart_retries_original_audio_after_ensure_succeeded(self):
        await self.set_original('playing', 2870)
        await self.transfer()
        with patch.object(self.engine, 'load', side_effect=OSError('original media temporarily unavailable')):
            await self.close_borrowed()
        self.assertEqual(self.wire.canonical['queueSongIds'], self.original_queue)
        self.assertIsNone(self.engine.run)
        await self.restart_player()
        self.assert_original('playing', 2870)

    async def test_lost_final_close_ack_restores_after_restart_without_closing_again(self):
        await self.transfer(index=1)
        await self.player.start()
        request = self.wire.request
        closed = asyncio.Event()

        async def drop_close_ack(action, fields, **kwargs):
            result = await request(action, fields, **kwargs)
            if action == 'playback.context.close':
                closed.set()
                raise ProtocolError('request_timeout')
            return result

        with patch.object(self.wire, 'request', side_effect=drop_close_ack):
            await self.engine.events.put(PlaybackEvent('eof', self.player.run_id, 1))
            await asyncio.wait_for(closed.wait(), 2)
        self.assertIsNone(self.wire.canonical)
        await self.restart_player()
        self.assert_original('paused', 0)
        closes = [p['playbackContextId'] for action, p in self.wire.requests if action == 'playback.context.close']
        self.assertEqual(closes, ['borrowed'])

    async def test_reconnect_preserves_a_newer_unrelated_queue(self):
        await self.transfer()
        self.wire.canonical = dict(context(), playbackContextId='newer', lifecycle='active',
                                   queueSongIds=['later-choice'], trackId='later-choice', state='paused')
        await self.restart_player()
        self.assertEqual(self.player.executed['queueSongIds'], ['later-choice'])
        self.assertEqual(self.engine.loads[-1][0], FakeMedia().stream_url('later-choice'))
        await self.wire.deliver('playback.context.closed', {'playbackContextId': 'borrowed'})
        self.assertEqual(self.player.context['playbackContextId'], 'newer')

    async def test_restarting_with_another_account_never_seeds_its_queue_from_the_checkpoint(self):
        await self.transfer()
        self.wire.canonical = None
        self.wire.username = 'another-listener'
        await self.restart_player()
        self.assertEqual(self.player.executed['state'], 'idle')
        self.assertEqual(self.wire.canonical['queueSongIds'], [])
        self.assertFalse(self.engine.loads)

    async def test_pause_keeps_borrowed_queue_and_only_final_eof_restores(self):
        await self.transfer()
        await self.player.start()

        async def wait_for(predicate):
            while not predicate():
                await asyncio.sleep(0)

        async def control(action):
            version = self.player.applied + 1
            await self.dispatch(action, {'playbackContextId': 'borrowed', 'sourceClientId': 'desktop',
                                         'controlVersion': version, 'dependsOnControlVersion': version - 1,
                                         'executionTimeoutMs': 1000})
            await asyncio.wait_for(wait_for(lambda: self.player.applied == version), 2)

        await control('player.pause')
        self.assertEqual(self.player.executed['playbackContextId'], 'borrowed')
        self.assertTrue(self.engine.sample['paused'])
        await control('player.play')
        await self.engine.events.put(PlaybackEvent('eof', self.player.run_id, 1))
        await asyncio.wait_for(wait_for(lambda: self.player.executed['currentIndex'] == 1 and
                                       self.engine.loads[-1][0] == FakeMedia().stream_url('borrow-two')), 2)
        self.assertEqual(self.player.executed['playbackContextId'], 'borrowed')
        last_run = self.player.run_id
        await self.engine.events.put(PlaybackEvent('eof', last_run, 1))
        await asyncio.wait_for(wait_for(lambda: self.player.executed and
                                       self.player.executed['queueSongIds'] == self.original_queue), 2)
        self.assert_original('paused', 0)
        restored_run = self.player.run_id
        await self.engine.events.put(PlaybackEvent('eof', last_run, 1))
        await asyncio.sleep(0)
        self.assertEqual(self.player.run_id, restored_run)
        closed = [p['playbackContextId'] for action, p in self.wire.requests if action == 'playback.context.close']
        self.assertEqual(closed, ['borrowed'])
