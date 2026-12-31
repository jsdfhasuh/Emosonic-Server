import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from emosonic_player.protocol import CAPABILITIES, HEARTBEAT_INTERVAL_SECONDS, ProtocolClient, ProtocolError


class Socket:
    def __init__(self):
        self.handlers = {}
        self.connected = False
        self.messages = []
        self.suppress = False
        self.bad_registration = False
        self.restore_extension = True
        self.ping_seen = asyncio.Event()
        self.pong_nonce = 'nonce'

    def on(self, event, handler, namespace):
        self.handlers[event] = handler

    async def connect(self, url, **kwargs):
        self.kwargs = kwargs
        self.connected = True

    async def disconnect(self):
        self.connected = False
        await self.handlers['disconnect']()

    async def emit(self, event, data, namespace):
        self.messages.append(data)
        if self.suppress:
            return
        action = data['action']
        payload = {'action': action}
        reply = {'type': 'system', 'action': 'system.ack',
                 'requestId': data['requestId'], 'payload': payload}
        if action == 'auth.login':
            payload['authenticated'] = True
        elif action == 'device.register':
            if 'handoffRestoreVersion' in data['payload']:
                if not self.restore_extension:
                    reply.update(action='system.error', payload={'action': action, 'code': 'bad_request'})
                    await self.handlers['message'](reply)
                    return
                payload['handoffRestoreVersion'] = 1
            payload.update(clientId='wrong' if self.bad_registration else 'box',
                           deviceSessionId='instance', negotiatedCapabilities=dict(CAPABILITIES),
                           strictV2={'protocolVersion': '2.12.0',
                                     'connectionNonce': 'nonce',
                                     'connectionEpoch': 1, 'schemaHash': 'irrelevant'})
            reply.update(connectionNonce='nonce', connectionEpoch=1)
        else:
            reply.update(connectionNonce='nonce', connectionEpoch=1)
            if action == 'system.ping':
                reply['action'] = 'system.pong'
                reply['payload'] = {'serverTimeMs': 100000}
                reply['connectionNonce'] = self.pong_nonce
                self.ping_seen.set()
        await self.handlers['message'](reply)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_offer_is_negotiated_per_physical_registration(self):
        self.client.offer_handoff_restore = True
        await self.client.connect()
        self.assertTrue(self.client.handoff_restore)
        await self.client.close()
        self.assertFalse(self.client.handoff_restore)
        self.socket.restore_extension = False
        with self.assertRaisesRegex(ProtocolError, "bad_request"):
            await self.client.connect()
        self.assertFalse(self.client.ready)
        self.assertFalse(self.client.handoff_restore)
        requests = [m['payload'] for m in self.socket.messages if m['action'] == 'device.register']
        self.assertEqual([r.get('handoffRestoreVersion') for r in requests], [None, 1, 1])
        self.assertTrue(all(r["protocolVersion"] == "2.12.0" for r in requests))

    async def asyncSetUp(self):
        self.socket = Socket()
        self.client = ProtocolClient('https://example.test', 'user', 'secret', 'box',
                                     'instance', 'Speaker', socket_factory=lambda: self.socket,
                                     timeout=0.05)
        await self.client.connect()

    async def asyncTearDown(self):
        await self.client.close()

    def event(self, action='queue.context.sync', **payload):
        return {'type': 'state', 'action': action, 'payload': payload,
                'connectionNonce': 'nonce', 'connectionEpoch': 1}

    async def test_register_and_clock(self):
        self.assertTrue(self.client.ready)
        self.assertEqual(self.socket.kwargs['socketio_path'], 'emo/ws')
        self.assertEqual(self.socket.messages[1]['payload']['roles'], ['player', 'controller'])
        self.assertEqual(self.socket.messages[1]['payload']['capabilities'], CAPABILITIES)
        self.assertLess(abs(self.client.server_time_ms() - 100000), 100)

    async def test_server_can_negotiate_core_without_synchronization(self):
        envelope = {'payload': {'action': 'device.register', 'clientId': 'box',
            'deviceSessionId': 'instance', 'strictV2': {'protocolVersion': '2.12.0',
            'connectionEpoch': 1, 'connectionNonce': 'nonce'},
            'negotiatedCapabilities': dict(CAPABILITIES, supportsFollow=False,
                supportsBroadcast=False, effectiveAtPlayback=False, playbackPrepare=False)}}
        self.client._validate_registration(envelope)
        self.assertTrue(self.client.negotiated['canPlay'])
        self.assertFalse(self.client.negotiated['supportsFollow'])
        for version in ('2.9.0', '2.10.0', '2.11.0', '2.13.0'):
            envelope['payload']['strictV2']['protocolVersion'] = version
            with self.assertRaisesRegex(ProtocolError, "registration_mismatch"):
                self.client._validate_registration(envelope)

    async def test_idle_heartbeat_and_reconnect_after_losing_registration(self):
        await self.client.close()
        lost = asyncio.Event()
        self.client.on_disconnect = AsyncMock(side_effect=lost.set)
        with patch('emosonic_player.protocol.HEARTBEAT_INTERVAL_SECONDS', .01):
            await self.client.connect()
            self.socket.ping_seen.clear()
            await asyncio.wait_for(self.socket.ping_seen.wait(), 1)
            self.assertTrue(self.client.ready)
            previous_generation = self.client.generation
            old_receiver = self.socket.handlers['message']

            # A live transport can lose its registration. A pong without
            # current provenance must not keep the authority online.
            self.socket.pong_nonce = None
            waiting = self.client.expect_event('queue.context.sync', timeout=1)
            await asyncio.wait_for(lost.wait(), 1)
            self.assertFalse(self.client.ready)
            self.assertIsNone(self.client.nonce)
            with self.assertRaisesRegex(ProtocolError, 'connection_lost'):
                await waiting
            self.client.on_disconnect.assert_awaited_once()

            self.socket = Socket()
            await self.client.connect()
            self.assertTrue(self.client.ready)
            self.assertGreater(self.client.generation, previous_generation)
            self.assertEqual([m['action'] for m in self.socket.messages],
                             ['auth.login', 'device.register'] + ['system.ping'] * 3)
            waiting = self.client.expect_event('queue.context.sync')
            await old_receiver(self.event())
            self.assertFalse(waiting.done())
            waiting.cancel()

    async def test_rate_limited_heartbeat_keeps_registration_and_retries(self):
        generation = self.client.generation
        emit = self.socket.emit
        pings = []
        delays = []

        async def limit_first_ping(event, data, namespace):
            self.assertEqual(data['action'], 'system.ping')
            pings.append(data['requestId'])
            if len(pings) == 1:
                rejection = self.event('system.error')
                rejection.update(requestId=data['requestId'], payload={
                    'action': 'system.ping', 'code': 'rate_limited', 'retryAfterMs': 2400})
                await self.socket.handlers['message'](rejection)
            else:
                await emit(event, data, namespace)

        async def sleep(delay):
            delays.append(delay)
            if len(pings) == 2:
                raise asyncio.CancelledError

        with patch.object(self.socket, 'emit', side_effect=limit_first_ping), \
                patch('emosonic_player.protocol.asyncio.sleep', side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await self.client._heartbeat(generation)
        self.assertEqual(delays, [HEARTBEAT_INTERVAL_SECONDS, 2.4,
                                  HEARTBEAT_INTERVAL_SECONDS, HEARTBEAT_INTERVAL_SECONDS])
        self.assertEqual(self.client.generation, generation)
        self.assertTrue(self.client.ready)
        self.assertFalse(self.client._pending)

    async def test_canonical_before_ack_and_wrong_provenance(self):
        waiting = self.client.expect_event('queue.context.sync', lambda x: x['payload'].get('queueRevision') == 2)
        wrong = self.event(queueRevision=2)
        wrong['connectionNonce'] = 'old'
        await self.socket.handlers['message'](wrong)
        self.assertFalse(waiting.done())
        await self.socket.handlers['message'](self.event(queueRevision=1))
        self.assertFalse(waiting.done())
        await self.socket.handlers['message'](self.event(queueRevision=2))
        self.assertEqual((await waiting)['payload']['queueRevision'], 2)

    async def test_request_timeout_and_pending_cleanup(self):
        self.socket.suppress = True
        with self.assertRaisesRegex(ProtocolError, 'request_timeout'):
            await self.client.request('device.list', {})
        self.assertFalse(self.client._pending)

    async def test_closed_status_returns_only_the_authoritative_error_code(self):
        self.socket.suppress = True
        request = asyncio.create_task(self.client.request(
            'playback.context.status', {'playbackContextId': 'borrowed'}, type='state',
            reply_actions={'playback.context.status'}))
        await asyncio.sleep(0)
        error = self.event('system.error', code='context_closed', message='private server text')
        error['payload']['action'] = 'playback.context.status'
        error['requestId'] = self.socket.messages[-1]['requestId']
        await self.socket.handlers['message'](error)
        with self.assertRaisesRegex(ProtocolError, '^context_closed$'):
            await request

    async def test_disconnect_fails_pending_and_waiters(self):
        self.socket.suppress = True
        request = asyncio.create_task(self.client.request('device.list', {}))
        waiter = self.client.expect_event('queue.context.sync')
        await asyncio.sleep(0)
        await self.socket.disconnect()
        with self.assertRaisesRegex(ProtocolError, 'connection_lost'):
            await request
        with self.assertRaisesRegex(ProtocolError, 'connection_lost'):
            await waiter
        self.assertFalse(self.client.ready)
        self.assertIsNone(self.client.nonce)

    async def test_canonical_timeout(self):
        with self.assertRaisesRegex(ProtocolError, 'canonical_timeout'):
            await self.client.expect_event('never', timeout=0.001)
        await asyncio.sleep(0)
        self.assertFalse(self.client._waiters)

    async def test_callback_can_send_without_deadlock(self):
        done = asyncio.Event()
        async def handler(message):
            await self.client.request('device.list', {})
            done.set()
        self.client.on_event = handler
        await self.socket.handlers['message'](self.event())
        await asyncio.wait_for(done.wait(), 0.1)

    async def test_bad_registration_fails_closed(self):
        await self.client.close()
        self.socket.bad_registration = True
        with self.assertRaisesRegex(ProtocolError, 'registration_mismatch'):
            await self.client.connect()
        self.assertFalse(self.client.ready)
        self.assertIsNone(self.client.nonce)

    async def test_stale_socket_after_reconnect(self):
        old_handler = self.socket.handlers['message']
        await self.client.close()
        self.socket = Socket()
        await self.client.connect()
        waiting = self.client.expect_event('queue.context.sync')
        await old_handler(self.event())
        self.assertFalse(waiting.done())
        waiting.cancel()

    async def test_error_does_not_expose_server_message(self):
        self.socket.suppress = True
        request = asyncio.create_task(self.client.request('device.list', {}))
        await asyncio.sleep(0)
        request_id = self.socket.messages[-1]['requestId']
        reply = {
            'type': 'system', 'action': 'system.error', 'requestId': request_id,
            'connectionNonce': 'nonce', 'connectionEpoch': 1,
            'payload': {'action': 'device.list', 'code': 'token=secret', 'message': 'secret URL'}}
        await self.socket.handlers['message'](reply)
        with self.assertRaisesRegex(ProtocolError, '^server_error$'):
            await request

    async def test_send_confirmed_ignores_ack(self):
        task = asyncio.create_task(self.client.send_confirmed(
            'queue.context.sync', {}, 'queue.context.sync',
            lambda m: m['payload'].get('queueRevision') == 3, type='command'))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        await self.socket.handlers['message'](self.event(queueRevision=3))
        self.assertEqual((await task)['payload']['queueRevision'], 3)
        self.assertFalse(self.client._pending)

    async def test_send_confirmed_rejection(self):
        self.socket.suppress = True
        task = asyncio.create_task(self.client.send_confirmed(
            'playback.update', {}, 'playback.update', lambda m: True))
        await asyncio.sleep(0)
        request_id = self.socket.messages[-1]['requestId']
        message = self.event('system.error')
        message.update(requestId=request_id)
        message['payload'] = {'action': 'playback.update', 'code': 'conflict',
                              'message': 'secret data'}
        await self.socket.handlers['message'](message)
        with self.assertRaisesRegex(ProtocolError, '^conflict$'):
            await task
        self.assertFalse(self.client._pending)

    async def test_invalid_url_refuses_plaintext_remote(self):
        with self.assertRaises(ValueError):
            ProtocolClient('http://example.test', 'u', 'p', 'a', 'b', 'c')
