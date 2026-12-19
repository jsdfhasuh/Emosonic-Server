"""Unattended metadata processing with persistent pre-request spending checks."""

import json
import logging
import math
from datetime import datetime, timedelta
from typing import Mapping, Optional

import requests
from peewee import Case, JOIN

from .db import Meta, Track, TrackMetadata, TrackMetadataEnrichmentTask, now
from .llm_client import LlmConfigError, LlmTimeoutError, LlmUpstreamError
from .logging_utils import format_log_event
from .metadata_budget import BudgetExceeded, BudgetUnavailable, MetadataBudget
from .metadata_pricing import reserve_request_micro_usd, response_cost_micro_usd
from .metadata_provider_backoff import decode_backoff, read_backoff, record_transient_failure, reset_backoff
from .metadata_provider_errors import safe_metadata_error_details, transport_error_details
from .scanner_func.scanner_track_enrich import (
    LLMMetadataProvider, TrackMetadataInvalidResponseError, TrackMetadataProviderError,
    TrackMetadataQuotaError, _claimTrackMetadataEnrichmentTask, _recoverStaleTrackMetadataTasks,
    applyTrackMetadataEnrichment, buildTrackMetadataInput, recordTrackEnrichmentAttempt,
)
from .scanner_func.scanner_review_tasks import createLowConfidenceTrackMetadataReviewTask
from .track_metadata_quality import is_high_quality_track_metadata, is_llm_track_metadata
from .track_metadata_web import (
    WebMetadataIdentityError, WebMetadataProvider, WebMetadataResultRejected, post_web_response,
)


logger = logging.getLogger(__name__)
PAUSE_KEY = "metadata_paid_pause"
WEB_REASON = "automatic_web_lookup"
WEB_PAUSE_KEY = "metadata_web_budget_pause"
IMPORT_STYLE_REASON = "import_style"


def queue_import_style(track: Track) -> None:
    """Mark a newly indexed recording without inferring import time from its file."""
    task = TrackMetadataEnrichmentTask
    task.insert(track=track, status=task.STATUS_PENDING, reason=IMPORT_STYLE_REASON).on_conflict_ignore().execute()


class MetadataProviderPaused(Exception):
    def __init__(self, deadline: datetime, reason: str) -> None:
        super().__init__("Metadata provider is paused.")
        self.deadline = deadline
        self.reason = reason


def _check_provider_pause() -> Optional[str]:
    pause = Meta.get_or_none(Meta.key == PAUSE_KEY)
    if pause and int(pause.value) > datetime.now().timestamp():
        raise MetadataProviderPaused(datetime.fromtimestamp(int(pause.value)), "metadata_budget_paused")
    observed = read_backoff()
    deadline = decode_backoff(observed)["u"]
    if deadline > datetime.now().timestamp():
        raise MetadataProviderPaused(datetime.fromtimestamp(deadline), "provider_backoff")
    return observed


def _transient_error_details(error: Exception) -> dict:
    if isinstance(error, (LlmConfigError, TrackMetadataQuotaError)):
        return {}
    if not isinstance(error, (TrackMetadataProviderError, LlmUpstreamError, LlmTimeoutError)):
        return {}
    details = getattr(error, "details", {})
    if details.get("quotaExhausted") or details.get("retryable") is not True:
        return {}
    status = details.get("upstreamStatus")
    transport = details.get("transportError")
    if not ((type(status) is int and (status in (408, 429) or 500 <= status <= 599))
            or (status is None and transport in ("timeout", "network"))):
        return {}
    retry_after = details.get("retryAfterSeconds", 0)
    if type(retry_after) not in (int, float) or not math.isfinite(retry_after) or retry_after < 0:
        retry_after = 0
    return {"upstream_status": status, "transport_error": transport if transport in ("timeout", "network") else None,
            "retry_after": min(math.ceil(retry_after), 86400)}


def budget_is_configured(config: Mapping[str, object]) -> bool:
    return "monthly_budget_usd" in config or bool(config.get("web_search_enabled", False))


class BudgetedMetadataProvider:
    name = "llm"
    source = "llm"

    def __init__(self, config: Mapping[str, object]) -> None:
        self.config = dict(config)
        if self.config.get("api_base_url", "").rstrip("/") != "https://api.openai.com/v1":
            raise LlmConfigError("Budgeted metadata requires the official OpenAI endpoint.")
        if self.config.get("model") != "gpt-6-luna":
            raise LlmConfigError("No verified metadata price configuration for this model.")
        self.model = self.config["model"]
        self.api_key = str(self.config.get("api_key") or "")
        if not self.api_key:
            raise LlmConfigError("Metadata API key is required.")
        self.web_enabled = self.config.get("web_search_enabled", False) is True
        self.import_style_enabled = self.web_enabled and self.config.get("import_style_search_enabled", True) is True
        self.budget = MetadataBudget(self.config)
        self.text_provider = LLMMetadataProvider(self.config, self._text_request)

    def _request(self, payload: dict, kind: str, before_request=None) -> dict:
        observed_backoff = _check_provider_pause()
        payload = dict(payload, service_tier="default")
        reservation = self.budget.reserve(kind, reserve_request_micro_usd(payload, kind=kind))
        # A durable attempt marker precedes network I/O, but follows budget approval.
        if before_request is not None:
            try:
                before_request()
            except Exception:
                # Nothing was sent. A failed refund still fails closed in the ledger.
                self.budget.settle(reservation, 0)
                raise
        if kind == "web":
            response = post_web_response(self.api_key, payload, timeout_seconds=60)
        else:
            try:
                result = requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": "Bearer " + self.api_key},
                    json=payload, timeout=60, allow_redirects=False,
                )
            except requests.RequestException as error:
                raise LlmUpstreamError("Metadata request outcome is unknown; allowance retained.",
                                       transport_error_details(error)) from None
            try:
                if result.status_code != 200:
                    raise LlmUpstreamError("Metadata API request failed; allowance retained.",
                                           safe_metadata_error_details(result, api_key=self.api_key))
                try:
                    response = result.json()
                except ValueError:
                    raise LlmUpstreamError("Metadata API returned invalid JSON; allowance retained.") from None
            finally:
                result.close()
        cost = response_cost_micro_usd(response, model=self.model, kind=kind)
        if cost is None:
            raise BudgetUnavailable("Metadata usage is unavailable; request allowance retained.")
        self.budget.settle(reservation, cost)
        reset_backoff(observed_backoff)
        logger.info(format_log_event("track_metadata_enrichment", "metadata_budget_settled",
                                     kind=kind, cost_micro_usd=cost))
        return response

    def _text_request(self, payload: dict) -> dict:
        return self._request(payload, "text")

    def enrich(self, track_input: Mapping[str, object]) -> dict:
        bounded = {key: value[:1024] if isinstance(value, str) else value
                   for key, value in track_input.items() if key != "path_hints"}
        return self.text_provider.enrich(bounded)

    def enrich_web(self, track_input: Mapping[str, object], before_request) -> dict:
        return WebMetadataProvider(
            self.config, request_callback=lambda payload: self._request(payload, "web", before_request),
        ).enrich(track_input)


def _read_raw(metadata: TrackMetadata) -> dict:
    try:
        raw = json.loads(metadata.raw_json or "{}")
    except (ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _needs_web(metadata: TrackMetadata, track: Track, import_style: bool = False) -> bool:
    return bool(metadata is not None
                and metadata.track_last_modification == track.last_modification
                and is_llm_track_metadata(metadata)
                and (import_style or not is_high_quality_track_metadata(metadata) or not metadata.language)
                and "web_lookup" not in _read_raw(metadata))


def _candidate_query(web: bool, include_imports: bool = True):
    task, metadata = TrackMetadataEnrichmentTask, TrackMetadata
    imported = Case(None, ((task.reason == IMPORT_STYLE_REASON, 1),), 0)
    query = (Track.select(Track, imported.alias("style_pending"))
             .join(metadata, JOIN.LEFT_OUTER, on=(metadata.track == Track.id))
             .switch(Track).join(task, JOIN.LEFT_OUTER, on=(task.track == Track.id)))
    due = (task.id.is_null() | ((task.status != task.STATUS_RUNNING)
           & (task.next_retry_at.is_null() | (task.next_retry_at <= now()))
           & ((task.status != task.STATUS_FAILED) | (task.reason == task.REASON_PROVIDER_QUOTA))))
    if web:
        no_semantics = ((metadata.mood_json.is_null() | (metadata.mood_json == "[]"))
                        & (metadata.scene_json.is_null() | (metadata.scene_json == "[]"))
                        & (metadata.tags_json.is_null() | (metadata.tags_json == "[]"))
                        & metadata.energy.is_null() & metadata.valence.is_null()
                        & metadata.danceability.is_null())
        needs_web = (metadata.confidence.is_null() | (metadata.confidence < 0.5)
                     | metadata.language.is_null() | (metadata.language == "") | no_semantics)
        if include_imports:
            needs_web |= task.reason == IMPORT_STYLE_REASON
        eligible = ((metadata.track_last_modification == Track.last_modification)
                    & ((metadata.provider == "llm") | (metadata.source == "llm"))
                    & needs_web
                    & (metadata.raw_json.is_null() | ~metadata.raw_json.contains('"web_lookup"')))
    else:
        eligible = metadata.id.is_null() | (metadata.track_last_modification != Track.last_modification)
    return query.where(due, eligible).order_by(imported.desc(), Track.created.desc(), Track.id)


def _metadata_dict(metadata: TrackMetadata) -> dict:
    result = {name: getattr(metadata, name) for name in (
        "language", "summary", "energy", "valence", "danceability", "confidence",
        "provider", "source", "model",
    )}
    result.update(mood=metadata.get_moods(), scene=metadata.get_scenes(), tags=metadata.get_tags())
    return result


def merge_web_result(metadata: TrackMetadata, candidate: dict, *, import_style: bool = False) -> dict:
    """Keep useful existing metadata unless an evidence-backed candidate improves it."""
    base = _metadata_dict(metadata)
    quality_probe = TrackMetadata(
        provider="llm", source="llm", confidence=candidate.get("confidence"),
        mood_json=json.dumps(candidate.get("mood") or []),
        scene_json=json.dumps(candidate.get("scene") or []),
        tags_json=json.dumps(candidate.get("tags") or []),
        **{name: candidate.get(name) for name in ("energy", "valence", "danceability")},
    )
    improved = (is_high_quality_track_metadata(quality_probe)
                and float(candidate.get("confidence") or 0) >= float(metadata.confidence or 0))
    result = {**base, **candidate} if improved else dict(base)
    if improved and is_high_quality_track_metadata(metadata):
        for field in ("language", "summary", "mood", "scene", "tags",
                      "energy", "valence", "danceability"):
            if result.get(field) is None or result.get(field) == [] or result.get(field) == "":
                result[field] = base[field]
    evidence = dict(candidate.get("raw", {}).get("web_lookup", {}))
    if import_style:
        # A style check cannot replace a good local description or audio measurements.
        if is_high_quality_track_metadata(metadata):
            result = dict(base)
            improved = False
        for key in ("language", "energy", "valence", "danceability"):
            if base[key] is not None:
                result[key] = base[key]
        fields = {"style", "genre", "tags"}.intersection(evidence.get("sourced_fields", []))
        sourced = (evidence.get("identity_verified") is True and any(
            fields.intersection(source.get("supported_fields", []))
            for source in evidence.get("sources", [])
        ))
        result["tags"] = base["tags"]
        if sourced and candidate.get("tags"):
            result["tags"] = list(dict.fromkeys([*base["tags"], *candidate["tags"]]))[:8]
            improved = True
    if not result.get("language") and candidate.get("language"):
        result["language"] = candidate["language"]
    raw = _read_raw(metadata)
    raw["web_lookup"] = {
        **evidence, "status": "completed" if improved else "inconclusive",
        "track_last_modification": metadata.track_last_modification,
        "finished_at": now().isoformat(), "previous_metadata": base,
    }
    result["raw"] = raw
    return result


def _mark_web_attempt(metadata: TrackMetadata) -> None:
    original = metadata.raw_json
    raw = _read_raw(metadata)
    if "web_lookup" in raw:
        raise BudgetUnavailable("This recording already has a web lookup attempt.")
    raw["web_lookup"] = {"status": "started", "started_at": now().isoformat(),
                         "track_last_modification": metadata.track_last_modification}
    updated = TrackMetadata.update(raw_json=json.dumps(raw, ensure_ascii=False)).where(
        TrackMetadata.id == metadata.id,
        TrackMetadata.raw_json.is_null() if original is None else TrackMetadata.raw_json == original,
        TrackMetadata.track_last_modification == metadata.track_last_modification,
    ).execute()
    if updated != 1:
        raise BudgetUnavailable("Metadata changed before its web request.")
    metadata.raw_json = json.dumps(raw, ensure_ascii=False)


def _finish_web_error(metadata: TrackMetadata, error: Exception) -> None:
    raw = _read_raw(metadata)
    marker = raw.get("web_lookup")
    if isinstance(marker, dict) and marker.get("status") == "started":
        marker.update(status="failed", error_type=type(error).__name__, finished_at=now().isoformat())
        TrackMetadata.update(raw_json=json.dumps(raw, ensure_ascii=False)).where(
            TrackMetadata.id == metadata.id,
            TrackMetadata.track_last_modification == metadata.track_last_modification,
            TrackMetadata.raw_json == metadata.raw_json,
        ).execute()


def _skip_web_identity(metadata: TrackMetadata, error: WebMetadataIdentityError) -> None:
    original = metadata.raw_json
    raw = _read_raw(metadata)
    if "web_lookup" in raw:
        raise BudgetUnavailable("Metadata changed before its identity skip.")
    raw["web_lookup"] = {
        "status": "skipped", "reason": "invalid_identity", "request_sent": False,
        "error_type": type(error).__name__, "finished_at": now().isoformat(),
        "track_last_modification": metadata.track_last_modification,
    }
    updated = TrackMetadata.update(raw_json=json.dumps(raw, ensure_ascii=False)).where(
        TrackMetadata.id == metadata.id,
        TrackMetadata.raw_json.is_null() if original is None else TrackMetadata.raw_json == original,
        TrackMetadata.track_last_modification == metadata.track_last_modification,
    ).execute()
    if updated != 1:
        raise BudgetUnavailable("Metadata changed before its identity skip.")


def _pause_until(deadline: datetime, key: str = PAUSE_KEY) -> None:
    value = str(int(deadline.timestamp()))
    for _ in range(8):
        row, created = Meta.get_or_create(key=key, defaults={"value": value})
        if created or int(row.value) >= int(value):
            return
        if Meta.update(value=value).where(Meta.key == key, Meta.value == row.value).execute():
            return
    raise BudgetUnavailable("Could not persist metadata pause.")


def runAutomaticMetadataPass(limit: int, provider: BudgetedMetadataProvider,
                             stale_lock_seconds: int = 900, **unused) -> dict:
    summary = {"selected": 0, "enriched": 0, "web_enriched": 0, "failed": 0,
               "skipped": 0, "budget_paused": False, "provider_paused": False, "tracks": []}
    try:
        _check_provider_pause()
    except MetadataProviderPaused as error:
        summary["budget_paused" if error.reason == "metadata_budget_paused" else "provider_paused"] = True
        return summary
    # Generic stale-claim recovery replaces the reason. Preserve pending imports
    # until a paid web attempt has its own durable marker.
    current_time = now()
    if stale_lock_seconds > 0:
        tasks = TrackMetadataEnrichmentTask
        tasks.update(status=tasks.STATUS_RETRY, locked_at=None, next_retry_at=current_time,
                     updated_at=current_time).where(
            tasks.reason == IMPORT_STYLE_REASON, tasks.status == tasks.STATUS_RUNNING,
            tasks.locked_at < current_time - timedelta(seconds=stale_lock_seconds),
        ).execute()
    _recoverStaleTrackMetadataTasks(current_time, stale_lock_seconds)
    web_pause = Meta.get_or_none(Meta.key == WEB_PAUSE_KEY)
    web_enabled = provider.web_enabled and (not web_pause or int(web_pause.value) <= datetime.now().timestamp())
    include_imports = getattr(provider, "import_style_enabled", provider.web_enabled)
    text_limit = max(1, limit - 1) if web_enabled else limit
    for web, batch_limit in ((False, text_limit), (True, limit)):
        if web and not web_enabled:
            continue
        remaining = min(batch_limit, max(0, limit - summary["selected"]))
        if not remaining:
            continue
        for track in list(_candidate_query(web, include_imports).limit(remaining)):
            imported = bool(track.style_pending)
            import_style = imported and include_imports
            reason = IMPORT_STYLE_REASON if imported else (WEB_REASON if web else "automatic_metadata")
            task = _claimTrackMetadataEnrichmentTask(track, reason, respect_schedule=True)
            if task is None:
                summary["skipped"] += 1
                continue
            # Recheck after claiming: another worker may have finished this candidate.
            track = Track.get_by_id(track.id)
            metadata = TrackMetadata.get_or_none(TrackMetadata.track == track)
            current = metadata is not None and metadata.track_last_modification == track.last_modification
            if (web and not _needs_web(metadata, track, import_style)) or (not web and current):
                recordTrackEnrichmentAttempt(track, provider, "completed", reason=reason)
                summary["skipped"] += 1
                continue
            summary["selected"] += 1
            original_mtime = track.last_modification
            try:
                track_input = buildTrackMetadataInput(track, include_path_hints=False)
                if web:
                    result = provider.enrich_web(track_input, lambda: _mark_web_attempt(metadata))
                    result = merge_web_result(metadata, result, import_style=import_style)
                else:
                    result = provider.enrich(track_input)
                if Track.get_by_id(track.id).last_modification != original_mtime:
                    recordTrackEnrichmentAttempt(track, provider, "pending", reason="tag_updated")
                    summary["skipped"] += 1
                    continue
                applied = applyTrackMetadataEnrichment(track, result)
                createLowConfidenceTrackMetadataReviewTask(track, applied)
                recordTrackEnrichmentAttempt(track, provider, "completed", reason=WEB_REASON if web else reason)
                summary["enriched"] += 1
                summary["web_enriched"] += int(web)
                summary["tracks"].append({"id": str(track.id), "stage": "web" if web else "text"})
            except MetadataProviderPaused as error:
                recordTrackEnrichmentAttempt(track, provider, "retry", reason=reason if imported else error.reason,
                                             next_retry_at=error.deadline)
                summary["budget_paused" if error.reason == "metadata_budget_paused" else "provider_paused"] = True
                return summary
            except WebMetadataIdentityError as error:
                if not web:
                    raise
                with TrackMetadata._meta.database.atomic():
                    _skip_web_identity(metadata, error)
                    recordTrackEnrichmentAttempt(
                        track, provider, "skipped", reason="invalid_web_identity",
                        error=type(error).__name__,
                    )
                summary["skipped"] += 1
                logger.info(format_log_event(
                    "track_metadata_enrichment", "metadata_identity_skipped",
                    error_type=type(error).__name__, stage="web",
                ))
            except (BudgetExceeded, BudgetUnavailable) as error:
                if web:
                    _finish_web_error(metadata, error)
                reset = getattr(error, "reset_at", None)
                deadline = reset if reset is not None else datetime.now().astimezone() + timedelta(hours=24)
                # The conservative web reservation can exceed the remaining budget
                # while smaller, independently budgeted text requests still fit.
                web_only = web and isinstance(error, BudgetExceeded) and error.reason in ("day_limit", "month_limit")
                _pause_until(deadline, WEB_PAUSE_KEY if web_only else PAUSE_KEY)
                recordTrackEnrichmentAttempt(
                    track, provider, "retry", reason=reason if imported else "metadata_budget_paused",
                    next_retry_at=datetime.fromtimestamp(deadline.timestamp()),
                )
                summary["budget_paused"] = True
                logger.warning(format_log_event("track_metadata_enrichment", "metadata_budget_paused",
                                                error_type=type(error).__name__))
                return summary
            except (WebMetadataResultRejected, TrackMetadataInvalidResponseError) as error:
                if web:
                    _finish_web_error(metadata, error)
                recordTrackEnrichmentAttempt(
                    track, provider, "retry", reason=reason if imported and not web else "invalid_response",
                    error=type(error).__name__, next_retry_at=now() + timedelta(days=1),
                )
                summary["failed"] += 1
                logger.warning(format_log_event(
                    "track_metadata_enrichment", "metadata_result_rejected",
                    error_type=type(error).__name__, stage="web" if web else "text",
                ))
                continue
            except Exception as error:
                if web:
                    _finish_web_error(metadata, error)
                transient = _transient_error_details(error)
                if transient:
                    deadline, failures = record_transient_failure(transient["retry_after"])
                    reason = "provider_backoff"
                    summary["provider_paused"] = True
                else:
                    deadline = datetime.now().astimezone() + timedelta(days=1)
                    _pause_until(deadline)
                    failures = None
                    reason = "provider_error"
                    summary["provider_paused"] = True
                if imported and (not web or "web_lookup" not in _read_raw(metadata)):
                    reason = IMPORT_STYLE_REASON
                recordTrackEnrichmentAttempt(track, provider, "retry", reason=reason,
                                             error=type(error).__name__,
                                             next_retry_at=datetime.fromtimestamp(deadline.timestamp()))
                summary["failed"] += 1
                details = getattr(error, "details", {})
                status = details.get("upstreamStatus")
                logger.warning(format_log_event("track_metadata_enrichment", "metadata_background_retry",
                    error_type=type(error).__name__, failure_class="transient" if transient else "hard",
                    consecutive_failures=failures,
                    upstream_status=status if type(status) is int and 100 <= status <= 599 else None,
                    quota_exhausted=details.get("quotaExhausted") is True,
                    transport_error=transient.get("transport_error"),
                    retry_after_seconds=max(0, math.ceil(deadline.timestamp() - datetime.now().timestamp()))))
                return summary
    return summary
