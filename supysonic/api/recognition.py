"""One audio window per request. No redirects, retries, uploads to disk or URL logging."""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from functools import partial
import io
import json
import logging
import math
import struct
from threading import BoundedSemaphore, Lock
from time import perf_counter
from typing import Callable
from urllib.parse import urlsplit

from flask import Response, current_app, g, request
import gevent
from gevent import monkey
import requests
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from ..album_discovery_settings import AlbumDiscoverySettingsError, load_oracle_access_token
from ..db import ClientPrefs, User, close_connection
from ..recognition_library import empty_groups, match_library
from . import API_VERSION, api

logger = logging.getLogger(__name__)
MAX_AUDIO = 524288
MAX_RESPONSE = 65536
_API_ERRORS = {
    (400, "invalid_audio"): ("invalid_audio", "invalid_audio"),
    (503, "provider_disabled"): ("unavailable", "provider_disabled"),
    (503, "busy"): ("busy", "oracle_busy"),
    (429, "upstream_rate_limited"): ("rate_limited", "upstream_rate_limited"),
    (504, "upstream_timeout"): ("timeout", "upstream_timeout"),
}
_MATCH_TEXT = ("title", "artist", "album", "isrc", "appleMusicTrackId", "shazamKey", "coverUrl")
_MATCH_NUMBERS = ("releaseYear", "matchOffsetSec", "trackDurationMs")
_WAVE_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")


def _error(status: str, code: str) -> dict:
    return {"status": status, "code": code}


def _response(result: dict) -> Response:
    code = result.get("code")
    status = 413 if code == "payload_too_large" else 400 if code == "invalid_audio" else 200
    body = {"status": "ok", "version": API_VERSION, "songRecognition": result}
    return Response(json.dumps({"subsonic-response": body}, separators=(",", ":")),
                    status=status, mimetype="application/json",
                    headers={"Cache-Control": "no-store"})


def _audio(limit: int, attempt: str | None) -> bytes:
    declared = request.content_length
    if declared is not None and declared > limit:
        raise RequestEntityTooLarge()
    if (request.mimetype != "audio/wav" or attempt not in (None, "1", "2", "3")
            or request.headers.get("Content-Encoding", "identity") != "identity"):
        raise BadRequest()
    # The WSGI server delimits each request. Do not invoke the form parser or
    # trust Content-Length to limit dechunked streams.
    stream = request.environ["wsgi.input"]
    if not request.environ.get("wsgi.input_terminated") and not isinstance(stream, io.BytesIO):
        stream = request.stream
    body = bytearray()
    while len(body) <= limit:
        chunk = stream.read(min(65536, limit + 1 - len(body)))
        if not chunk:
            break
        body.extend(chunk)
    if len(body) > limit:
        raise RequestEntityTooLarge()
    size = len(body) - _WAVE_HEADER.size
    if ((declared is not None and declared != len(body)) or size % 2
            or not 64000 <= size <= 480000
            or _WAVE_HEADER.unpack_from(body) != (
                b"RIFF", size + 36, b"WAVE", b"fmt ", 16, 1, 1,
                16000, 32000, 2, 16, b"data", size,
            )):
        raise BadRequest()
    return bytes(body)


def _valid_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _oracle_result(status: int, payload: object) -> dict:
    invalid = _error("upstream_error", "invalid_response")
    if status == 413:
        return _error("invalid_audio", "payload_too_large")
    if status in (401, 403):
        return _error("unavailable", "oracle_unauthorized")
    if status != 200:
        code = payload.get("code") if isinstance(payload, dict) else None
        if (isinstance(code, str) and payload.get("ok", False) is False
                and (status, code) in _API_ERRORS):
            return _error(*_API_ERRORS[status, code])
        return _error("upstream_error", "upstream_error")
    if (not isinstance(payload, dict) or payload.get("ok") is not True
            or not _valid_text(payload.get("provider")) or len(payload["provider"]) > 128
            or type(payload.get("elapsedMs")) is not int or payload["elapsedMs"] < 0
            or "match" not in payload):
        return invalid
    match = payload["match"]
    result = {"provider": payload["provider"], "status": payload.get("status")}
    if result["status"] == "no_match" and match is None:
        return result
    if (result["status"] != "matched" or not isinstance(match, dict)
            or not all(_valid_text(match.get(k)) for k in ("title", "artist"))):
        return invalid
    for key in _MATCH_TEXT:
        if match.get(key) is not None and (not _valid_text(match[key]) or len(match[key]) > 4096):
            return invalid
    for key in _MATCH_NUMBERS:
        value = match.get(key)
        if value is not None:
            types = (int, float) if key == "matchOffsetSec" else (int,)
            if (type(value) not in types or not -2**63 < value < 2**63
                    or (key != "matchOffsetSec" and value <= 0)):
                return invalid
    result["recognized"] = {k: match[k] for k in _MATCH_TEXT + _MATCH_NUMBERS if k in match}
    return result


def _forward(url: str, token: str, audio: bytes, attempt: str | None,
             request_id: str, deadline: float) -> dict:
    headers = {"Authorization": "Bearer " + token, "Content-Type": "audio/wav",
               "X-Request-ID": request_id, "Accept-Encoding": "identity"}
    if attempt:
        headers["X-Recognition-Attempt"] = attempt
    with requests.Session() as session:
        # Never inherit a workstation proxy, netrc identity, or a redirect target.
        session.trust_env = False
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise requests.Timeout()
        with session.post(url, data=audio, headers=headers, allow_redirects=False,
                          timeout=remaining, stream=True) as upstream:
            status = upstream.status_code
            if status in (401, 403, 413):
                return _oracle_result(status, None)
            if upstream.headers.get("Content-Encoding", "identity") != "identity":
                return _error("upstream_error", "invalid_response")
            body = bytearray()
            for part in upstream.iter_content(8192):
                if perf_counter() >= deadline:
                    raise requests.Timeout()
                body.extend(part)
                if len(body) > MAX_RESPONSE:
                    return _error("upstream_error", "invalid_response")
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                payload = None
            return _oracle_result(status, payload)


class _Limit:
    """Limit work until its actual completion, including overdue filesystem calls."""

    def __init__(self, maximum: int):
        self.slots = BoundedSemaphore(maximum)
        self.lock = Lock()
        self.recent = deque()
        self.executor = (None if monkey.is_module_patched("socket")
                         else ThreadPoolExecutor(max_workers=maximum))

    def allowed(self, count: int) -> bool:
        with self.lock:
            now = perf_counter()
            while self.recent and self.recent[0] <= now - 60:
                self.recent.popleft()
            if len(self.recent) >= count:
                return False
            self.recent.append(now)
            return True

    def run(self, work: Callable[[], Response], deadline: float,
            fallback: list[Response]) -> Response:
        def run_and_release() -> Response:
            try:
                return work()
            finally:
                self.slots.release()

        cooperative = self.executor is None
        try:
            if cooperative:
                job = gevent.spawn(run_and_release)
            else:
                job = self.executor.submit(run_and_release)
        except BaseException:
            self.slots.release()
            raise
        remaining = max(0, deadline - perf_counter())
        try:
            return job.get(timeout=remaining) if cooperative else job.result(timeout=remaining)
        except (gevent.Timeout, FutureTimeout):
            return fallback[0]


def _work(url: str, settings: dict, audio: bytes, attempt: str | None, request_id: str,
          user: User, client: ClientPrefs, deadline: float, fallback: list[Response]) -> Response:
    try:
        if monkey.is_module_patched("socket"):
            token = gevent.get_hub().threadpool.apply(load_oracle_access_token, (settings,))
        else:
            token = load_oracle_access_token(settings)
        if not token or "\n" in token or "\r" in token:
            return _response(_error("unavailable", "not_configured"))
        if monkey.is_module_patched("socket"):
            # requests' read timeout is an inactivity timeout, not a total budget.
            with gevent.Timeout(max(0, deadline - perf_counter()), requests.Timeout()):
                result = _forward(url, token, audio, attempt, request_id, deadline)
        else:
            result = _forward(url, token, audio, attempt, request_id, deadline)
    except AlbumDiscoverySettingsError:
        return _response(_error("unavailable", "not_configured"))
    except requests.Timeout:
        return fallback[0]
    except requests.RequestException:
        return _response(_error("upstream_error", "oracle_unreachable"))
    except Exception as exc:
        logger.warning("recognition request_id=%s upstream=%s", request_id, type(exc).__name__)
        return _response(_error("upstream_error", "upstream_error"))
    finally:
        del audio

    if result["status"] != "matched":
        return _response(result)
    # Publish a fully serialized fallback *before* any potentially blocking
    # library work. No partial groups or failures can lose a known match.
    fallback[0] = _response(dict(result, libraryStatus="unavailable", **empty_groups()))
    try:
        groups = match_library(result["recognized"], user, client, deadline)
        response = _response(dict(result, libraryStatus="ok", **groups))
        if perf_counter() < deadline:
            return response
    except Exception as exc:
        logger.warning("recognition request_id=%s library=%s", request_id, type(exc).__name__)
    return fallback[0]


def _positive(value: object, maximum: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError()
    return min(maximum, value)


@api.route("/recognizeSong.view", methods=["POST", "GET", "OPTIONS"],
           provide_automatic_options=False)
def recognize_song() -> Response:
    cfg = current_app.config["AUDIO_RECOGNITION"]
    attempt = request.headers.get("X-Recognition-Attempt")
    if not current_app.testing:
        # Production opens a connection in web.py. Never keep it while the
        # client is uploading or while Oracle is processing the window.
        close_connection()
    try:
        limit = _positive(cfg["max_upload_bytes"], MAX_AUDIO)
        maximum = _positive(cfg["max_concurrent"], 2)
        rate = _positive(cfg["requests_per_minute"], 120)
        timeout = float(cfg["timeout_seconds"])
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        return _response(_error("unavailable", "not_configured"))
    timeout = min(timeout, 10)
    deadline = g.supysonic_access_started_at + timeout - min(0.05, timeout / 10)
    fallback = [_response(_error("timeout", "proxy_timeout"))]
    if perf_counter() >= deadline:
        return fallback[0]
    if request.content_length is not None and request.content_length > limit:
        return _response(_error("invalid_audio", "payload_too_large"))
    limiter = current_app.extensions.get("recognition_limit")
    if limiter is None:
        limiter = current_app.extensions.setdefault("recognition_limit", _Limit(maximum))
    if not limiter.slots.acquire(blocking=False):
        return _response(_error("busy", "proxy_busy"))
    submitted = False
    try:
        prepared = _prepare(cfg, attempt, limit, deadline, fallback)
        if isinstance(prepared, Response):
            return prepared
        if not limiter.allowed(rate):
            return _response(_error("rate_limited", "proxy_rate_limited"))
        submitted = True
        return limiter.run(prepared, deadline, fallback)
    finally:
        if not submitted:
            limiter.slots.release()


def _prepare(cfg: dict, attempt: str | None, limit: int, deadline: float,
             fallback: list[Response]) -> Callable[[], Response] | Response:
    try:
        if monkey.is_module_patched("socket"):
            with gevent.Timeout(max(0, deadline - perf_counter()), TimeoutError()):
                audio = _audio(limit, attempt)
        else:
            audio = _audio(limit, attempt)
    except RequestEntityTooLarge:
        return _response(_error("invalid_audio", "payload_too_large"))
    except TimeoutError:
        return fallback[0]
    except (BadRequest, OSError):
        return _response(_error("invalid_audio", "invalid_audio"))
    if cfg.get("enabled") is not True:
        return _response(_error("unavailable", "disabled"))
    url = cfg.get("oracle_recognize_url")
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (not parsed or parsed.scheme != "https" or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.port == 0 or not parsed.path.endswith("/api/recognize")):
            raise ValueError()
    except ValueError:
        return _response(_error("unavailable", "not_configured"))

    if cfg.get("oracle_access_token_file"):
        settings = {"ALBUM_DISCOVERY": cfg}
    else:
        discovery = current_app.config["ALBUM_DISCOVERY"]
        try:
            base = urlsplit(discovery.get("oracle_url") or "")
            if (base.scheme != parsed.scheme or base.hostname != parsed.hostname
                    or (base.port or 443) != (parsed.port or 443)):
                return _response(_error("unavailable", "not_configured"))
        except (TypeError, ValueError, AttributeError):
            return _response(_error("unavailable", "not_configured"))
        settings = {"ALBUM_DISCOVERY": discovery}
    if perf_counter() >= deadline:
        return fallback[0]
    return partial(_work, url, settings, audio, attempt, g.supysonic_request_id,
                   request.user, request.client, deadline, fallback)
