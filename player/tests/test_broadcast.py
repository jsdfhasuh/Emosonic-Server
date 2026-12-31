"""Broadcast delivery ordering, recovery and feedback with isolated player state."""
import asyncio
import copy
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from emosonic_player.broadcast import Broadcast, BroadcastError
from emosonic_player.mpv import MpvPlayer
from emosonic_player.playback import Player
from emosonic_player.protocol import ProtocolError
from test_mpv import FakeMpv, MemoryWriter
from test_playback import FakeEngine, FakeMedia, FakeWire, context


class Wire(FakeWire):
    def server_time_ms(self):
        return round(time.monotonic() * 1000)

    async def send_confirmed(self, action, payload, confirmation_action, predicate, **kw):
        self.emitted.append(copy.deepcopy(payload))
        result = {'payload': {**payload, 'sourceClientId': self.client_id}}
        assert predicate(result)
        return result

    async def request(self, action, payload, **kwargs):
        if action == 'playback.context.status':
            return {'payload': {'playbackContext': copy.deepcopy(self.canonical), 'deviceStates': []}}
        if action == 'broadcast.status':
            return {'payload': {'participantStates': [], 'broadcast': {}}}
        raise AssertionError(action)


class Engine(FakeEngine):
    async def set_speed(self, rate):
        self.sample['speed'] = rate


class BroadcastTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.wire, self.engine = Wire(), Engine()
        self.player = Player(self.wire, self.engine, FakeMedia())
        self.b = Broadcast(self.player, self.temp.name)
        self.player.executed = self.player.context = context()
        self.player.applied = 0
        await self.player._load(self.player.context, paused=True)
        self.engine.sample.update(position_ms=980, speed=1.0)

    def event(self, action, revision, *, source=False, lead=0, state='playing', **fields):
        now = self.wire.server_time_ms()
        p = {'broadcastId': 'group', 'playbackContextId': 'source', 'intentId': 'intent',
             'authorityClientId': self.wire.client_id if source else 'remote',
             'authorityDeviceSessionId': self.wire.device_session_id if source else 'other-session',
             'ownerClientId': 'remote', 'participants': [] if source else [self.wire.client_id],
             'queueSongIds': ['mirror'], 'currentIndex': 0, 'trackId': 'mirror', 'state': state,
             'positionMs': 500, 'playbackRate': 1.25, 'sourceControlVersion': 1,
             'sourceQueueRevision': 1, 'sourceEpoch': 1, 'sourceVersion': 1,
             'broadcastRevision': revision, 'serverUpdatedAtMs': now + lead,
             'lifecycleState': 'stopped' if action == 'stop' else 'active', **fields}
        if not source:
            p['deliveryId'] = action + str(revision)
        if action not in ('stop', 'waiting'):
            p.update(effectiveAtServerMs=now + lead, serverTimeMs=now + lead - 300)
        return {'type': 'event', 'action': 'broadcast.' + action, 'payload': p}

    async def test_source_lifecycle_keeps_audio_untouched(self):
        run = self.player.run_id
        await self.b.on_event(self.event('start', 1, source=True))
        self.assertEqual(self.b.status()['role'], 'source')
        await self.b.on_event(self.event('stop', 2, source=True))
        self.assertEqual(self.player.run_id, run)
        self.assertEqual(len(self.engine.loads), 1)
        self.assertEqual(self.wire.emitted, [])

    async def test_server_restart_waits_then_follows_new_source_without_recapturing(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1))
        original = copy.deepcopy(self.b.record['original'])
        self.wire.ready = False
        self.wire.generation += 1
        await self.b.disconnected()
        waiting = self.event('resync', 2, state='paused', lifecycleState='waitingForSource')
        waiting['payload'].pop('effectiveAtServerMs')
        waiting['payload'].pop('serverTimeMs')
        await self.b.on_event(waiting)
        self.wire.ready = True
        self.assertTrue(await self.b.recover())
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.wire.emitted[-1]['state'], 'paused')
        await self.b.on_event(self.event(
            'resume', 4, queueSongIds=['mirror', 'next'], currentIndex=1, trackId='next',
            positionMs=4310, playbackRate=1.0, sourceControlVersion=2, sourceQueueRevision=2))
        self.assertFalse(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['position_ms'], 4310)
        self.assertEqual(self.wire.emitted[-1]['trackId'], 'next')
        self.assertEqual(self.b.record['original'], original)
        await self.b.on_event(self.event('stop', 5))
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['position_ms'], 980)

    async def test_reconnect_shares_status_without_blocking_newer_progress(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1))
        await self.b.disconnected()
        self.wire.generation += 1
        queried, release = asyncio.Event(), asyncio.Event()
        async def status(action, fields, **kwargs):
            self.assertEqual(action, 'broadcast.status')
            queried.set()
            await release.wait()
            return {'payload': {'broadcast': {}, 'participantStates': []}}
        self.wire.request = AsyncMock(side_effect=status)
        async with asyncio.timeout(2):
            recovering = asyncio.create_task(self.b.recover())
            await queried.wait()
            changed = self.b.changed
            resync = asyncio.create_task(self.b.on_event(self.event('resync', 2)))
            await changed.wait()
            try:
                self.assertFalse(self.player.lock.locked())
                fields = dict(queueSongIds=['mirror', 'next'], currentIndex=1,
                              trackId='next', sourceQueueRevision=2, sourceControlVersion=2)
                await self.b.on_event(self.event('progress', 4, **fields))
                await self.b.on_event(self.event('queue.sync', 3, **fields))
            finally:
                release.set()
                await asyncio.gather(recovering, resync)
        self.wire.request.assert_awaited_once()
        self.assertEqual([p['appliedBroadcastRevision'] for p in self.wire.emitted], [1, 4])
        self.assertEqual(self.b.status()['lastApplied'], 4)
        self.assertEqual(self.b.status()['mirrorTrackId'], 'next')
        self.assertFalse(self.engine.sample['paused'])

    async def test_recovery_ignores_failed_status_from_previous_connection(self):
        await self.b.on_event(self.event('start', 1))
        await self.b.disconnected()
        queried, release = asyncio.Event(), asyncio.Event()
        async def status(action, fields, **kwargs):
            if not queried.is_set():
                queried.set()
                await release.wait()
                raise ProtocolError('connection_lost')
            return {'payload': {'broadcast': {}, 'participantStates': []}}
        self.wire.request = AsyncMock(side_effect=status)
        async with asyncio.timeout(2):
            previous = asyncio.create_task(self.b.recover())
            await queried.wait()
            self.wire.generation += 1
            await self.b.disconnected()
            await self.b.on_event(self.event('resync', 2))
            release.set()
            await previous
        self.assertEqual(self.wire.request.await_count, 2)
        self.assertIsNone(self.b.error)
        self.assertEqual(self.b.status()['lastApplied'], 2)

    async def test_disconnect_error_clears_only_after_confirmed_mirror_recovery(self):
        self.player.broadcast = self.b
        await self.b.on_event(self.event('start', 1))
        self.wire.ready = False
        self.wire.generation += 1
        await self.player.disconnected()
        self.wire.ready = True
        self.assertTrue(await self.b.recover())
        self.assertEqual(self.player.error, 'server_disconnected')
        await self.b.on_event(self.event('resync', 2, lead=-1400))
        self.assertEqual(self.player.error, 'server_disconnected')
        await self.b.on_event(self.event('resync', 3, state='paused', positionMs=28943))
        status = await self.player.cli('status', {})
        self.assertTrue(status['connected'])
        self.assertTrue(status['audio']['paused'])
        self.assertEqual(status['broadcast']['mirrorPositionMs'], 28943)
        self.assertIsNone(status['error'])
        self.player.error = 'audio_unavailable'
        await self.b.on_event(self.event('progress', 4))
        self.assertEqual(self.player.error, 'audio_unavailable')

    async def test_failed_preflight_leaves_no_intent_but_an_unconfirmed_start_is_retried(self):
        self.player.broadcast = self.b
        self.player.executed['state'] = 'playing'
        self.player._report = AsyncMock(side_effect=ProtocolError('canonical_timeout'))
        self.wire.request = AsyncMock(side_effect=ProtocolError('request_timeout'))
        with self.assertRaisesRegex(ProtocolError, 'canonical_timeout'):
            await self.player.cli('broadcast-start', {'participants': ['first']})
        self.wire.request.assert_not_awaited()
        self.assertFalse(self.b.occupied)
        self.player.broadcast = Broadcast(self.player, self.temp.name)
        self.assertFalse(self.player.broadcast.occupied)

        with patch.object(self.player.broadcast, '_persist', side_effect=OSError('disk unavailable')):
            self.player._report = AsyncMock()
            with self.assertRaises(OSError):
                await self.player.cli('broadcast-start', {'participants': ['first']})
        self.wire.request.assert_not_awaited()
        self.assertFalse(self.player.broadcast.occupied)

        self.player._report = AsyncMock()
        params = {'participants': ['other']}
        with self.assertRaisesRegex(ProtocolError, 'request_timeout'):
            await self.player.cli('broadcast-start', params)
        first = self.wire.request.await_args
        self.assertEqual(first.args[0], 'broadcast.start')
        self.player.broadcast = Broadcast(self.player, self.temp.name)
        self.assertTrue(self.player.broadcast.occupied)
        self.wire.request.side_effect = None
        self.wire.request.return_value = {'payload': {'broadcastId': 'group'}}
        await self.player.cli('broadcast-start', params)
        self.assertEqual(self.wire.request.await_args, first)
        self.player._report.assert_awaited_once_with('passive')
        self.assertTrue(self.player.broadcast.is_source('ctx'))

    async def test_competing_source_event_wins_over_a_start_waiting_for_the_player(self):
        self.player.broadcast = self.b
        self.player.executed['state'] = 'playing'
        self.player._report = AsyncMock()
        async with self.player.lock:
            start = asyncio.create_task(self.player.cli('broadcast-start', {'participants': ['first']}))
            await asyncio.sleep(0)
            await self.b.on_event(self.event('start', 1, source=True, playbackContextId='ctx'))
        with self.assertRaisesRegex(BroadcastError, 'broadcast_busy'):
            await start
        self.player._report.assert_not_awaited()
        self.assertEqual(self.b.record['broadcastId'], 'group')

    async def test_invalid_original_sample_never_replaces_the_paused_queue_or_checkpoint(self):
        original_run = self.player.run_id
        for rev, (field, value) in enumerate([
                ('speed', None), ('paused', None), ('position_ms', None),
                ('position_ms', float('nan')), ('speed', 0), ('run_id', 'another')], 1):
            with self.subTest(field=field, value=value), patch.dict(self.engine.sample, {field: value}):
                await self.b.on_event(self.event('start' if rev == 1 else 'progress', rev))
                self.assertEqual(self.wire.emitted[-1]['errorCode'], 'restore_failed')
                self.assertNotIn('original', self.b.record)
                self.assertFalse(self.b.path.exists())
                self.assertEqual(self.player.run_id, original_run)
                self.assertEqual(self.engine.run, original_run)
                self.assertEqual(len(self.engine.loads), 1)
        await self.b.on_event(self.event('progress', 7))
        self.assertEqual(self.wire.emitted[-1]['executionStatus'], 'applied')
        await self.b.on_event(self.event('stop', 8))
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['position_ms'], 980)

    async def test_restart_recovers_legacy_missing_speed_from_the_same_context(self):
        self.wire.canonical['playbackRate'] = 1.5
        await self.b.on_event(self.event('start', 1))
        self.b.record['original']['playbackRate'] = None
        self.b._persist()
        restarted = Broadcast(self.player, self.temp.name)
        await restarted.on_event(self.event('stop', 2))
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
        self.assertFalse(restarted.blocks_core)
        self.assertEqual(self.engine.sample['speed'], 1.5)
        self.assertEqual(self.engine.sample['position_ms'], 980)
        self.assertTrue(self.engine.sample['paused'])

    async def test_progress_closes_measured_drift_and_restores_the_users_rate(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        loop = asyncio.get_running_loop()
        self.engine.seek = AsyncMock(wraps=self.engine.seek)
        revision = 0
        for initial, rate in [(-94, 1.), (-49, 1.25), (65, .75)]:
            revision += 1
            await self.b.on_event(self.event('play', revision, playbackRate=rate))
            error = initial
            pulses = []
            self.engine.seek.reset_mock()

            async def pass_time(waiter, seconds):
                nonlocal error
                waiter.close()
                speed = self.engine.sample['speed']
                self.assertLessEqual(abs(speed / rate - 1), .040001)
                self.assertLessEqual(seconds, .45)
                error += (speed - rate) * seconds * 1000
                pulses.append(seconds)
                raise asyncio.TimeoutError

            for i in range(12):
                stamp += 1000
                revision += 1
                target = 5000 + i * 1000 * rate
                # Position is the IPC midpoint, 60 ms earlier than snapshot completion.
                self.engine.sample.update(position_ms=target + error - 60 * rate,
                    position_sampled_monotonic=loop.time() - .060)
                with patch('asyncio.wait_for', pass_time):
                    await self.b.on_event(self.event('progress', revision, positionMs=target, playbackRate=rate))
                self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], revision)
                self.assertEqual(self.wire.emitted[-1]['playbackRate'], rate)
                self.assertEqual(self.engine.sample['speed'], rate)
                if i == 0:
                    self.assertFalse(pulses)
                if i == 9:
                    count = len(pulses)
            self.assertTrue(pulses)
            self.assertEqual(len(pulses), count)
            self.assertLessEqual(abs(error), 20)
            self.engine.seek.assert_not_awaited()

    async def test_progress_ignores_jitter_and_does_not_exceed_rate_limits(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        loop = asyncio.get_running_loop()
        revision = 0
        for rate, errors in [(1., (55, -55, 55, 12)), (2., (-95, -95)), (.5, (81, 81))]:
            revision += 1
            await self.b.on_event(self.event('play', revision, playbackRate=rate))
            for drift in errors:
                stamp += 1000
                revision += 1
                # Keep the simulated 12 ms drift inside the 20 ms deadband even on a busy host.
                sampled = loop.time()
                self.engine.sample.update(position_ms=500 + drift, position_sampled_monotonic=sampled)
                with patch.object(loop, 'time', return_value=sampled), \
                        patch('asyncio.wait_for', side_effect=AssertionError('unneeded speed change')):
                    await self.b.on_event(self.event('progress', revision, playbackRate=rate))
                self.assertEqual(self.wire.emitted[-1]['executionStatus'], 'applied')
                self.assertEqual(self.engine.sample['speed'], rate)

    async def test_late_progress_leaves_time_to_restore_and_checks_actual_completion(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        loop = asyncio.get_running_loop()
        rate = 1.
        await self.b.on_event(self.event('start', 1, playbackRate=rate))
        run = self.b.run
        for rev, extra_delay in [(2, 0), (4, 240)]:
            stamp += 1000
            self.engine.sample.update(position_ms=410, position_sampled_monotonic=loop.time())
            await self.b.on_event(self.event('progress', rev, playbackRate=rate))
            stamp += 1000
            self.engine.sample.update(position_ms=1210, position_sampled_monotonic=loop.time())
            async def pass_time(waiter, duration):
                nonlocal stamp
                waiter.close()
                self.assertEqual(self.engine.sample['speed'], 1.04)
                self.assertAlmostEqual(duration, .1)
                stamp += round(1000 * duration) + extra_delay
                raise asyncio.TimeoutError
            with patch('asyncio.wait_for', pass_time):
                await self.b.on_event(self.event('progress', rev + 1, lead=-800, playbackRate=rate))
            result = self.wire.emitted[-1]
            self.assertEqual(self.engine.sample['speed'], rate)
            if extra_delay:
                self.assertEqual((result['executionStatus'], result['errorCode']), ('failed', 'effective_at_missed'))
                self.assertEqual(result['lastAppliedBroadcastRevision'], rev)
                self.assertEqual(self.engine.run, run)
                self.assertFalse(self.engine.sample['paused'])
                self.assertIsNone(self.b._previous_progress)
            else:
                self.assertEqual(result['appliedBroadcastRevision'], rev + 1)

    async def test_slow_join_reuses_paused_media_only_on_fresh_progress(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        load = self.engine.load
        async def slow_load(*args, **kwargs):
            nonlocal stamp
            await load(*args, **kwargs)
            stamp += 1615
        self.engine.load = AsyncMock(side_effect=slow_load)
        self.engine.play = AsyncMock(wraps=self.engine.play)
        self.engine.seek = AsyncMock(wraps=self.engine.seek)
        start = self.event('start', 1, lead=250, positionMs=5000, playbackRate=1.)
        start['payload']['serverTimeMs'] = stamp
        await self.b.on_event(start)
        prepared = self.engine.run
        self.assertIsNotNone(prepared)
        await self.b.on_event(self.event('progress', 2, lead=-1200, playbackRate=1.))
        self.assertEqual(len(self.wire.emitted), 2)
        for i, result in enumerate(self.wire.emitted, 1):
            self.assertEqual((result['executionStatus'], result['errorCode']),
                             ('failed', 'effective_at_missed'))
            self.assertEqual((result['failedBroadcastRevision'], result['lastAppliedBroadcastRevision']), (i, 0))
            self.assertNotIn('positionMs', result)
        self.assertEqual(self.b.status()['lastApplied'], 0)
        self.assertNotIn('mirrorState', self.b.status())
        self.assertTrue(self.engine.sample['paused'])
        self.engine.play.assert_not_awaited()
        stamp = 104000
        await self.b.on_event(self.event('progress', 3, lead=-100, positionMs=9000, playbackRate=1.))
        self.engine.load.assert_awaited_once()
        self.engine.seek.assert_awaited_once_with(9100)
        self.engine.play.assert_awaited_once()
        self.assertEqual(self.engine.run, prepared)
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 3)
        self.assertEqual(self.b.status()['mirrorState'], 'playing')
        self.assertIsNone(self.b.error)

    async def test_paused_resync_reuses_prepared_seek_only_after_fresh_delivery(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        load = self.engine.load
        async def slow_load(*args, **kwargs):
            nonlocal stamp
            await load(*args, **kwargs)
            stamp += 2100
        self.engine.load = AsyncMock(side_effect=slow_load)
        self.engine.play = AsyncMock(wraps=self.engine.play)
        self.engine.seek = AsyncMock(wraps=self.engine.seek)
        self.player.error = 'server_disconnected'
        def resync():
            return self.event('resync', 2, state='paused', positionMs=28969, playbackRate=1.)
        first = resync()
        await self.b.on_event(first)
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        self.assertEqual(self.player.error, 'server_disconnected')
        self.assertNotIn('mirrorState', self.b.status())
        prepared = self.engine.run
        self.assertIsNotNone(prepared)
        await self.b.on_event(first)
        self.assertEqual(len(self.wire.emitted), 1)
        retry = resync()
        retry['payload']['deliveryId'] = 'second-attempt'
        await self.b.on_event(retry)
        self.engine.load.assert_awaited_once()
        self.engine.seek.assert_not_awaited()
        self.engine.play.assert_not_awaited()
        self.assertEqual(self.engine.run, prepared)
        self.assertIsNone(self.player.error)
        self.assertEqual(self.wire.emitted[-1]['executionStatus'], 'applied')
        self.assertEqual(self.wire.emitted[-1]['positionMs'], 28969)
        self.assertEqual(self.b.status()['mirrorState'], 'paused')

    async def test_slow_resync_seeks_once_to_position_projected_after_loading(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        load = self.engine.load
        async def slow_load(*args, **kwargs):
            nonlocal stamp
            await load(*args, **kwargs)
            stamp += 720
        self.engine.load = AsyncMock(side_effect=slow_load)
        self.engine.seek = AsyncMock(wraps=self.engine.seek)
        await self.b.on_event(self.event('resync', 2, lead=250, positionMs=2235,
                                         serverUpdatedAtMs=stamp, playbackRate=1.0))
        # mpv.load performs a separate exact seek for every non-zero initial position.
        self.assertEqual(self.engine.load.await_args.kwargs.get('position_ms', 0), 0)
        self.engine.seek.assert_awaited_once_with(2955)
        self.assertEqual(self.wire.emitted[-1]['positionMs'], 2955)
        self.assertFalse(self.engine.sample['paused'])

    async def test_slow_seek_during_join_cannot_reuse_another_occurrence(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        queue = ['mirror', 'mirror']
        await self.b.on_event(self.event('start', 1, queueSongIds=queue, state='paused'))
        run = self.b.run
        seek = self.engine.seek
        async def slow_seek(position):
            nonlocal stamp
            await seek(position)
            stamp += 1200
        self.engine.seek = slow_seek
        await self.b.on_event(self.event('play', 2, queueSongIds=queue, positionMs=4000))
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        self.assertEqual(self.b.run, run)
        self.assertNotIn('mirrorState', self.b.status())
        self.assertTrue(self.engine.sample['paused'])
        self.engine.seek = seek  # Only the first occurrence missed its deadline.
        await self.b.on_event(self.event('playItem', 3, queueSongIds=queue, currentIndex=1))
        self.assertNotEqual(self.b.run, run)
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 3)
        self.assertEqual(self.b.status()['mirrorQueueIndex'], 1)

    async def test_terminal_supersedes_late_join_during_paused_run_check(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1, state='paused'))
        checking, release = asyncio.Event(), asyncio.Event()
        snapshot = self.engine.snapshot
        async def delayed_snapshot():
            checking.set()
            await release.wait()
            return await snapshot()
        self.engine.snapshot = delayed_snapshot
        async with asyncio.timeout(2):
            late = asyncio.create_task(self.b.on_event(self.event('play', 2, lead=-1400)))
            await checking.wait()
            changed = self.b.changed
            stop = asyncio.create_task(self.b.on_event(self.event('stop', 3)))
            await changed.wait()
            release.set()
            await asyncio.gather(late, stop)
        self.assertEqual([p['appliedBroadcastRevision'] for p in self.wire.emitted], [1, 3])
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
        self.assertIsNone(self.b.run)
        self.assertEqual(self.engine.loads[-1][0], 'https://music.test/first')
        self.assertTrue(self.engine.sample['paused'])

    async def test_expired_play_cannot_keep_unverified_paused_media(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1, state='paused'))
        self.engine.sample['run_id'] = 'unrelated'
        await self.b.on_event(self.event('play', 2, lead=-1400))
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        self.assertIsNone(self.b.run)
        self.assertIsNone(self.engine.run)

    async def test_expired_progress_keeps_the_playing_run_until_fresh_delivery(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        await self.b.on_event(self.event('start', 1, positionMs=4000))
        run = self.b.run
        self.engine.stop = AsyncMock(wraps=self.engine.stop)
        self.engine.load = AsyncMock(wraps=self.engine.load)
        self.engine.seek = AsyncMock(wraps=self.engine.seek)
        for revision in (2, 3, 4):
            stamp += 2000
            await self.b.on_event(self.event('progress', revision, lead=-1400))
            failed = self.wire.emitted[-1]
            self.assertEqual((failed['executionStatus'], failed['errorCode'],
                              failed['failedBroadcastRevision'], failed['lastAppliedBroadcastRevision']),
                             ('failed', 'effective_at_missed', revision, 1))
            self.assertNotIn('positionMs', failed)
            self.assertEqual(self.b.status()['mirrorState'], 'playing')
            self.assertEqual(self.b.status()['lastApplied'], 1)
            self.assertEqual(self.engine.run, run)
        self.engine.sample['position_ms'] = 12000
        await self.b.on_event(self.event('progress', 5, positionMs=12000))
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 5)
        self.assertEqual(self.b.status()['lastApplied'], 5)
        self.assertIsNone(self.b.error)
        self.engine.stop.assert_not_awaited()
        self.engine.load.assert_not_awaited()
        self.engine.seek.assert_not_awaited()
        await self.b.on_event(self.event('seek', 6, positionMs=5000))
        self.engine.seek.assert_awaited_once_with(5000)
        await self.b.on_event(self.event('pause', 7, state='paused', positionMs=5000))
        self.assertTrue(self.engine.sample['paused'])

    async def test_expired_progress_for_next_occurrence_cannot_keep_old_audio(self):
        queue = ['mirror', 'mirror']
        await self.b.on_event(self.event('start', 1, queueSongIds=queue))
        await self.b.on_event(self.event('progress', 2, lead=-1400, queueSongIds=queue, currentIndex=1))
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        self.assertIsNone(self.engine.run)
        self.assertNotIn('mirrorState', self.b.status())

    async def test_newer_control_supersedes_expired_progress_during_engine_check(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1))
        run = self.b.run
        checking, release = asyncio.Event(), asyncio.Event()
        snapshot = self.engine.snapshot
        async def delayed_snapshot():
            if not checking.is_set():
                checking.set()
                await release.wait()
                return {'run_id': None}
            return await snapshot()
        self.engine.snapshot = delayed_snapshot
        async with asyncio.timeout(2):
            late = asyncio.create_task(self.b.on_event(self.event('progress', 2, lead=-1400)))
            await checking.wait()
            superseded = self.b.changed
            pause = asyncio.create_task(self.b.on_event(self.event('pause', 3, state='paused')))
            await superseded.wait()
            release.set()
            await asyncio.gather(late, pause)
        self.assertEqual(self.engine.run, run)
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual([p['appliedBroadcastRevision'] for p in self.wire.emitted], [1, 3])
        self.assertIsNone(self.b.error)

    async def test_expired_progress_reports_the_last_confirmed_revision(self):
        self.wire.server_time_ms = lambda: 100000
        await self.b.on_event(self.event('start', 1))
        sending, release, checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
        send = self.wire.send_confirmed
        async def delayed_feedback(action, payload, *args, **kwargs):
            if payload['deliveryId'] == 'progress2':
                sending.set()
                await release.wait()
            return await send(action, payload, *args, **kwargs)
        self.wire.send_confirmed = delayed_feedback
        async with asyncio.timeout(2):
            progress = asyncio.create_task(self.b.on_event(self.event('progress', 2)))
            await sending.wait()
            snapshot = self.engine.snapshot
            async def observed_snapshot():
                checked.set()
                return await snapshot()
            self.engine.snapshot = observed_snapshot
            late = asyncio.create_task(self.b.on_event(self.event('progress', 3, lead=-1400)))
            await checked.wait()
            release.set()
            await asyncio.gather(progress, late)
        failed = self.wire.emitted[-1]
        self.assertEqual((failed['failedBroadcastRevision'], failed['lastAppliedBroadcastRevision']), (3, 2))
        self.assertEqual(self.b.error, 'effective_at_missed')

    async def test_late_final_paused_observation_fails_delivery(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        await self.b.on_event(self.event('start', 1, state='paused'))
        original = self.engine.snapshot
        reads = 0
        async def slow_snapshot():
            nonlocal stamp, reads
            reads += 1
            if reads == 2:
                stamp += 1001
            return await original()
        self.engine.snapshot = slow_snapshot
        await self.b.on_event(self.event('pause', 2, state='paused'))
        result = self.wire.emitted[-1]
        self.assertEqual((result['executionStatus'], result['errorCode']), ('failed', 'effective_at_missed'))
        self.assertEqual(result['lastAppliedBroadcastRevision'], 1)

    async def test_terminal_interrupts_progress_slew_before_feedback(self):
        stamp = 100000
        self.wire.server_time_ms = lambda: stamp
        rate = 1.25
        await self.b.on_event(self.event('start', 1, playbackRate=rate))
        self.engine.sample.update(position_ms=410, position_sampled_monotonic=asyncio.get_running_loop().time())
        await self.b.on_event(self.event('progress', 2, playbackRate=rate))
        entered = asyncio.Event()
        set_speed = self.engine.set_speed
        async def observe(speed):
            await set_speed(speed)
            if speed > rate:
                entered.set()
        self.engine.set_speed = observe
        stamp += 1000
        applying = asyncio.create_task(self.b.on_event(self.event('progress', 3, playbackRate=rate)))
        async with asyncio.timeout(1):
            await entered.wait()
            await self.b.on_event(self.event('stop', 4))
            await applying
        self.assertEqual([p['appliedBroadcastRevision'] for p in self.wire.emitted], [1, 2, 4])
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['speed'], 1.)

    async def test_late_pause_after_eof_keeps_mpv_for_the_next_queue_item(self):
        self.wire.server_time_ms = lambda: 100000
        fake = FakeMpv()
        reader, peer_reader = asyncio.StreamReader(), asyncio.StreamReader()
        writer = MemoryWriter(peer_reader)
        peer = asyncio.create_task(fake.serve(peer_reader, MemoryWriter(reader)))
        engine = MpvPlayer('alsa/test', self.temp.name, timeout=1)
        engine._writer = writer
        engine._generation = 1
        engine._reader_task = asyncio.create_task(engine._read(reader, 1))
        async def close_peer():
            await engine.close()
            await peer
        self.addAsyncCleanup(close_peer)
        self.player.engine = engine
        await engine.load('ordinary', self.player.run_id, 980)
        await engine.set_speed(1.0)

        queue = ['mirror', 'next']
        await self.b.on_event(self.event('start', 118, queueSongIds=queue))
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 118)
        fake.props.pop('time-pos')
        fake.props['idle-active'] = True
        await fake.event('end-file', playlist_entry_id=fake.entry, reason='eof')
        ended = await asyncio.wait_for(engine.events.get(), 1)
        self.assertEqual((ended.kind, ended.run_id), ('eof', self.b.run))
        last_entry = fake.entry
        await self.b.on_event(self.event('progress', 119, lead=-1400, queueSongIds=queue, positionMs=192720))
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        self.assertNotIn('mirrorState', self.b.status())
        self.assertEqual(fake.entry, last_entry)
        await self.b.on_event(self.event('progress', 120, queueSongIds=queue, positionMs=192720))
        self.assertEqual(self.wire.emitted[-1]['executionStatus'], 'failed')
        await self.b.on_event(self.event('pause', 121, state='paused', queueSongIds=queue,
                                         positionMs=192756))
        failed = self.wire.emitted[-1]
        self.assertEqual((failed['deliveryId'], failed['executionStatus'], failed['errorCode']),
                         ('pause121', 'failed', 'execution_failed'))
        self.assertEqual(failed['lastAppliedBroadcastRevision'], 118)
        self.assertFalse(self.player.needs_engine_restart)
        self.assertIs(engine._writer, writer)
        self.assertEqual(fake.entry, last_entry, 'late reports must not reload the ended occurrence')

        fake.props['time-pos'] = 0
        next_item = dict(queueSongIds=queue, currentIndex=1, trackId='next', positionMs=0)
        await self.b.on_event(self.event('queue.sync', 122, state='paused', **next_item))
        await self.b.on_event(self.event('play', 123, **next_item))
        applied = self.wire.emitted[-1]
        self.assertEqual((applied['appliedBroadcastRevision'], applied['trackId'], applied['state']),
                         (123, 'next', 'playing'))
        actual = await engine.snapshot()
        self.assertEqual((actual['run_id'], actual['paused']), (self.b.run, False))
        self.assertNotEqual(actual['run_id'], ended.run_id)
        self.assertIs(engine._writer, writer)

    async def test_participant_recovers_original_on_terminal_even_after_process_restart(self):
        await self.b.on_event(self.event('start', 1))
        self.assertTrue(self.b.blocks_core)
        self.assertEqual(self.wire.emitted[-1]['playbackRate'], 1.25)
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 1)
        self.assertEqual(self.b.status()['mirrorTrackId'], 'mirror')
        self.assertEqual(self.b.status()['mirrorQueueIndex'], 0)
        self.assertEqual(self.b.status()['mirrorState'], 'playing')
        self.assertFalse(self.engine.sample['paused'])
        self.assertEqual(self.player.executed['queueSongIds'], ['first', 'second', 'last'])
        restarted = Broadcast(self.player, self.temp.name)
        self.assertTrue(restarted.blocks_core)
        terminal = self.event('stop', 2)
        await restarted.on_event(terminal)
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
        self.assertEqual(self.engine.loads[-1][0], 'https://music.test/first')
        self.assertEqual(self.engine.sample['position_ms'], 980)
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.engine.sample['speed'], 1.0)
        self.assertFalse(restarted.blocks_core)
        self.assertNotIn('mirrorTrackId', restarted.status())
        await restarted.on_event(terminal)
        self.assertEqual(len(self.wire.emitted), 2)

    async def test_frozen_pair_reuses_session_only_for_the_same_server_account_and_client(self):
        self.wire.server_url, self.wire.username = 'https://music.invalid', 'listener'
        self.b = Broadcast(self.player, self.temp.name)
        await self.b.on_event(self.event('start', 1))
        self.assertEqual(Broadcast.recovery_session(self.temp.name, self.wire.server_url,
            self.wire.username, self.wire.client_id), self.wire.device_session_id)
        self.assertIsNone(Broadcast.recovery_session(self.temp.name, self.wire.server_url,
            'another-user', self.wire.client_id))
        self.wire.device_session_id = 'intentionally-replaced-pair'
        replacement = Broadcast(self.player, self.temp.name)
        self.assertFalse(replacement.blocks_core)
        self.assertFalse(await replacement.recover())

    async def test_explicit_play_and_seek_can_reopen_the_same_ended_occurrence(self):
        await self.b.on_event(self.event('start', 1))
        for revision, action in [(2, 'seek'), (3, 'play')]:
            self.engine.eof_run_id = self.b.run
            self.engine.sample.update(run_id=None, position_ms=None)
            await self.b.on_event(self.event(action, revision, positionMs=0))
            self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], revision)
            self.assertNotEqual(self.b.run, self.engine.eof_run_id)
            self.assertEqual(self.b.run, self.engine.run)

    async def test_next_occurrence_of_same_song_loads_a_new_run_after_eof(self):
        queue = ['mirror', 'mirror']
        await self.b.on_event(self.event('start', 1, queueSongIds=queue))
        ended = self.b.run
        self.engine.eof_run_id = ended
        self.engine.run = None
        self.engine.sample.update(run_id=None, position_ms=None)
        await self.b.on_event(self.event('queue.sync', 2, queueSongIds=queue, currentIndex=1,
                                         state='paused', positionMs=0))
        applied = self.wire.emitted[-1]
        self.assertEqual((applied['executionStatus'], applied.get('queueIndex')), ('applied', 1))
        self.assertNotEqual(self.b.run, ended)
        self.assertEqual(self.b.run, self.engine.run)

    async def test_same_revision_late_delivery_cannot_replace_the_newer_resync_attempt(self):
        first = self.event('start', 1)
        await self.b.on_event(first)
        new = self.event('resync', 1)
        await self.b.on_event(new)
        await self.b.on_event(first)
        self.assertEqual([v['deliveryId'] for v in self.wire.emitted], ['start1', 'resync1'])

    async def test_rejected_feedback_releases_the_next_delivery_immediately(self):
        send = self.wire.send_confirmed
        rejected_sent = asyncio.Event()
        async def reject_first(action, payload, confirmation_action, predicate):
            if payload['deliveryId'] == 'start1':
                message = {'action': 'broadcast.feedback.rejected', 'payload': payload}
                for expected, match, future in self.wire.waiters:
                    if expected == message['action'] and match(message):
                        future.set_result(message)
                        rejected_sent.set()
                await asyncio.Future()
            return await send(action, payload, confirmation_action, predicate)
        self.wire.send_confirmed = reject_first
        async with asyncio.timeout(1):
            await self.b.on_event(self.event('start', 1))
            await rejected_sent.wait()
            await self.b.on_event(self.event('resync', 1))
        self.assertEqual(self.wire.emitted[-1]['deliveryId'], 'resync1')
        self.assertEqual(self.wire.emitted[-1]['clientSeq'], 2)

    async def test_terminal_preempts_future_play_and_late_start_cannot_restart_it(self):
        start = self.event('start', 1, lead=500)
        play = asyncio.create_task(self.b.on_event(start))
        async with asyncio.timeout(1):
            while self.b.run is None:
                await asyncio.sleep(0)
        await self.b.on_event(self.event('stop', 2))
        await play
        await self.b.on_event(start)
        self.assertTrue(self.engine.sample['paused'])
        self.assertEqual(self.engine.loads[-1][0], 'https://music.test/first')
        self.assertEqual([p.get('appliedBroadcastRevision') for p in self.wire.emitted], [2])

    async def test_missed_delivery_never_plays_and_terminal_uses_newer_canonical(self):
        play = AsyncMock(wraps=self.engine.play)
        self.engine.play = play
        await self.b.on_event(self.event('start', 1, lead=-3000))
        self.assertEqual(self.wire.emitted[-1]['errorCode'], 'effective_at_missed')
        play.assert_not_awaited()
        self.wire.canonical.update(queueSongIds=['new'], trackId='new', currentIndex=0, state='paused',
                                   version=2, queueRevision=2, controlVersion=2, positionMs=33)
        await self.b.on_event(self.event('stop', 2))
        self.assertEqual(self.engine.loads[-1][0], 'https://music.test/new')
        self.assertEqual(self.player.applied, 2)

    async def test_compact_terminal_recovers_stopped_without_play(self):
        self.player.executed['state'] = self.wire.canonical['state'] = 'stopped'
        await self.b.on_event(self.event('start', 1))
        restore = {'type': 'event', 'action': 'broadcast.restore', 'payload': {
            'playbackContextId': 'source', 'broadcastId': 'group', 'deliveryId': 'compact',
            'deviceSessionId': self.wire.device_session_id, 'terminalBroadcastRevision': 3,
            'suspendedPlaybackContextId': 'ctx', 'suspendedEpoch': 1, 'suspendedControlVersion': 0,
            'lastAppliedBroadcastRevision': 1, 'queueIndex': 0, 'trackId': 'mirror',
            'state': 'stopped', 'positionMs': 500, 'playbackRate': 1.25}}
        await self.b.on_event(restore)
        self.assertEqual(self.player.executed['state'], 'stopped')
        self.assertIsNone(self.engine.run)
        self.assertEqual(self.wire.emitted[-1]['appliedBroadcastRevision'], 3)
        self.assertTrue(self.wire.emitted[-1]['restoreCompleted'])
