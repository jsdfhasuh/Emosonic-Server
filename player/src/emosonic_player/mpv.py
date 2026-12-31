"""Bounded, private mpv IPC. Media URLs never enter argv or diagnostics."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile

from .config import validate_audio_device


_SEEK_TOLERANCE_MS = 250


def _mpv_volume(percent: float) -> float:
    """Lift mpv's cubic low end while preserving silence and levels from 40 up."""
    if percent <= 20:
        return percent * 1.5
    if percent < 40:
        return 30 + (percent - 20) / 2
    return percent


def _speaker_volume(raw: float) -> float:
    """Convert measured mpv volume back to the scale used by all controllers."""
    if raw <= 30:
        return raw / 1.5
    if raw < 40:
        return 20 + (raw - 30) * 2
    return raw


class MpvError(RuntimeError):
    """Safe error category; deliberately excludes mpv response/URL text."""


class _NaturalEnd(MpvError):
    """The requested run reached EOF while its IPC channel was still healthy."""


@dataclass(frozen=True)
class PlaybackEvent:
    kind: str
    run_id: str | None
    process_generation: int


class MpvPlayer:
    def __init__(self, audio_device: str, runtime_dir: str | Path,
                 executable: str = "mpv", timeout: float = 10.0,
                 *, allow_null_output_for_tests: bool = False):
        if not (audio_device == "null" and allow_null_output_for_tests):
            validate_audio_device(audio_device)
        self.expected_ao = "null" if audio_device == "null" else "alsa"
        self.audio_device = audio_device
        self.runtime_dir = Path(runtime_dir)
        self.executable = executable
        self.timeout = timeout
        self.events: asyncio.Queue[PlaybackEvent] = asyncio.Queue()
        self._generation = 0
        self._request_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._entries: dict[int, str] = {}
        self._run_id: str | None = None
        self._eof_run: str | None = None
        self._eof_notice = asyncio.Event()
        self._entry: int | None = None
        self._event_entry: int | None = None
        self._loaded: set[int] = set()
        self._process = None
        self._reader_task = None
        self._writer = None
        self._private_dir: Path | None = None
        self._operations = asyncio.Lock()
        self._closing = False

    @property
    def eof_run_id(self) -> str | None:
        return self._eof_run

    @property
    def process_generation(self) -> int:
        return self._generation

    async def start(self) -> None:
        if self._process is not None:
            return
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self._private_dir = Path(tempfile.mkdtemp(prefix="mpv-", dir=self.runtime_dir))
        os.chmod(self._private_dir, 0o700)
        socket = self._private_dir / "ipc"
        self._generation += 1
        self._closing = False
        output_args = (["--ao=null"] if self.expected_ao == "null" else
                       ["--audio-device=" + self.audio_device])
        if self.audio_device.partition(":")[0] == "alsa/plughw":
            # Keep mpv's low-volume gain in float; ALSA plug converts to the hardware format.
            output_args.append("--audio-format=float")
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.executable, "--idle=yes", "--pause=yes", "--no-video",
                "--no-config", "--load-scripts=no", "--terminal=no",
                "--input-default-bindings=no", "--input-terminal=no",
                "--audio-fallback-to-null=no",
                # Bound speculative reads while a network song is paused or replaced.
                "--cache-secs=12", "--demuxer-max-bytes=16MiB", "--demuxer-max-back-bytes=8MiB",
                *output_args,
                "--input-ipc-server=" + str(socket),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            # On a cold OpenWrt system disk mpv can take over 20 s to create
            # its socket. Give a live process time to start without extending
            # IPC, track loading, or synchronized playback deadlines.
            deadline = asyncio.get_running_loop().time() + max(45.0, self.timeout)
            while True:
                if self._process.returncode is not None:
                    raise MpvError("mpv_start_failed")
                try:
                    reader, self._writer = await asyncio.open_unix_connection(
                        str(socket), limit=1024 * 1024)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    if asyncio.get_running_loop().time() >= deadline:
                        raise MpvError("mpv_start_timeout")
                    await asyncio.sleep(0.02)
            self._reader_task = asyncio.create_task(self._read(reader, self._generation))
            await self._command(["get_property", "mpv-version"])
        except (OSError, MpvError, asyncio.CancelledError):
            await self.close()
            raise MpvError("mpv_start_failed") from None

    async def _read(self, reader: asyncio.StreamReader, generation: int) -> None:
        try:
            while line := await reader.readline():
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("invalid message")
                if generation != self._generation:
                    return
                if "request_id" in message:
                    future = self._pending.pop(message["request_id"], None)
                    if future is not None and not future.done():
                        if message.get("error") == "success":
                            future.set_result(message.get("data"))
                        else:
                            future.set_exception(MpvError("mpv_command_failed"))
                else:
                    self._event(message, generation)
        except (OSError, ValueError, TypeError, KeyError):
            pass
        finally:
            if generation == self._generation and not self._closing:
                run_id = self._run_id
                self._invalidate()
                self._fail_pending("mpv_disconnected")
                self.events.put_nowait(PlaybackEvent("disconnected", run_id, generation))
                # A lost IPC channel must not leave unmanageable audio playing.
                if self._process is not None and self._process.returncode is None:
                    self._process.kill()
                    await self._process.wait()

    def _event(self, message: dict, generation: int) -> None:
        event = message.get("event")
        if event == "start-file":
            self._event_entry = message.get("playlist_entry_id")
        elif event == "file-loaded" and isinstance(self._event_entry, int):
            self._loaded.add(self._event_entry)
        elif event == "end-file":
            entry = message.get("playlist_entry_id")
            run = self._entries.pop(entry, None)
            self._loaded.discard(entry)
            if run is None or run != self._run_id or entry != self._entry:
                return
            self._invalidate()
            reason = message.get("reason")
            if reason == "eof":
                self._eof_run = run
                self._eof_notice.set()
            if reason in ("eof", "error"):
                self.events.put_nowait(PlaybackEvent(reason, run, generation))

    def _invalidate(self) -> None:
        self._run_id = None
        self._eof_run = None
        self._eof_notice.clear()
        self._entry = None
        self._entries.clear()
        self._loaded.clear()

    def _fail_pending(self, category: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MpvError(category))
        self._pending.clear()

    async def _command(self, command: list):
        if self._writer is None or self._writer.is_closing():
            raise MpvError("mpv_not_connected")
        self._request_id += 1
        request_id = self._request_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._writer.write(json.dumps({"command": command, "request_id": request_id}).encode() + b"\n")
            await asyncio.wait_for(self._writer.drain(), self.timeout)
            return await asyncio.wait_for(future, self.timeout)
        except (TimeoutError, asyncio.CancelledError, OSError):
            # Closing/killing the owned process also fences a late successful seek/load.
            await self.close()
            raise MpvError("mpv_command_interrupted") from None
        finally:
            self._pending.pop(request_id, None)

    async def _until(self, predicate) -> None:
        deadline = asyncio.get_running_loop().time() + self.timeout
        while not await predicate():
            if asyncio.get_running_loop().time() >= deadline:
                await self.close()
                raise MpvError("mpv_state_timeout")
            await asyncio.sleep(0.02)

    @asynccontextmanager
    async def _operation(self):
        async with self._operations:
            try:
                yield
            except _NaturalEnd:
                raise
            except (MpvError, asyncio.CancelledError):
                await self.close()
                raise

    async def load(self, url: str, run_id: str, position_ms: float = 0) -> None:
        if not run_id or not math.isfinite(position_ms) or position_ms < 0:
            raise ValueError("invalid playback identity or position")
        async with self._operation():
            self._invalidate()
            await self._command(["set_property", "pause", True])
            await self._command(["loadfile", url, "replace"])
            playlist = await self._command(["get_property", "playlist"])
            if not isinstance(playlist, list):
                raise MpvError("mpv_load_identity_missing")
            current = [item for item in playlist if isinstance(item, dict) and item.get("current")]
            if len(current) != 1 or not isinstance(current[0].get("id"), int):
                raise MpvError("mpv_load_identity_missing")
            self._entry = current[0]["id"]
            self._run_id = run_id
            self._entries[self._entry] = run_id

            async def loaded():
                return self._entry is not None and self._entry in self._loaded
            await self._until(loaded)
            if position_ms:
                await self._seek(position_ms)
            if not await self._command(["get_property", "pause"]):
                raise MpvError("mpv_load_not_paused")

    async def play(self) -> None:
        async with self._operation():
            self._require_run()
            await self._command(["set_property", "pause", False])
            async def playing():
                self._require_run()
                return (not await self._command(["get_property", "pause"])
                        and not await self._command(["get_property", "paused-for-cache"])
                        and not await self._command(["get_property", "core-idle"]))
            await self._until(playing)
            if await self._command(["get_property", "current-ao"]) != self.expected_ao:
                raise MpvError("mpv_audio_output_mismatch")

    async def pause(self) -> None:
        async with self._operation():
            await self._command(["set_property", "pause", True])
            if not await self._command(["get_property", "pause"]):
                await self.close()
                raise MpvError("mpv_pause_unconfirmed")

    async def seek(self, position_ms: float) -> None:
        async with self._operation():
            await self._seek(position_ms)

    async def _seek(self, position_ms: float) -> None:
        self._require_run()
        if not math.isfinite(position_ms) or position_ms < 0:
            raise ValueError("invalid seek position")
        run = self._run_id
        try:
            duration = await self._command(["get_property", "duration"])
        except MpvError as error:
            if str(error) != "mpv_command_failed":
                raise
            duration = None
        near_end = (type(duration) in (int, float) and duration > 0
                    and abs(duration * 1000 - position_ms) <= _SEEK_TOLERANCE_MS)
        accepted = False
        async def reached():
            self._require_run()
            seeking = await self._command(["get_property", "seeking"])
            position = await self._command(["get_property", "time-pos"])
            return (not seeking and isinstance(position, (int, float))
                    and abs(position * 1000 - position_ms) <= _SEEK_TOLERANCE_MS)
        try:
            await self._command(["seek", position_ms / 1000, "absolute+exact"])
            accepted = True
            await self._until(reached)
        except MpvError as error:
            if str(error) == "mpv_command_failed":
                # An end-file for this run can arrive during the IPC round trip,
                # before mpv updates idle-active. Only that matching event proves EOF.
                if self._run_id == run:
                    await self._command(["get_property", "idle-active"])
                if accepted and near_end and self._run_id == run:
                    # The tail position can disappear just before mpv emits end-file.
                    try:
                        await asyncio.wait_for(self._eof_notice.wait(), min(.1, self.timeout))
                    except TimeoutError:
                        pass
                if self._eof_run == run:
                    raise _NaturalEnd("mpv_command_failed") from error
            raise

    async def set_speed(self, rate: float) -> None:
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("invalid playback rate")
        async with self._operation():
            await self._command(["set_property", "speed", rate])
            actual = await self._command(["get_property", "speed"])
            if not isinstance(actual, (int, float)) or abs(actual - rate) > .001:
                raise MpvError("mpv_speed_unconfirmed")

    async def set_volume(self, percent: float) -> None:
        if not math.isfinite(percent) or not 0 <= percent <= 100:
            raise ValueError("volume must be between 0 and 100")
        async with self._operation():
            target = _mpv_volume(percent)
            await self._command(["set_property", "volume", target])
            actual = await self._command(["get_property", "volume"])
            if type(actual) not in (int, float) or not math.isfinite(actual) or abs(actual - target) > 0.1:
                raise MpvError("mpv_volume_unconfirmed")

    async def set_mute(self, muted: bool) -> None:
        async with self._operation():
            await self._command(["set_property", "mute", muted])
            if await self._command(["get_property", "mute"]) is not muted:
                raise MpvError("mpv_mute_unconfirmed")

    async def stop(self) -> None:
        async with self._operation():
            self._invalidate()
            await self._command(["stop"])
            async def stopped():
                return await self._command(["get_property", "idle-active"]) is True
            await self._until(stopped)

    def _require_run(self) -> None:
        if self._run_id is None:
            if self._eof_run is not None:
                raise _NaturalEnd("mpv_no_active_run")
            raise MpvError("mpv_no_active_run")

    async def snapshot(self) -> dict:
        async with self._operation():
            run = self._run_id
            result = {"run_id": run, "process_generation": self._generation}
            for prop, key in (("audio-pts", "position_ms"), ("time-pos", "position_ms"),
                              ("duration", "duration_ms"), ("pause", "paused"), ("paused-for-cache", "buffering"),
                              ("volume", "volume"), ("mute", "muted"), ("speed", "speed")):
                if prop == "time-pos" and result.get("position_ms") is not None:
                    continue
                before = asyncio.get_running_loop().time()
                try:
                    value = await self._command(["get_property", prop])
                except MpvError as error:
                    if str(error) != "mpv_command_failed":
                        raise
                    value = None
                if key == "position_ms" and (type(value) not in (int, float)
                                             or not math.isfinite(value) or value < 0):
                    value = None
                if key == "volume":
                    value = _speaker_volume(value) if type(value) in (int, float) and 0 <= value <= 100 else None
                if key.endswith("_ms") and isinstance(value, (int, float)):
                    value *= 1000
                if key == "position_ms" and value is not None:
                    result["position_sampled_monotonic"] = (before + asyncio.get_running_loop().time()) / 2
                result[key] = value
            if run != self._run_id:
                if run is not None and run == self._eof_run:
                    raise _NaturalEnd("mpv_snapshot_superseded")
                raise MpvError("mpv_snapshot_superseded")
            return result

    async def close(self) -> None:
        self._closing = True
        self._invalidate()
        self._fail_pending("mpv_closed")
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except OSError:
                pass
            self._writer = None
        if self._process is not None:
            if self._process.returncode is None:
                self._process.terminate()
                try:
                    await asyncio.wait_for(self._process.wait(), 2)
                except TimeoutError:
                    self._process.kill()
                    await self._process.wait()
            self._process = None
        if self._reader_task is not None and self._reader_task is not asyncio.current_task():
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        self._reader_task = None
        if self._private_dir is not None:
            (self._private_dir / "ipc").unlink(missing_ok=True)
            self._private_dir.rmdir()
            self._private_dir = None
