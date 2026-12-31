# Historical 2.12 test fixture. Never loaded by the daemon.
"""The speaker's own queue while another device's Handoff owns its output."""
import copy
import json
import logging
import math
import os
from pathlib import Path
import tempfile

from emosonic_player.config import recovery_scope
from emosonic_player.errors import PlaybackError
from .protocol import ProtocolError


logger = logging.getLogger(__name__)


class HandoffRecovery:
    filename = 'handoff.json'

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None

    @classmethod
    def recovery_session(cls, state_dir, server_url, username, client_id):
        record = cls._read(Path(state_dir) / cls.filename) if state_dir is not None else None
        if record and record.get('scope') == recovery_scope(server_url, username, client_id):
            return record['localSession']
        return None

    def __init__(self, player, state_dir):
        self.player = player
        self.wire = player.wire
        self.path = Path(state_dir) / self.filename if state_dir is not None else None
        self.record = self._read(self.path) if self.path else None
        self.scope = recovery_scope(getattr(self.wire, 'server_url', ''), getattr(self.wire, 'username', ''),
                                    self.wire.client_id) if self.path else None
        if self.record and self.record.get('scope') != self.scope:
            self.record = None
        self.applied_run = None

    @property
    def enabled(self):
        return self.path is not None and getattr(self.wire, 'handoff_restore', False) is True

    def borrowed(self, context):
        return bool(self.record and context and self.player._is_ours(context)
                    and self.record['borrowed'] == context['playbackContextId'])

    def save(self, record):
        if record is None:
            self.path.unlink(missing_ok=True)
        else:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent, delete=False)
            try:
                with tmp:
                    json.dump(record, tmp, separators=(',', ':'))
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        if hasattr(os, 'O_DIRECTORY'):
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        self.record = record

    async def capture(self, prepare: dict) -> None:
        player = self.player
        context = player.context
        if self.record and (not self.borrowed(context)
                            or self.record['localSession'] != self.wire.device_session_id
                            or self.record['borrowed'] == prepare['playbackContextId']
                            or any(key in self.record for key in ('rollback', 'ending', 'restoring'))):
            raise PlaybackError('speaker Handoff recovery is not settled')
        original = {'queueSongIds': [], 'state': 'idle', 'positionMs': 0, 'playbackRate': 1.0}
        if context:
            actual = player.executed
            if (not player._is_ours(context) or not actual or player._music_cursor(actual) != player._music_cursor(context)
                    or player.applied != context['controlVersion']
                    or actual.get('queueSongIds') != context.get('queueSongIds')
                    or actual.get('currentIndex') != context.get('currentIndex')):
                raise PlaybackError('speaker queue has an unconfirmed change')
            original.update({k: copy.deepcopy(actual[k]) for k in (
                'playbackContextId', 'epoch', 'queueRevision', 'controlVersion', 'queueSongIds',
                'currentIndex', 'trackId', 'state', 'positionMs', 'playbackRate') if k in actual})
            if original['state'] in ('playing', 'paused'):
                sample = await player._music_sample()
                position, rate = sample.get('position_ms'), sample.get('speed')
                if (not player.run_id or sample.get('run_id') != player.run_id
                        or position is None or not math.isfinite(position) or position < 0
                        or rate is None or not .5 <= rate <= 2 or type(sample.get('paused')) is not bool):
                    raise PlaybackError('original playback position is unavailable')
                original.update(positionMs=round(position), playbackRate=rate,
                                state='paused' if sample['paused'] else 'playing')
            if player._music_cursor(player.context) != player._music_cursor(context) or not self.wire.ready:
                raise PlaybackError('speaker queue changed while saving the playhead')
        if self.record:
            # Only the immediately preceding task is needed until the server chooses the owner.
            self.save(dict(self.record, borrowed=prepare['playbackContextId'], rollback=original))
            logger.info('handoff_replacement_saved state=%s queue=%d positionMs=%d',
                        original['state'], len(original['queueSongIds']), original['positionMs'])
            return
        self.save({'scope': self.scope, 'localSession': self.wire.device_session_id,
                   'borrowed': prepare['playbackContextId'], 'original': original})
        logger.info('handoff_original_saved state=%s queue=%d positionMs=%d',
                    original['state'], len(original['queueSongIds']), original['positionMs'])

    def settle_replacement(self, context: dict) -> None:
        """Keep the first snapshot and the confirmed owner, never a stack of queues."""
        if not self.record or 'rollback' not in self.record:
            return
        settled = dict(self.record, borrowed=context['playbackContextId'])
        del settled['rollback']
        try:
            self.save(settled)
        except OSError:
            # The on-disk transaction still resolves against the canonical binding on restart.
            self.record = settled
            logger.warning('handoff_replacement_checkpoint_cleanup_failed')
        self.applied_run = None
        logger.info('handoff_replacement_settled')

    def begin_restore(self, *, forwarded: bool) -> None:
        """Persist the decision before ensure, including across a lost response."""
        original = self.record['original']
        if forwarded and original['state'] == 'playing':
            original = dict(original, state='paused')
        self.save(dict(self.record, original=original, restoring=True))

    async def _forwarded(self) -> bool:
        """An empty local binding list alone cannot establish that the task ended."""
        context_id = self.record['borrowed']
        if context_id in self.player._closed_contexts:
            return False
        try:
            context = await self.player.handoff._status(context_id)
        except ProtocolError as error:
            if str(error) == 'context_closed':
                return False
            raise
        if (context.get('playbackContextId') != context_id or not context.get('authorityClientId')
                or not context.get('authorityDeviceSessionId') or self.player._is_ours(context)):
            raise PlaybackError('Handoff recovery binding changed during lookup')
        return True

    async def bind(self):
        """Under the player lock, recover an ended borrow or return the current ordinary binding."""
        player = self.player
        if not self.record:
            return await player._ensure_context(), False
        if self.record['localSession'] != self.wire.device_session_id:
            raise PlaybackError('Handoff recovery device session changed')
        generation = self.wire.generation
        listed = await self.wire.request('playback.context.list', {
            'authorityClientId': self.wire.client_id, 'authorityDeviceSessionId': self.wire.device_session_id,
        }, type='state', reply_actions={'playback.context.list'})
        bindings = listed['payload']['contexts']
        if len(bindings) > 1:
            raise PlaybackError('ambiguous Handoff recovery binding')
        if not bindings and not self.record.get('restoring'):
            forwarded = await self._forwarded()
            if generation != self.wire.generation or not self.wire.ready or not player._accept_contexts:
                raise PlaybackError('Handoff recovery connection changed')
            self.begin_restore(forwarded=forwarded)
        original = self.record['original']
        context = await player._ensure_context(None if bindings else original)
        if self.borrowed(context):
            self.settle_replacement(context)
            return context, False
        previous = self.record.get('rollback')
        if previous and previous['playbackContextId'] == context['playbackContextId']:
            if (player._music_cursor(context) == player._music_cursor(previous)
                    and context.get('queueSongIds') == previous['queueSongIds']
                    and context.get('currentIndex') == previous.get('currentIndex')):
                await self.restore(context, rollback=True)
                return context, True
            # A newer selection on the same borrowed task supersedes the measured playhead.
            self.settle_replacement(context)
            return context, False
        same_original = player._music_cursor(context) == player._music_cursor(original)
        matches_queue = (context.get('queueSongIds') == original['queueSongIds']
                         and (not original['queueSongIds'] or context.get('currentIndex') == original['currentIndex']))
        restore_cursor = list(player._music_cursor(context))
        restored_queue = self.record.get('restoredCursor') == restore_cursor
        if (self.record.get('restoring') and not self.record.get('restoredCursor') and matches_queue
                and context['state'] == original['state']
                and (not bindings or (context.get('queueRevision') == 1 and context.get('controlVersion') == 1))):
            self.save(dict(self.record, restoredCursor=restore_cursor))
            restored_queue = True
        if not matches_queue or not (same_original or restored_queue):
            # The user selected another task while this player was away.
            self.save(None)
            self.applied_run = None
            return context, False
        await self.restore(context)
        return context, True

    async def restore(self, canonical: dict, *, rollback: bool = False) -> None:
        player = self.player
        original = self.record['rollback' if rollback else 'original']
        if (not player._is_ours(canonical) or canonical.get('queueSongIds') != original['queueSongIds']
                or canonical['playbackContextId'] == original.get('playbackContextId')
                and player._music_cursor(canonical) != player._music_cursor(original)):
            raise PlaybackError('original queue changed before restoration')
        context = dict(copy.deepcopy(canonical), state=original['state'], positionMs=original['positionMs'],
                       playbackRate=original['playbackRate'])
        state = context['state']
        cursor = player._music_cursor(context)
        if self.applied_run != (cursor, player.run_id):
            if state in ('playing', 'paused'):
                await player._load(context, paused=True)
                await player.engine.set_speed(original['playbackRate'])
                if state == 'playing':
                    await player.engine.play()
            else:
                await player._safe_stop(require_confirmation=True)
                player.run_id = None
            self.applied_run = (cursor, player.run_id)
        player.context, player.executed = copy.deepcopy(canonical), context
        player.applied = canonical['controlVersion']
        player.last_sample = player.last_sample_time = None
        await player._report('passive', state=state)
        if rollback:
            self.settle_replacement(canonical)
            logger.info('handoff_replacement_rolled_back state=%s positionMs=%d', state, original['positionMs'])
            return
        self.save(None)
        self.applied_run = None
        logger.info('handoff_original_restored state=%s queue=%d positionMs=%d',
                    state, len(original['queueSongIds']), original['positionMs'])
