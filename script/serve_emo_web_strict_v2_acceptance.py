#!/usr/bin/env python3

import argparse
import json
import logging
import math
import os
import re
import shutil
import struct
import sys
import wave
from pathlib import Path
from typing import Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("EMO_SOCKETIO_ASYNC_MODE", "threading")
server_build_commit = os.environ.get("EMO_SERVER_BUILD_COMMIT", "")
if re.fullmatch(r"[0-9a-f]{40}", server_build_commit) is None:
    raise RuntimeError(
        "EMO_SERVER_BUILD_COMMIT must identify the exact 40-character acceptance build"
    )

from flask import abort, jsonify, request
from werkzeug.wrappers import Request, Response

from supysonic.db import (
    Album, AlbumArtist, AlbumReviewTask, Artist, Folder, Image, Playlist, Track,
    TrackArtist, TrackMetadata, User, close_connection,
)
from supysonic.emo.ws_store import (
    getPlaybackContextStateForUser,
    getPlaybackControlTransaction,
)
from supysonic.frontend import login_only
from supysonic.managers.user import UserManager
from supysonic.web import create_application
from tests.testbase import TestConfig


# Allow both restart checks and the complete handoff run before natural EOF.
TONE_SECONDS = 180


def _write_tone(path: Path, frequency: float, duration_seconds: int = TONE_SECONDS) -> None:
    if path.exists():
        return
    sample_rate = 8000
    amplitude = 5000
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(sample_rate)
        for offset in range(0, sample_rate * duration_seconds, 1024):
            frame_count = min(1024, sample_rate * duration_seconds - offset)
            frames = bytearray()
            for index in range(frame_count):
                sample_index = offset + index
                value = int(
                    amplitude
                    * math.sin(2 * math.pi * frequency * sample_index / sample_rate)
                )
                frames.extend(struct.pack("<h", value))
            audio.writeframes(frames)


def _seed_library(state_dir: Path) -> None:
    media_dir = state_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    first_path = media_dir / "strict-one.wav"
    second_path = media_dir / "strict-two.wav"
    _write_tone(first_path, 440)
    _write_tone(second_path, 660)

    if not User.select().where(User.name == "alice").exists():
        UserManager.add("alice", "Alic3", admin=True)
    if Track.select().exists():
        return

    root = Folder.create(root=True, name="Strict Browser Root", path=str(media_dir))
    artist = Artist.create(name="Strict Browser Artist")
    album = Album.create(name="Strict Browser Album", artist=artist)
    for number, (title, media_path) in enumerate(
        (("Strict One", first_path), ("Strict Two", second_path)),
        start=1,
    ):
        Track.create(
            disc=1,
            number=number,
            title=title,
            duration=TONE_SECONDS,
            has_art=False,
            album=album,
            artist=artist,
            genre="test",
            bitrate=128,
            path=str(media_path),
            last_modification=1,
            root_folder=root,
            folder=root,
        )


def _seed_discovery(state_dir: Path) -> None:
    """Test-only metadata over local tones. No external library or model."""
    if User.get_or_none(User.name == "listener"):
        return
    UserManager.add("listener", "Listen1", admin=False)
    root = Folder.get(Folder.root == True)
    scenes = [
        ("夜航", "深夜", "平静", "氛围", "ambient", 28),
        ("窗外", "学习", "沉思", "器乐", "classical", 42),
        ("南方来信", "通勤", "怀旧", "粤语流行", "cantopop", 55),
        ("晴天", "运动", "明亮", "节奏", "pop", 80),
    ]
    for index, (title, scene, mood, tag, genre, energy) in enumerate(scenes):
        artist = Artist.create(name=["远山", "木星电台", "江屿", "风向标"][index])
        album = Album.create(name=title, artist=artist)
        AlbumArtist.create(album_id=album, artist_id=artist, position=1)
        if index == 0:
            cover = state_dir / "media" / "review-cover.jpg"
            shutil.copyfile(ROOT / "tests" / "assets" / "cover.jpg", cover)
            Image.create(path=str(cover), image_type="album", related_id=str(album.id))
            AlbumReviewTask.create(
                album=album, task_type="metadata_review", status="pending", reason="missing_year",
                snapshot_json=json.dumps({"album_name": title, "artist_name": artist.name,
                                          "track_count": 6, "issues": ["missing_year"]}),
            )
        for number in range(1, 7):
            path = state_dir / "media" / f"scene-{index}-{number}.wav"
            shutil.copyfile(state_dir / "media" / "strict-one.wav", path)
            track = Track.create(
                disc=1, number=number, title=f"{title} · {number:02d}", duration=TONE_SECONDS,
                album=album, artist=artist, genre=genre, bitrate=128, play_count=7-number,
                path=str(path), last_modification=1, root_folder=root, folder=root,
            )
            TrackArtist.create(track_id=track, artist_id=artist, position=1)
            TrackMetadata.create(
                track=track, track_last_modification=1, mood_json=json.dumps([mood]),
                scene_json=json.dumps([scene]), tags_json=json.dumps([tag]),
                language="yue" if index == 2 else "zh", energy=energy,
                confidence=0.9, provider="llm", source="llm",
            )

    owner = User.get(User.name == "alice")
    ids = []
    for number, seconds in enumerate((4, 95, 95), 1):
        title = "自然切歌 " + str(number) + (" · WindowEchoLongTitle" * 6 if number == 2 else "")
        album = Album.create(name="专辑 " + title, artist=artist)
        path = state_dir / "media" / f"continuity-{number}.wav"
        _write_tone(path, 330, seconds)
        track = Track.create(
            disc=1, number=number, title=title, duration=seconds, genre="test",
            artist=artist, album=album, path=str(path), last_modification=1,
            bitrate=128, root_folder=root, folder=root,
        )
        ids.append(str(track.id))
    Playlist.create(name="Playback continuity", user=owner, tracks=",".join(ids))
    Playlist.create(name="Missing entry", user=owner, tracks=",".join(ids[:2] + ["missing"]))


def _frame_polling_responses(application: Callable) -> Callable:
    # Engine.IO returns each completed long poll as a finite byte sequence.
    # Supply its length to the local Werkzeug server so Chromium doesn't lose
    # the connection on malformed chunk framing. Keep streams and upgrades intact.
    def serve(environ: dict, start_response: Callable) -> Iterable[bytes]:
        if environ["PATH_INFO"].rstrip("/") == "/emo/ws":
            req = Request(environ, populate_request=False, shallow=True)
            if req.args.get("transport") == "polling":
                response = Response.from_app(application, environ, buffered=True)
                return response(environ, start_response)
        return application(environ, start_response)

    return serve


def create_acceptance_application(state_dir: Path, port: int, discovery: bool = False):
    state_dir.mkdir(parents=True, exist_ok=True)
    config = TestConfig(True, True)
    config.BASE["database_uri"] = "sqlite:///" + str(state_dir / "acceptance.db")
    config.WEBAPP.update(
        {
            "cache_dir": str(state_dir / "cache"),
            "mount_emosonic": True,
            "mount_client_releases": False,
            "emo_allowed_origins": f"http://127.0.0.1:{port}",
            "emo_socketio_ping_interval": 2,
            "emo_socketio_ping_timeout": 2,
            "emo_strict_requests_per_connection_per_minute": 600,
            "emo_strict_handoff_starts_per_connection_per_minute": 60,
            "emo_strict_rate_limit_load_test_evidence": (
                "local-test-only: 30-sample strict web Handoff acceptance"
            ),
            "emo_strict_v2_allow_local_test_evidence": True,
            "emo_strict_v2_core_enabled": True,
            "emo_strict_v2_follow_enabled": True,
            "emo_strict_v2_handoff_enabled": True,
            "emo_strict_v2_broadcast_enabled": True,
            "emo_web_strict_v2_follow_enabled": True,
            "emo_web_strict_v2_handoff_enabled": True,
            "emo_web_strict_v2_broadcast_enabled": True,
            "emo_web_strict_v2_acceptance_mode": True,
        }
    )
    config.MIMETYPES["wav"] = "audio/wav"
    app = create_application(config)
    app.wsgi_app = _frame_polling_responses(app.wsgi_app)

    @app.get(
        "/emo/web-strict-v2-acceptance-state/transaction/<context_id>/<int:version>",
        endpoint="frontend.acceptance_control_transaction",
    )
    @login_only
    def control_transaction(context_id, version):
        context = getPlaybackContextStateForUser(context_id, request.user.name)
        if context is None:
            abort(404)
        transaction = getPlaybackControlTransaction(context_id, context["epoch"], version)
        fields = (
            "epoch", "action", "status", "commandControlVersion", "appliedControlVersion",
            "requestingClientId", "authorityClientId", "authorityDeviceSessionId",
            "errorCode", "errorMessage", "effectiveAtServerMs", "executionEligibleAtMs", "terminalAtMs",
        )
        result = {key: transaction.get(key) for key in fields} if transaction else None
        return jsonify(transaction=result)

    with app.app_context():
        _seed_library(state_dir)
        if discovery:
            _seed_discovery(state_dir)
    close_connection()
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=5081)
    parser.add_argument("--discovery", action="store_true")
    args = parser.parse_args()

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    app = create_acceptance_application(args.state_dir, args.port, args.discovery)
    from supysonic.emo.ws import socketio

    socketio.run(
        app,
        host="127.0.0.1",
        port=args.port,
        allow_unsafe_werkzeug=True,
        use_reloader=False,
        log_output=False,
    )


if __name__ == "__main__":
    main()
