"""Budgeted OpenAI calls for music profiles, daily selection, chat and discovery."""

from contextlib import contextmanager
import hashlib
import json
import logging
import math
import time
from types import SimpleNamespace
from typing import Mapping, Optional, Tuple
from uuid import uuid4

import requests
from peewee import DatabaseError, SqliteDatabase

from .db import Meta
from .llm_client import LlmConfigError, _extract_upstream_error
from .metadata_budget import BudgetExceeded, BudgetUnavailable, MetadataBudget
from .metadata_pricing import (
    MAX_REQUEST_BYTES, MODEL, PROFILE_MODEL, ContextLimitExceeded,
    reserve_request_micro_usd, response_cost_micro_usd, validated_request_size,
)
from .track_metadata_config import get_track_metadata_llm_config


logger = logging.getLogger(__name__)
STATE_KEY = "openai_recommendation_backoff"
PROFILE_STATE_KEY = "openai_profile_sol_backoff"
DAILY_SOL_STATE_KEY = "openai_daily_sol_backoff"
DISCOVERY_STATE_KEY = "openai_album_discovery_backoff"
BUDGET_FIELDS = (
    "monthly_budget_usd", "budget_safety_buffer_usd", "daily_budget_usd",
    "budget_timezone",
)


class OpenAIRecommendationError(Exception):
    def __init__(self, message: str, *, reason: str = "unavailable",
                 retry_at: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.retry_at = retry_at


def recommendation_settings(config: object) -> dict:
    """Carry the authoritative shared budget without copying metadata secrets."""
    if isinstance(config, Mapping):
        if "RECOMMENDATION_AGENT" not in config:
            return dict(config)
        settings = dict(config.get("RECOMMENDATION_AGENT") or {})
        metadata = config.get("TRACK_METADATA_LLM") or {}
    else:
        settings = dict(getattr(config, "RECOMMENDATION_AGENT", {}) or {})
        metadata = getattr(config, "TRACK_METADATA_LLM", {}) or {}
    settings["_budget_config"] = {
        key: metadata[key] for key in BUDGET_FIELDS if key in metadata
    }
    return settings


def profile_request_model(settings: Mapping) -> str:
    return str(settings.get("profile_model") or settings.get("model") or "").strip()


def daily_request_model(settings: Mapping) -> str:
    return str(settings.get("daily_model") or PROFILE_MODEL).strip()


def discovery_request_model(settings: Mapping) -> str:
    return str(settings.get("discovery_model") or PROFILE_MODEL).strip()


def validate_recommendation_settings(config: object, *, workload: str = "chat") -> dict:
    settings = recommendation_settings(config)
    if settings.get("provider") != "openai" or settings.get("enabled") is not True:
        raise OpenAIRecommendationError("OpenAI recommendations are disabled.", reason="config")
    if str(settings.get("api_base_url", "")).rstrip("/") != "https://api.openai.com/v1":
        raise OpenAIRecommendationError("OpenAI recommendations require the official endpoint.", reason="config")
    if workload == "profile":
        settings["model"] = profile_request_model(settings)
        supported_models = (MODEL, PROFILE_MODEL)
    elif workload == "daily":
        settings["model"] = daily_request_model(settings)
        supported_models = (MODEL, PROFILE_MODEL)
    elif workload == "album_discovery":
        settings["model"] = discovery_request_model(settings)
        supported_models = (MODEL, PROFILE_MODEL)
    else:
        supported_models = (MODEL,)
    if settings.get("model") not in supported_models:
        raise OpenAIRecommendationError("Unsupported budgeted recommendation model.", reason="config")
    if settings["model"] == PROFILE_MODEL and settings.get("reasoning_effort") == "none":
        settings["reasoning_effort"] = "low"
    try:
        settings = get_track_metadata_llm_config(SimpleNamespace(TRACK_METADATA_LLM=settings))
        MetadataBudget(settings.get("_budget_config") or {})
        timeout = float(settings.get("timeout_seconds", 120))
        if not math.isfinite(timeout) or not 1 <= timeout <= 120:
            raise ValueError
        settings["timeout_seconds"] = timeout
        if settings.get("reasoning_effort", "low") not in ("none", "low", "medium", "high"):
            raise ValueError
    except (LlmConfigError, BudgetUnavailable, TypeError, ValueError):
        raise OpenAIRecommendationError("OpenAI recommendation settings are invalid.", reason="config") from None
    return settings


@contextmanager
def recommendation_lease(key: str, ttl_seconds: int = 600):
    """Short DB lease; no transaction is held across paid I/O."""
    if Meta._meta.database.in_transaction():
        raise OpenAIRecommendationError("Recommendation lease requires its own transaction.", reason="storage")
    if type(ttl_seconds) is not int or not 180 <= ttl_seconds <= 3600:
        raise OpenAIRecommendationError("Invalid recommendation lease duration.", reason="config")
    storage_key = "or:l:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:27]
    token = uuid4().hex
    encoded = json.dumps({"t": token, "u": int(time.time()) + ttl_seconds}, separators=(",", ":"))
    acquired = False
    database = Meta._meta.database
    transaction = database.atomic("IMMEDIATE") if isinstance(database.obj, SqliteDatabase) else database.atomic()
    try:
        with transaction:
            row = Meta.get_or_none(Meta.key == storage_key)
            if row is None:
                Meta.insert(key=storage_key, value=encoded).on_conflict_ignore().execute()
                row = Meta.get_or_none(Meta.key == storage_key)
                acquired = row is not None and row.value == encoded
            else:
                state = json.loads(row.value)
                if type(state.get("u")) is not int or not isinstance(state.get("t"), str):
                    raise ValueError
                if state["u"] <= int(time.time()):
                    acquired = Meta.update(value=encoded).where(
                        Meta.key == storage_key, Meta.value == row.value,
                    ).execute() == 1
    except (DatabaseError, ValueError, TypeError, AttributeError):
        raise OpenAIRecommendationError("Recommendation lease storage is unavailable.", reason="storage") from None
    try:
        yield acquired
    finally:
        if acquired:
            try:
                Meta.delete().where(Meta.key == storage_key, Meta.value == encoded).execute()
            except DatabaseError:
                logger.warning("openai_recommendation_lease_release_failed")


def _read_state(key: str) -> Tuple[dict, Optional[str]]:
    row = Meta.get_or_none(Meta.key == key)
    if row is None:
        return {"n": 0, "u": 0, "hard": False, "accounting": False}, None
    try:
        state = json.loads(row.value)
        required = {"n", "u", "hard"}
        if (not isinstance(state, dict) or not required <= set(state) <= required | {"accounting"}
                or type(state["n"]) is not int
                or not 0 <= state["n"] <= 4 or type(state["u"]) is not int
                or type(state["hard"]) is not bool
                or type(state.get("accounting", False)) is not bool
                or (state.get("accounting") and not state["hard"])):
            raise ValueError
        # A legacy hard pause may have been caused by uncertain accounting.
        state.setdefault("accounting", key == STATE_KEY and state["hard"])
        return state, row.value
    except (TypeError, ValueError):
        raise OpenAIRecommendationError("Recommendation backoff state is invalid.", reason="storage") from None


def _pause(
    key: str, state: dict, observed: Optional[str], *,
    hard: bool = False, retry_after: int = 0, accounting: bool = False,
) -> int:
    count = min(4, state["n"] + 1)
    deadline = int(time.time()) + max(min(300 * 2 ** (count - 1), 1800), retry_after)
    value = json.dumps(
        {"n": count, "u": deadline, "hard": hard or accounting, "accounting": accounting},
        separators=(",", ":"),
    )
    if accounting:
        (_, created) = Meta.get_or_create(key=key, defaults={"value": value})
        if not created:
            Meta.update(value=value).where(Meta.key == key).execute()
    elif observed is None:
        Meta.insert(key=key, value=value).on_conflict_ignore().execute()
    else:
        # A failure reported during another workload's accounting stop cannot replace it.
        Meta.update(value=value).where(Meta.key == key, Meta.value == observed).execute()
    return deadline


def _provider_failure(workload: str, state: dict, details: dict) -> tuple[bool, str]:
    """Classify the rejection without persisting a provider body or user text."""
    status = details.get("upstreamStatus")
    if details.get("quotaExhausted"):
        return True, "quota"
    if status in (401, 403):
        return True, "access"
    if details.get("retryable") or status in (408, 409):
        return False, "temporary"
    if workload == "metadata_match" and status in (400, 422):
        # A single input can be rejected independently of other artists. The
        # input marker prevents replay. Stop on consecutive bad requests.
        return state["n"] > 0, "metadata_request"
    return True, "rejected"


def _validate_json(value: object, schema: Mapping[str, object]) -> None:
    """Validate the deliberately small schema vocabulary used by these prompts."""
    if "anyOf" in schema:
        for variant in schema["anyOf"]:
            try:
                _validate_json(value, variant)
                return
            except ValueError:
                continue
        raise ValueError("No structured output variant matched.")
    kind = schema.get("type")
    valid = {
        "object": isinstance(value, dict), "array": isinstance(value, list),
        "string": isinstance(value, str), "integer": type(value) is int,
        "number": type(value) is int or (type(value) is float and math.isfinite(value)),
        "boolean": type(value) is bool, "null": value is None,
    }.get(kind, False)
    if not valid or ("enum" in schema and value not in schema["enum"]):
        raise ValueError("Invalid structured recommendation output.")
    if kind == "object":
        properties = schema.get("properties", {})
        if not set(schema.get("required", [])).issubset(value):
            raise ValueError("Missing structured output fields.")
        if schema.get("additionalProperties") is False and set(value) - set(properties):
            raise ValueError("Unexpected structured output fields.")
        for key, child in value.items():
            if key in properties:
                _validate_json(child, properties[key])
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", math.inf):
            raise ValueError("Invalid structured array length.")
        for child in value:
            _validate_json(child, schema["items"])
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 16000):
            raise ValueError("Invalid structured text length.")
    elif kind in ("number", "integer"):
        if not schema.get("minimum", -math.inf) <= value <= schema.get("maximum", math.inf):
            raise ValueError("Invalid structured number.")


def _count_responses_input(settings: Mapping, payload: dict) -> int:
    # These fields define the model input, including the structured output schema.
    count_payload = {key: payload[key] for key in ("model", "input", "text", "reasoning")}
    try:
        response = requests.post(
            "https://api.openai.com/v1/responses/input_tokens",
            headers={"Authorization": "Bearer " + settings["api_key"]},
            json=count_payload, timeout=settings["timeout_seconds"], allow_redirects=False,
        )
        try:
            result = response.json() if response.status_code in (200, 400) else None
            if response.status_code == 400:
                error = result.get("error") if isinstance(result, dict) else None
                if isinstance(error, dict) and error.get("code") == "context_length_exceeded":
                    raise ContextLimitExceeded("Recommendation exceeds the Sol context window.")
                result = None
        finally:
            response.close()
    except (requests.RequestException, ValueError):
        result = None
    if (not isinstance(result, dict) or result.get("object") != "response.input_tokens"
            or type(result.get("input_tokens")) is not int or result["input_tokens"] < 1):
        raise OpenAIRecommendationError("OpenAI input token count unavailable.", reason="preflight")
    return result["input_tokens"]


def _structured_response_text(result: dict) -> str:
    if result.get("status") != "completed" or result.get("error"):
        raise ValueError
    messages = [item for item in result["output"] if item["type"] == "message"
                and item.get("phase") != "commentary"]
    if (len(messages) != 1 or messages[0].get("role") != "assistant"
            or messages[0].get("status", "completed") != "completed"):
        raise ValueError
    content = messages[0]["content"]
    if not content or any(part["type"] != "output_text" for part in content):
        raise ValueError
    return "".join(part["text"] for part in content)


def request_recommendation_json(config: object, messages: list, schema: dict, *,
                                workload: str, max_output_tokens: int = 4096,
                                reasoning_effort: Optional[str] = None) -> dict:
    """Authorize one generation and settle before parsing or exposing its content."""
    if workload not in ("profile", "daily", "chat", "style", "album_discovery", "metadata_match"):
        raise OpenAIRecommendationError("Invalid recommendation workload.", reason="config")
    settings = validate_recommendation_settings(config, workload=workload)
    model = settings["model"]
    wrapped = dict(schema) if "schema" in schema else {
        "name": "music_" + workload, "strict": True, "schema": schema,
    }
    discovery = workload == "album_discovery"
    use_responses = model == PROFILE_MODEL and workload in ("album_discovery", "daily")
    kind = "responses" if use_responses else "text"
    effort = settings.get("reasoning_effort", "low") if reasoning_effort is None else reasoning_effort
    if effort not in ("none", "low", "medium", "high"):
        raise OpenAIRecommendationError("Invalid recommendation reasoning effort.", reason="config")
    payload = {"model": model, "service_tier": "default", "store": False}
    if use_responses:
        endpoint = "https://api.openai.com/v1/responses"
        payload.update(input=messages, max_output_tokens=max_output_tokens, reasoning={"effort": effort},
                       text={"format": {**wrapped, "type": "json_schema"}})
    else:
        endpoint = "https://api.openai.com/v1/chat/completions"
        payload.update(messages=messages, max_completion_tokens=max_output_tokens, reasoning_effort=effort,
                       response_format={"type": "json_schema", "json_schema": wrapped})
    try:
        size = validated_request_size(payload, kind, model)
        budget = MetadataBudget(settings["_budget_config"])
        state_key = PROFILE_STATE_KEY if model == PROFILE_MODEL else STATE_KEY
        if discovery:
            state_key = DISCOVERY_STATE_KEY
        elif workload == "daily" and use_responses:
            state_key = DAILY_SOL_STATE_KEY
        provider_lease = "provider/album-discovery" if discovery else "provider"
        with recommendation_lease(provider_lease) as acquired:
            if not acquired:
                raise OpenAIRecommendationError("OpenAI recommendations are busy.", reason="busy")
            shared_state, shared_version = _read_state(STATE_KEY)
            if shared_state["accounting"]:
                raise OpenAIRecommendationError(
                    "OpenAI recommendations are paused.", reason="paused", retry_at=shared_state["u"],
                )
            state, state_version = (
                _read_state(state_key) if state_key != STATE_KEY else (shared_state, shared_version)
            )
            if state["hard"] or state["u"] > int(time.time()):
                raise OpenAIRecommendationError("OpenAI recommendations are paused.", reason="paused", retry_at=state["u"])
            measured = _count_responses_input(settings, payload) if use_responses and size > MAX_REQUEST_BYTES else None
            allowance = reserve_request_micro_usd(payload, kind, model=model, measured_input_tokens=measured)
            try:
                reservation = budget.reserve("recommendation_" + workload, allowance)
            except BudgetExceeded:
                if not use_responses or measured is not None:
                    raise
                # An exact count may fit when the small-request byte estimate did not.
                measured = _count_responses_input(settings, payload)
                allowance = reserve_request_micro_usd(payload, kind, model=model, measured_input_tokens=measured)
                reservation = budget.reserve("recommendation_" + workload, allowance)
            try:
                response = requests.post(
                    endpoint,
                    headers={"Authorization": "Bearer " + settings["api_key"],
                             "Content-Type": "application/json"},
                    json=payload, timeout=settings["timeout_seconds"],
                    allow_redirects=False,
                )
            except requests.RequestException:
                deadline = _pause(state_key, state, state_version)
                raise OpenAIRecommendationError("OpenAI request failed; its reservation was retained.", reason="network", retry_at=deadline) from None
            try:
                if response.status_code != 200:
                    details = _extract_upstream_error(response, api_key=settings["api_key"])
                    # Never infer zero billable usage from an HTTP status alone.
                    hard, category = _provider_failure(workload, state, details)
                    retry_hint = details.get("retryAfterSeconds", 0)
                    retry_hint = min(86400, max(0, int(retry_hint))) if isinstance(retry_hint, (int, float)) and math.isfinite(retry_hint) else 0
                    deadline = _pause(state_key, state, state_version, hard=hard, retry_after=retry_hint)
                    logger.warning(
                        "openai_recommendation_rejected workload=%s status=%s category=%s hard=%s retry_at=%s",
                        workload, response.status_code, category, hard, deadline,
                    )
                    raise OpenAIRecommendationError("OpenAI rejected the recommendation request.", reason="upstream", retry_at=deadline)
                try:
                    result = response.json()
                except ValueError:
                    result = None
            finally:
                response.close()
            cost = response_cost_micro_usd(result, model=model, kind=kind) if isinstance(result, dict) else None
            if cost is None:
                _pause(STATE_KEY, shared_state, shared_version, accounting=True)
                raise OpenAIRecommendationError("OpenAI usage could not be verified; reservation retained.", reason="accounting")
            try:
                budget.settle(reservation, cost)
            except BudgetUnavailable:
                _pause(STATE_KEY, shared_state, shared_version, accounting=True)
                raise
            if cost > allowance:
                _pause(STATE_KEY, shared_state, shared_version, accounting=True)
                raise OpenAIRecommendationError("OpenAI usage exceeded its reservation.", reason="accounting")
            if state_version is not None:
                Meta.delete().where(Meta.key == state_key, Meta.value == state_version).execute()
            logger.info("openai_recommendation_accounted workload=%s cost_micro_usd=%s model=%s",
                        workload, cost, model)
            if (use_responses and result.get("status") == "incomplete"
                    and isinstance(result.get("incomplete_details"), dict)
                    and result["incomplete_details"].get("reason") == "max_output_tokens"):
                raise OpenAIRecommendationError("OpenAI output token limit reached.", reason="output_limit")
            try:
                if use_responses:
                    content = _structured_response_text(result)
                else:
                    choice = result["choices"][0]
                    if choice.get("finish_reason") != "stop" or choice["message"].get("refusal"):
                        raise ValueError
                    content = choice["message"]["content"]
                parsed = json.loads(content)
                _validate_json(parsed, wrapped["schema"])
                if not isinstance(parsed, dict):
                    raise ValueError
                return parsed
            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                raise OpenAIRecommendationError("OpenAI returned invalid recommendation JSON.", reason="invalid_response") from None
    except ContextLimitExceeded:
        raise OpenAIRecommendationError("Recommendation exceeds the Sol context window.", reason="context_limit") from None
    except BudgetExceeded as exc:
        raise OpenAIRecommendationError("The shared OpenAI spending budget is exhausted.", reason="budget", retry_at=int(exc.reset_at.timestamp())) from None
    except (BudgetUnavailable, DatabaseError, LlmConfigError):
        raise OpenAIRecommendationError("OpenAI recommendation accounting is unavailable.", reason="accounting") from None
