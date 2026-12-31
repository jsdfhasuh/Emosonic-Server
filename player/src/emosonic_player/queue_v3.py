"""Occurrence-based local queue, shared by CLI, remote execution and natural EOF."""
from copy import deepcopy
import json
import os
from pathlib import Path
import random
from tempfile import NamedTemporaryFile
import uuid

from .config import recovery_scope
from .errors import PlaybackError


def require(predicate, code='target_changed') -> None:
    if not predicate:
        raise PlaybackError(code)


def empty() -> dict:
    return dict(queue=[], originalItemIds=[], currentIndex=-1, currentItemId=None, positionMs=0,
                playbackRate=1, repeatMode='off', shuffle=False, playbackStatus='idle', queueRev=0, intentRev=0)


def validate(s: dict) -> dict:
    queue, original = s['queue'], s['originalItemIds']
    ids = {item['itemId'] for item in queue}
    require(len(ids) == len(queue) == len(original) and ids == set(original) and len(ids) <= 4000
            and all(i['itemId'] and i['songId'] for i in queue)
            and 0.5 <= s['playbackRate'] <= 2 and s['repeatMode'] in ('off', 'one', 'all')
            and type(s['shuffle']) is bool and type(s['positionMs']) is int and s['positionMs'] >= 0,
            'bad_request')
    i = s['currentIndex']
    if queue:
        require(0 <= i < len(queue) and queue[i]['itemId'] == s['currentItemId']
                and s['playbackStatus'] in ('playing', 'paused', 'stopped'), 'bad_request')
    else:
        require(i == -1 and s['currentItemId'] is None and s['playbackStatus'] == 'idle'
                and not s['positionMs'], 'bad_request')
    return s


def order(s: dict) -> tuple:
    return [item['itemId'] for item in s['queue']], s['originalItemIds']


def adopt(previous: dict, source: dict) -> dict:
    s = validate({key: deepcopy(source[key]) for key in empty()})
    s['queueRev'] = previous['queueRev'] + (order(s) != order(previous))
    s['intentRev'] = previous['intentRev'] + 1
    return s


def select(s: dict, index: int, offset=0) -> None:
    s.update(currentIndex=index, currentItemId=s['queue'][index]['itemId'] if index >= 0 else None,
             positionMs=offset)
    if index < 0:
        s['playbackStatus'] = 'idle'


def advance(s: dict, direction: int, natural: bool) -> None:
    count = len(s['queue'])
    require(count, 'item_missing')
    next_index = s['currentIndex'] + direction
    if natural and s['repeatMode'] == 'one':
        next_index = s['currentIndex']
    if not 0 <= next_index < count and s['repeatMode'] != 'all':
        if natural:
            s.update(playbackStatus='stopped', positionMs=0)
        return
    select(s, next_index % count)


def continuation(source: dict, elapsed_ms: float) -> dict:
    s = deepcopy(validate(source))
    require(s['currentItemId'], 'prepare_failed')
    if s['playbackStatus'] != 'playing':
        return s
    s['positionMs'] += max(0, round(elapsed_ms*s['playbackRate']))
    for _ in range(len(s['queue']) + 1):
        item = s['queue'][s['currentIndex']]
        length = item.get('durationMs') or (s['currentItemId'] == source['currentItemId'] and source.get('durationMs'))
        require(length and length > 0, 'duration_missing')
        if s['positionMs'] < length:
            return s
        if s['repeatMode'] == 'one':
            s['positionMs'] %= length
            return s
        remainder = s['positionMs'] - length
        advance(s, 1, True)
        require(s['playbackStatus'] == 'playing', 'queue_ended')
        s['positionMs'] = remainder
    raise PlaybackError('prepare_failed')


def edit(previous: dict, action: str, p: dict, natural=False) -> dict:
    s = deepcopy(previous)
    q, original = s['queue'], s['originalItemIds']
    if not natural:
        s['intentRev'] += 1

    def index(item_id):
        for i, item in enumerate(q):
            if item['itemId'] == item_id:
                return i
        raise PlaybackError('item_missing')

    if action in ('queue.playNow', 'queue.append', 'queue.insertNext'):
        items = [dict(itemId=uuid.uuid4().hex, songId=song) for song in p['songIds']]
        ids = [i['itemId'] for i in items]
        require(items, 'item_missing')
        if action == 'queue.playNow':
            require(0 <= p['startIndex'] < len(items), 'item_missing')
            q[:], original[:] = items, ids
            select(s, p['startIndex'])
            s.update(playbackStatus='playing', shuffle=p.get('shuffle', s['shuffle']),
                     repeatMode=p.get('repeatMode', s['repeatMode']))
            if s['shuffle']:
                random.shuffle(q)
        else:
            insert = action == 'queue.insertNext'
            if insert:
                require(p.get('currentItemId') == s['currentItemId'], 'item_missing')
            i = s['currentIndex']+1 if insert else len(q)
            j = original.index(s['currentItemId'])+1 if insert and q else len(original)
            q[i:i], original[j:j] = items, ids
            if not s['currentItemId']:
                select(s, 0)
                s['playbackStatus'] = 'paused'
    elif action == 'queue.clear':
        require(s['queueRev'] == p['queueRev'])
        if p['mode'] == 'all':
            require('currentItemId' not in p)
            q.clear()
            original.clear()
            select(s, -1)
        else:
            require(p['mode'] == 'keepCurrent' and s['currentItemId'] and
                    p.get('currentItemId') == s['currentItemId'])
            q[:] = [q[s['currentIndex']]]
            original[:] = [s['currentItemId']]
    elif action == 'queue.remove':
        i = index(p['itemId'])
        q.pop(i)
        original.remove(p['itemId'])
        if p['itemId'] == s['currentItemId']:
            select(s, min(i, len(q)-1))
    elif action == 'queue.reorder':
        item = q.pop(index(p['itemId']))
        original.remove(p['itemId'])
        before = p['beforeItemId']
        q.insert(index(before) if before else len(q), item)
        original.insert(original.index(before) if before else len(original), p['itemId'])
    elif action == 'queue.playItem':
        select(s, index(p['itemId']))
        s['playbackStatus'] = 'playing'
    elif action in ('playback.next', 'playback.prev'):
        advance(s, 1 if action == 'playback.next' else -1, natural)
    elif action in ('playback.play', 'playback.pause'):
        require(q, 'item_missing')
        s['playbackStatus'] = 'playing' if action == 'playback.play' else 'paused'
    elif action == 'playback.seek':
        require(q and p['currentItemId'] == s['currentItemId'])
        s['positionMs'] = p['positionMs']
    elif action == 'playback.setRate':
        s['playbackRate'] = p['playbackRate']
    elif action == 'playback.setMode':
        s['repeatMode'] = p.get('repeatMode', s['repeatMode'])
        if p.get('shuffle', s['shuffle']) != s['shuffle']:
            s['shuffle'] = p['shuffle']
            if s['shuffle']:
                random.shuffle(q)
            else:
                ranks = {ident: i for i, ident in enumerate(original)}
                q.sort(key=lambda item: ranks[item['itemId']])
    else:
        raise PlaybackError('not_supported')
    if q:
        s['currentIndex'] = index(s['currentItemId'])
    if order(previous) != order(s):
        s['queueRev'] += 1
    return validate(s)


class QueueFile:
    """A single atomic record for normal resume and the member's personal backup."""
    def __init__(self, directory, server, user, client):
        scope = recovery_scope(server, user, client)
        self.path = Path(directory) / ('queue-v3-' + scope + '.json') if directory else None

    def read(self) -> dict:
        if not self.path:
            return {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            validate(data['saved'])
            if data.get('backup'):
                validate(data['backup']['personal'])
            return data
        except FileNotFoundError:
            return {}
        except (ValueError, KeyError, TypeError, OSError) as exc:
            raise PlaybackError('storage_failed') from exc

    def write(self, session, saved, backup, exit_record) -> str:
        if not self.path:
            return 'skipped'
        record = dict(deviceSessionId=session, saved=validate(saved), backup=backup, exit=exit_record)
        try:
            if self.read() == record:
                return 'equivalent'
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent, delete=False)
            try:
                with tmp:
                    json.dump(record, tmp, allow_nan=False, separators=(',', ':'))
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
                if hasattr(os, 'O_DIRECTORY'):
                    fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
            return 'written'
        except (OSError, ValueError) as exc:
            raise PlaybackError('storage_failed') from exc
