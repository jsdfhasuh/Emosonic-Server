"""Socket.IO transport. Disconnects invalidate feedback, never mpv."""
import asyncio
from collections import deque
import time
from urllib.parse import urlsplit
import uuid

CAPABILITIES = dict.fromkeys(('canPlay', 'canPause', 'canSeek', 'canSetVolume',
                             'canHandoff', 'canSyncPlay'), True)


class ProtocolError(RuntimeError):
    """A local, safe category. Never include server text or media URLs."""


class ProtocolClient:
    def __init__(self, server_url, username, password, client_id, device_session_id,
                 device_name, on_event=None, on_disconnect=None, timeout=10, socket_factory=None):
        parsed = urlsplit(server_url)
        if (parsed.scheme not in {'https', 'http'} or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or
                (parsed.scheme == 'http' and parsed.hostname not in {'localhost', '127.0.0.1', '::1'})):
            raise ValueError('invalid server URL')
        self.server_url = server_url.rstrip('/')
        self.username, self._password = username, password
        self.client_id, self.device_session_id = client_id, device_session_id
        self.identity = dict(clientId=client_id, deviceSessionId=device_session_id)
        self.device_name, self.timeout = device_name, timeout
        self.on_event, self.on_disconnect, self._factory = on_event, on_disconnect, socket_factory
        self._socket = self._heartbeat = self.nonce = self.epoch = None
        self._pending = {}
        self._samples = deque(maxlen=5)
        self.capabilities = {}
        self._send = asyncio.Lock()
        self.generation = 0
        self.ready = False

    def _drop(self) -> None:
        self.generation += 1
        self.ready = False
        self.nonce = self.epoch = None
        self._samples.clear()
        self.capabilities.clear()
        for _, future in self._pending.values():
            if not future.done():
                future.set_exception(ProtocolError('connection_lost'))
        self._pending.clear()

    async def connect(self) -> None:
        await self.close()
        if self._factory is None:
            import socketio
            self._socket = socketio.AsyncClient(reconnection=False, logger=False, engineio_logger=False)
        else:
            self._socket = self._factory()
        generation = self.generation

        async def receive(message):
            if generation != self.generation or not isinstance(message, dict):
                return
            p = message.get('payload')
            if not isinstance(p, dict):
                return
            if self.nonce and (message.get('connectionNonce') != self.nonce or
                               message.get('connectionEpoch') != self.epoch):
                return
            pending = self._pending.get(message.get('requestId'))
            if pending and message.get('type') == 'system':
                original, future = pending
                if future.done():
                    return
                action = message.get('action')
                if action == 'system.pong' and original == 'system.ping':
                    future.set_result(p)
                elif p.get('action') != original or action != 'system.ack':
                    code = p.get('code')
                    future.set_exception(ProtocolError(code if code in
                        ('not_supported', 'target_changed', 'busy', 'storage_failed', 'item_missing',
                         'not_found', 'rate_limited', 'unauthorized', 'forbidden') else 'request_failed'))
                else:
                    try:
                        if original == 'device.register':
                            self._register(message)
                        future.set_result(p)
                    except ProtocolError as error:
                        future.set_exception(error)
            elif self.ready and self.on_event:
                await self.on_event(message)

        async def disconnected(*_):
            if generation == self.generation:
                self._drop()
                if self.on_disconnect:
                    await self.on_disconnect()

        self._socket.on('message', handler=receive, namespace='/emo')
        self._socket.on('disconnect', handler=disconnected, namespace='/emo')
        try:
            await self._socket.connect(self.server_url, namespaces=['/emo'],
                                       socketio_path='emo/ws', wait_timeout=self.timeout)
            auth = await self.request('auth.login', {'u': self.username, 'p': self._password}, 'auth')
            if auth.get('authenticated') is not True:
                raise ProtocolError('unauthorized')
            await self.request('device.register', dict(self.identity, deviceName=self.device_name,
                protocolVersion='3.0.0', roles=['player', 'controller'], capabilities=CAPABILITIES))
            if generation != self.generation or not self.nonce:
                raise ProtocolError('connection_lost')
            self.ready = True
            self._heartbeat = asyncio.create_task(self._ping(generation))
        except BaseException:
            await self.close()
            raise

    def _register(self, message: dict) -> None:
        p = message['payload']
        caps = p.get('negotiatedCapabilities')
        nonce, epoch = message.get('connectionNonce'), message.get('connectionEpoch')
        if (set(p) - {'action', 'clientId', 'deviceSessionId', 'protocolVersion', 'serverTimeMs',
                      'negotiatedCapabilities', 'diagnostics'} or p.get('action') != 'device.register'
                or p.get('protocolVersion') != '3.0.0' or p.get('clientId') != self.client_id
                or p.get('deviceSessionId') != self.device_session_id
                or type(p.get('serverTimeMs')) is not int or p['serverTimeMs'] <= 0
                or not isinstance(nonce, str) or not nonce or type(epoch) is not int or epoch < 1
                or not isinstance(caps, dict) or caps.keys() != CAPABILITIES.keys()
                or not all(type(value) is bool for value in caps.values())
                or not caps['canPlay'] and (caps['canHandoff'] or caps['canSyncPlay'])):
            raise ProtocolError('registration_mismatch')
        self.nonce, self.epoch = nonce, epoch
        self.capabilities = dict(caps)
        self._samples.append((float('inf'), p['serverTimeMs'] - time.monotonic()*1000))

    def server_time_ms(self) -> int | None:
        return round(time.monotonic()*1000 + min(self._samples)[1]) if self._samples else None

    async def _ping(self, generation: int) -> None:
        while generation == self.generation:
            try:
                start = time.monotonic()*1000
                reply = await self.request('system.ping', {}, 'system')
                end = time.monotonic()*1000
                if generation == self.generation and type(reply.get('serverTimeMs')) is int:
                    self._samples.append((end-start, reply['serverTimeMs']-(start+end)/2))
            except ProtocolError:
                if generation == self.generation:
                    self._drop()
                return
            await asyncio.sleep(5)

    async def request(self, action: str, payload: dict, type: str = 'command') -> dict:
        generation = self.generation
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(self.timeout):
                async with self._send:
                    if generation != self.generation or not self._socket or not self._socket.connected:
                        raise ProtocolError('not_connected')
                    self._pending[request_id] = (action, future)
                    await self._socket.emit('message', dict(type=type, action=action,
                        requestId=request_id, payload=payload), namespace='/emo')
                return await future
        except TimeoutError:
            raise ProtocolError('timeout') from None
        except ProtocolError:
            raise
        except Exception:
            raise ProtocolError('send_failed') from None
        finally:
            self._pending.pop(request_id, None)

    async def close(self) -> None:
        self._drop()
        if self._heartbeat:
            self._heartbeat.cancel()
            await asyncio.gather(self._heartbeat, return_exceptions=True)
            self._heartbeat = None
        socket, self._socket = self._socket, None
        if socket:
            await socket.disconnect()
