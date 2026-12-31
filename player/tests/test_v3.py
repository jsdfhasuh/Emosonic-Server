"""R6.1 speaker execution over a deterministic mpv double and scoped, real queue files."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from emosonic_player.errors import PlaybackError
from emosonic_player.playback import Player, pair
from emosonic_player.protocol import ProtocolClient, ProtocolError
from emosonic_player.queue_v3 import continuation, edit, empty, validate


EXAMPLES = json.loads((Path(__file__).resolve().parents[2] / 'specs' /
                       'emosonic_v3_examples.json').read_text(encoding='utf-8'))
SNAPSHOT = EXAMPLES['snapshot']
NOW = SNAPSHOT['sampledAtServerMs']
GROUP = EXAMPLES['group']
MEMBER = GROUP['members'][0]


class Engine:
    def __init__(self):
        self.events = asyncio.Queue()
        self.process_generation = 1
        self.actual = dict(run_id=None, paused=True, position_ms=0, volume=37, muted=False,
                           buffering=False, duration_ms=180000)
        self.plays = 0
        self.loads = []
        self.speed = 1

    async def start(self):
        pass

    async def close(self):
        pass

    async def snapshot(self):
        return dict(self.actual)

    async def load(self, url, run, position):
        self.actual.update(position_ms=position, run_id=run, paused=True)
        self.loads.append(url)

    async def seek(self, position):
        self.actual['position_ms'] = position

    async def set_speed(self, speed):
        self.speed = speed

    async def set_volume(self, value):
        self.actual['volume'] = value

    async def play(self):
        self.plays += 1
        self.actual['paused'] = False

    async def pause(self):
        self.actual['paused'] = True

    async def stop(self):
        self.actual.update(run_id=None, paused=True)

    async def eof(self, run):
        await self.events.put(SimpleNamespace(kind='eof', run_id=run, process_generation=1))
        await asyncio.sleep(0)


def queue_state():
    return {k: deepcopy(SNAPSHOT[k]) for k in empty()}


class QueueTests(unittest.TestCase):
    def test_registration_requires_all_six_negotiated_capabilities_and_provenance(self):
        client = ProtocolClient('https://speaker.test', 'test', 'fixture', 'phone', 'session-phone', 'box')
        packet = dict(payload=EXAMPLES['registerAck'], connectionNonce='current', connectionEpoch=3)
        client._register(packet)
        self.assertEqual(client.nonce, 'current')
        caps = dict(EXAMPLES['registerAck']['negotiatedCapabilities'], canSyncPlay=False)
        client._register(dict(packet, payload=dict(packet['payload'], negotiatedCapabilities=caps)))
        self.assertFalse(client.capabilities['canSyncPlay'])
        for extra in [dict(protocolVersion='2.12.0'), dict(clientId='stale'), dict(action='device.list'),
                      dict(negotiatedCapabilities={}), dict(unknown=True),
                      dict(negotiatedCapabilities=dict(caps, canPlay=False)),
                      dict(negotiatedCapabilities=dict(caps, canSyncPlay=0))]:
            with self.assertRaises(ProtocolError):
                client._register(dict(packet, payload=dict(packet['payload'], **extra)))
        with self.assertRaises(ProtocolError):
            client._register(dict(packet, connectionEpoch=False))

    def test_occurrence_queue_survives_reorder_shuffle_and_remove(self):
        queue = edit(SNAPSHOT, 'queue.reorder', EXAMPLES['reorder'])
        self.assertEqual(queue['originalItemIds'], ['a1', 'a2', 'b'])
        queue = edit(queue, 'playback.setMode', {'shuffle': True})
        queue = edit(queue, 'playback.setMode', {'shuffle': False})
        self.assertEqual(queue['currentIndex'], 1)
        self.assertEqual(edit(queue, 'queue.remove', dict(itemId='a2'))['currentItemId'], 'b')
        self.assertEqual(edit(queue, 'queue.remove', dict(itemId='a1'))['currentItemId'], 'a2')
        with self.assertRaises(PlaybackError):
            edit(queue, 'queue.insertNext', dict(songIds=['A'], currentItemId='a1'))
        with self.assertRaises(PlaybackError):
            validate(dict(queue, originalItemIds=['a1', 'a1', 'b']))

    def test_empty_append_selects_but_does_not_autoplay(self):
        queue = edit(empty(), 'queue.append', {'songIds': ['A', 'A']})
        self.assertEqual((queue['currentIndex'], queue['playbackStatus']), (0, 'paused'))
        self.assertEqual(len(set(queue['originalItemIds'])), 2)

    def test_clear_mode_binds_occurrence_only_for_keep_current(self):
        keep = edit(SNAPSHOT, 'queue.clear', EXAMPLES['keep'])
        self.assertEqual((keep['originalItemIds'], keep['positionMs']), (['a2'], 74000))
        advanced = edit(SNAPSHOT, 'playback.next', {}, natural=True)
        self.assertEqual(advanced['intentRev'], SNAPSHOT['intentRev'])
        with self.assertRaises(PlaybackError):
            edit(advanced, 'queue.clear', EXAMPLES['keep'])
        self.assertEqual(edit(advanced, 'queue.clear', dict(mode='all', queueRev=9))['playbackStatus'], 'idle')

    def test_continuation_repeats_one_and_traverses_tail_without_inventing_duration(self):
        tail = dict(SNAPSHOT, positionMs=178000)
        next_song = continuation(tail, 2500)
        self.assertEqual((next_song['currentItemId'], next_song['positionMs']), ('a1', 500))
        self.assertEqual(continuation(dict(tail, repeatMode='one'), 2500)['currentItemId'], 'a2')
        self.assertEqual(continuation(dict(tail, playbackStatus='paused'), 2500)['positionMs'], 178000)
        with self.assertRaises(PlaybackError):
            continuation(dict(tail, repeatMode='off'), 2500)
        with self.assertRaises(PlaybackError):
            continuation(dict(tail, queue=[dict(i, durationMs=None) for i in tail['queue']]), 2500)


class SpeakerTests(unittest.IsolatedAsyncioTestCase):
    def speaker(self, me=None, user='alice'):
        me = pair(me or EXAMPLES['register'])
        engine = Engine()
        wire = SimpleNamespace(server_url='https://example.test', username=user,
                               identity=me, client_id=me['clientId'], device_session_id=me['deviceSessionId'],
                               ready=True, generation=1, server_time_ms=lambda: NOW, request=AsyncMock())
        media = SimpleNamespace(stream_url=lambda song: 'fixture/' + song, get=AsyncMock())
        player = Player(wire, engine, media, self.root)
        self.addAsyncCleanup(player.close)
        return player

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    async def execute(self, player, action, p, elapsed=0):
        return await player._execute(action, p, player.wire.generation, time.monotonic()-elapsed, player.selection)

    async def test_remote_playback_and_release_report_once_through_command_result(self):
        player = self.speaker()
        target = dict(player.me, kind='device')
        source = pair(MEMBER)
        for index, action in enumerate(['queue.playNow', 'playback.pause', 'handoff.release']):
            payload = dict(commandId=f'cmd-{index}', source=source, target=target)
            if action == 'queue.playNow':
                payload.update(songIds=['A', 'B'], startIndex=0)
            if action == 'handoff.release':
                payload.update(queueRev=player.state['queueRev'], intentRev=player.state['intentRev'],
                               handoffId='test-transfer')
            await player.on_event(dict(action=action, type='command', payload=payload))
            while player.tasks:
                await asyncio.gather(*player.tasks)
            player.wire.request.assert_awaited_once()
            name, result, kind = player.wire.request.await_args.args
            self.assertEqual((name, result['success'], kind), ('command.result', True, 'event'))
            self.assertEqual(result['snapshot']['commandId'], payload['commandId'])
            self.assertEqual(result['snapshot']['queue'], player.state['queue'])
            self.assertEqual(result['snapshot']['stateSeq'], index + 1)
            player.wire.request.reset_mock()
        self.assertEqual(player.state['playbackStatus'], 'idle')

    async def test_cli_natural_advance_and_failed_clear_keep_authoritative_reports(self):
        player = self.speaker()
        await player.cli('play', {'song': 'A'})
        await player.apply('queue.append', dict(songIds=['B']))
        await player.apply('playback.next', {}, natural=True)
        with patch.object(player, 'save', return_value='failed'):
            _, result = await self.execute(player, 'queue.clear', dict(
                commandId='failed-clear', target=dict(player.me, kind='device'), source=pair(MEMBER),
                queueRev=player.state['queueRev'], mode='all'))
        self.assertFalse(result['success'])
        self.assertEqual(result['code'], 'storage_failed')
        while player.tasks:
            await asyncio.gather(*player.tasks)
        calls = [call.args for call in player.wire.request.await_args_list]
        self.assertEqual([name for name, _, _ in calls], ['device.state.report'] * 4)
        self.assertEqual([report['currentIndex'] for _, report, _ in calls], [0, 0, 1, -1])
        self.assertEqual(calls[-1][1]['commandId'], 'failed-clear')

    async def test_local_eof_and_cli_ignore_disconnect_and_stale_runs(self):
        player = self.speaker()
        player.wire.ready = False
        player._spawn(player._engine_events())
        await player.cli('play', {'song': 'A'})
        await player.apply('queue.append', dict(songIds=['B']))
        current = player.run_id
        await player.disconnected()
        await player.engine.eof('stale')
        self.assertEqual(player.run_id, current)
        intent = player.state['intentRev']
        await player.engine.eof(current)
        self.assertEqual(player.state['currentIndex'], 1)
        self.assertEqual(player.state['intentRev'], intent)
        self.assertEqual(player.engine.loads, ['fixture/A', 'fixture/B'])
        await player.engine.eof(player.run_id)
        self.assertEqual(player.state['playbackStatus'], 'stopped')
        player.wire.request.assert_not_awaited()

    async def test_handoff_deadline_and_state_persist_before_success(self):
        player = self.speaker()
        player.wire.server_time_ms = lambda: NOW+300
        _, late = await self.execute(player, 'handoff.play', EXAMPLES['play'], 8.01)
        self.assertFalse(late['success'])
        self.assertEqual(player.engine.plays, 0)
        name, result = await self.execute(player, 'handoff.play', EXAMPLES['play'], 7.9)
        self.assertEqual((name, result['success'], result['saveResult']), ('handoff.complete', True, 'written'))
        self.assertEqual(result['snapshot']['volume'], 37)
        self.assertEqual(result['positionMs'], 74300)
        self.assertEqual(player.save(), 'equivalent')
        self.assertEqual(self.speaker().state['playbackStatus'], 'paused')
        self.assertEqual(self.speaker(user='other').state, empty())

    async def test_uncalibrated_handoff_uses_receipt_time_and_reports_a_zero_anchor(self):
        player = self.speaker()
        player.wire.server_time_ms = lambda: None
        self.assertEqual(player.snapshot()['sampledAtServerMs'], 0)
        self.assertEqual(player.snapshot(progress=True)['sampledAtServerMs'], 0)
        with patch('emosonic_player.playback.time', SimpleNamespace(monotonic=lambda: 107.9)):
            _, result = await player._execute('handoff.play', EXAMPLES['play'],
                                              player.wire.generation, 100, player.selection)
        self.assertTrue(result['success'])
        self.assertEqual(result['snapshot']['sampledAtServerMs'], 0)
        self.assertEqual(result['positionMs'], 81900)
        self.assertEqual(player.engine.plays, 1)

    async def test_handoff_rechecks_local_deadline_after_loading(self):
        player = self.speaker()
        original = player.engine.load

        async def delayed(*args):
            await original(*args)
            await asyncio.sleep(.03)

        player.engine.load = delayed
        _, reply = await self.execute(player, 'handoff.play', EXAMPLES['play'], 7.99)
        self.assertFalse(reply['success'])
        self.assertEqual(player.engine.plays, 0)

    async def test_duplicate_deliveries_play_once(self):
        player = self.speaker()
        message = dict(action='handoff.play', type='command', payload=EXAMPLES['play'])
        await player.on_event(message)
        await player.on_event(message)
        while player.tasks:
            await asyncio.gather(*player.tasks)
        self.assertEqual(player.engine.plays, 1)
        replies = [call.args[1] for call in player.wire.request.await_args_list if call.args[0] == 'handoff.complete']
        self.assertEqual(len(replies), 2)
        self.assertEqual(*replies)

    async def test_handoff_incomplete_save_and_skipped_save_never_release(self):
        for status in ['skipped', 'failed']:
            with self.subTest(status=status):
                player = self.speaker(user=status)
                with patch.object(player, 'save', return_value=status):
                    _, result = await self.execute(player, 'handoff.play', EXAMPLES['play'])
                self.assertFalse(result['success'])
                self.assertTrue(result['playing'])
                self.assertEqual(result['saveResult'], 'failed')

    async def test_release_accepts_natural_but_rejects_manual_transition(self):
        player = self.speaker(SNAPSHOT)
        player.state = edit(queue_state(), 'playback.next', {})
        _, reply = await self.execute(player, 'handoff.release', EXAMPLES['release'])
        self.assertFalse(reply['success'])
        player.state = edit(queue_state(), 'playback.next', {}, natural=True)
        _, reply = await self.execute(player, 'handoff.release', EXAMPLES['release'])
        self.assertTrue(reply['success'])
        self.assertEqual(player.storage.read()['saved']['queue'], [])

    async def test_departure_pause_requires_original_playback(self):
        player = self.speaker(SNAPSHOT)
        player.state = queue_state()
        pause = dict(EXAMPLES['release'], offerId='offer', currentItemId='a2')
        for stale in [dict(queueRev=8), dict(intentRev=11), dict(currentItemId='a1')]:
            _, result = await self.execute(player, 'playback.pause', dict(pause, **stale))
            self.assertFalse(result['success'])
        player.group = GROUP
        self.assertFalse((await self.execute(player, 'playback.pause', pause))[1]['success'])
        player.group = None
        self.assertTrue((await self.execute(player, 'playback.pause', pause))[1]['success'])
        self.assertEqual(player.state['playbackStatus'], 'paused')

    async def prepare(self):
        player = self.speaker(MEMBER)
        await player.apply('queue.append', dict(songIds=['personal']))
        payload = dict(GROUP, membershipId='m2', snapshot=SNAPSHOT, effectiveAtServerMs=NOW+20)
        _, result = await self.execute(player, 'sync.prepare', payload)
        self.assertTrue(result['success'])
        view = dict(groups=[GROUP], revision=1, complete=True, retentions=[], pending=[])
        await player.membership(view)
        return player, payload, view

    async def test_partial_heartbeat_cannot_replace_anchor_or_resurrect_old_membership(self):
        player, payload, view = await self.prepare()
        player._sync(payload)
        scheduled = player.scheduled
        player._sync(dict(payload, snapshot=EXAMPLES['progress']))
        player._sync(dict(payload, membershipId='old', snapshot=dict(SNAPSHOT, stateSeq=50)))
        self.assertIs(player.scheduled, scheduled)
        await scheduled
        self.assertEqual(player.engine.plays, 1)
        intent = player.state['intentRev']
        heartbeat = dict(EXAMPLES['progress'], stateSeq=48, positionMs=80000)
        player._sync(dict(payload, snapshot=heartbeat, effectiveAtServerMs=NOW))
        await player.scheduled
        self.assertEqual(player.state['intentRev'], intent)
        self.assertEqual(player.engine.actual['position_ms'], 80000)
        await player.membership(dict(view, revision=2, groups=[]))
        self.assertEqual(player.state['queue'][0]['songId'], 'personal')
        self.assertEqual(player.state['playbackStatus'], 'paused')
        await player.membership(view)
        self.assertIsNone(player.group)

    async def test_small_drift_only_changes_transient_speed_and_large_drift_seeks(self):
        player, payload, _ = await self.prepare()
        player._sync(payload)
        await player.scheduled
        intent = player.state['intentRev']
        rate, position = SNAPSHOT['playbackRate'], SNAPSHOT['positionMs']
        for seq, (error, delta) in enumerate(((90, .02), (-220, -.04), (30, 0), (251, 0)), 60):
            heartbeat = dict(EXAMPLES['progress'], stateSeq=seq, positionMs=position+error)
            player._sync(dict(payload, snapshot=heartbeat, effectiveAtServerMs=NOW))
            await player.scheduled
            self.assertEqual(player.engine.speed, rate+delta)
            self.assertEqual(player.state['playbackRate'], rate)
            self.assertEqual(player.state['intentRev'], intent)
            self.assertEqual(player.engine.actual['position_ms'], position+(error if error == 251 else 0))
            self.assertEqual(len(player.engine.loads), 1)

    async def test_member_plan_coexists_with_progress_and_correctly_handles_cancel_and_confirmation(self):
        player, payload, _ = await self.prepare()
        player._sync(payload)
        await player.scheduled
        basis = {key: SNAPSHOT[key] for key in ('intentRev', 'queueRev', 'currentItemId')}
        prediction = dict(SNAPSHOT, intentRev=13, playbackStatus='paused', sampledAtServerMs=NOW+20)
        plan = dict(payload, planId='pause', basis=basis, snapshot=prediction)
        player._sync(plan)
        scheduled = player.scheduled
        player._sync(dict(payload, snapshot=EXAMPLES['progress']))
        self.assertIs(scheduled, player.scheduled)
        self.assertFalse(player.engine.actual['paused'])
        await player.on_event(dict(action='sync.plan.cancel', payload=dict(plan, membershipId='old')))
        self.assertIsNotNone(player.pending)
        await player.on_event(dict(action='sync.plan.cancel', payload=plan))
        player._sync(plan)
        self.assertIsNone(player.pending)
        await scheduled
        self.assertFalse(player.engine.actual['paused'])
        player._sync(dict(plan, planId='pause2'))
        self.assertFalse(player.engine.actual['paused'])
        await player.scheduled
        self.assertTrue(player.engine.actual['paused'])
        intent = player.state['intentRev']
        player._sync(dict(payload, snapshot=dict(prediction, stateSeq=52)))
        await player.scheduled
        self.assertEqual(player.state['intentRev'], intent)
        self.assertEqual(len(player.engine.loads), 1)

    async def test_early_timer_wakeup_cannot_fire_a_group_pause_before_its_deadline(self):
        player = self.speaker(GROUP['leader'])
        player.group = GROUP
        player.state = queue_state()
        await player._load(player.state, lambda: None)
        basis = {key: player.state[key] for key in ('intentRev', 'queueRev', 'currentItemId')}
        command = dict(target=dict(kind='group', groupId=GROUP['groupId'], groupRev=GROUP['groupRev']),
                       source=pair(MEMBER), effectiveAtServerMs=NOW+65, basis=basis,
                       planId='early-wake', commandId='pause')
        elapsed, waits = 0, []

        async def wake(delay):
            nonlocal elapsed
            self.assertFalse(player.engine.actual['paused'])
            waits.append(round(delay*1000))
            self.assertLessEqual(len(waits), 2)
            elapsed = .062 if len(waits) == 1 else .065

        with patch('emosonic_player.playback.time', SimpleNamespace(monotonic=lambda: elapsed)), \
                patch('emosonic_player.playback.asyncio.sleep', new=wake):
            _, result = await self.execute(player, 'playback.pause', command)
        self.assertTrue(result['success'])
        self.assertTrue(player.engine.actual['paused'])
        self.assertEqual(waits, [65, 3])

    async def test_leader_waits_without_blocking_volume_and_rechecks_cancel_and_intent(self):
        player = self.speaker(GROUP['leader'])
        player.group = GROUP
        player.state = queue_state()
        await player._load(player.state, lambda: None)
        plan = dict(target=dict(kind='group', groupId=GROUP['groupId'], groupRev=GROUP['groupRev']),
                    source=pair(MEMBER), effectiveAtServerMs=NOW+20)
        for index in range(3):
            basis = {key: player.state[key] for key in ('intentRev', 'queueRev', 'currentItemId')}
            command = dict(plan, basis=basis, planId=f'pause{index}', commandId=f'cmd{index}')
            task = asyncio.create_task(self.execute(player, 'playback.pause', command))
            await asyncio.sleep(0)
            async with player.lock:
                await player.apply('device.volume.set', dict(volume=60))
                self.assertFalse(player.engine.actual['paused'])
                if index == 0:
                    await player.on_event(dict(action='sync.plan.cancel', payload=dict(GROUP, planId='pause0')))
                if index == 1:
                    await player.apply('queue.playItem', dict(itemId=SNAPSHOT['currentItemId']))
            _, result = await task
            self.assertEqual(result['success'], index == 2)
            self.assertEqual(player.engine.actual['paused'], index == 2)

    async def test_newer_pause_seek_selection_or_replay_supersedes_member_start(self):
        for index, change in enumerate([dict(playbackStatus='paused'), dict(positionMs=32000),
                                        dict(currentItemId='a1', currentIndex=0, positionMs=0), dict(positionMs=0)]):
            player, payload, _ = await self.prepare()
            paused = dict(SNAPSHOT, playbackStatus='paused')
            player._sync(dict(payload, snapshot=paused))
            await player.scheduled
            basis = {key: SNAPSHOT[key] for key in ('intentRev', 'queueRev', 'currentItemId')}
            plan = dict(payload, basis=basis, planId=f'start{index}',
                        snapshot=dict(SNAPSHOT, intentRev=13, sampledAtServerMs=NOW+20))
            player._sync(plan)
            scheduled = player.scheduled
            replacement = dict(SNAPSHOT, stateSeq=48, intentRev=13, **change)
            player._sync(dict(payload, snapshot=replacement, effectiveAtServerMs=NOW))
            player._sync(plan)
            await asyncio.gather(scheduled, player.scheduled)
            for key in ('currentItemId', 'playbackStatus', 'positionMs'):
                self.assertEqual(player.state[key], replacement[key])
            self.assertEqual(player.engine.plays, int(replacement['playbackStatus'] == 'playing'))

    async def test_failed_preview_does_not_replace_authoritative_baseline(self):
        player, payload, _ = await self.prepare()
        player._sync(payload)
        await player.scheduled
        basis = {key: SNAPSHOT[key] for key in ('intentRev', 'queueRev', 'currentItemId')}
        plan = dict(payload, basis=basis, planId='failed', snapshot=dict(SNAPSHOT, intentRev=13, playbackStatus='paused'))
        player._sync(plan)
        await player.scheduled
        self.assertTrue(player.engine.actual['paused'])
        self.assertEqual(player.last_sync[1]['intentRev'], basis['intentRev'])
        player._cancel(plan)
        player._sync(dict(payload, snapshot=dict(SNAPSHOT, stateSeq=70)))
        await player.scheduled
        self.assertFalse(player.engine.actual['paused'])
        self.assertEqual(len(player.engine.loads), 1)

    async def test_promotion_and_retention_match_the_membership_and_operation(self):
        player, payload, view = await self.prepare()
        player._sync(payload)
        await player.scheduled
        intent = player.state['intentRev']
        _, reply = await self.execute(player, 'sync.promote', dict(payload, operationId='h3'))
        self.assertTrue(reply['success'])
        self.assertEqual(reply['snapshot']['intentRev'], intent+1)
        keep = EXAMPLES['retention']
        await player.membership(dict(view, groups=[], revision=2, retentions=[dict(keep, operationId='old')], pending=['h3']))
        self.assertIsNotNone(player.backup)
        await player.membership(dict(view, groups=[], revision=3, retentions=[keep]))
        self.assertIsNone(player.backup)
        self.assertEqual(player.storage.read()['saved']['currentItemId'], 'a2')

    async def test_offline_leave_recovers_paused_and_resends_only_matching_membership(self):
        player, _, view = await self.prepare()
        player.wire.ready = False
        await player.cli('sync-leave', {})
        self.assertEqual(player.storage.read()['saved']['queue'][0]['songId'], 'personal')
        self.assertEqual(player.state['playbackStatus'], 'paused')
        player.wire.ready = True
        await player.membership(dict(view, revision=2))
        await asyncio.sleep(0)
        self.assertIsNone(player.group)
        requests = [c.args[1] for c in player.wire.request.await_args_list if c.args[0]=='sync.leave']
        self.assertEqual(requests[0]['member'], MEMBER)
        await player.membership(dict(view, revision=3, groups=[]))
        self.assertIsNone(player.exit)
