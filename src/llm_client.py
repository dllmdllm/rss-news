"""Thin wrapper around the OpenAI Chat Completions endpoint.

Every AI caller (analyse, title/body translation, panel and entity digests)
shares this HTTP shape. Callers keep their own prompts, token caps, timeouts
and retry loops; this module only performs one request and reports
``(raw_text, error_dict, http_status)``.

MiniMax was replaced on 2026-12-11 after its plan lapsed: from 2026-11-04 every
request returned HTTP 429 and each build still spent about 370 seconds retrying.
A billing/quota/auth failure now opens a per-process circuit: later calls in the
same build return immediately with ``{"type": "circuit_open"}`` and no request.
"""
import asyncio
import hashlib
import os
from urllib.parse import urlparse

import aiohttp

LLM_PROVIDER = "openai"
LLM_API_KEY = os.getenv("OPENAI_API_KEY", "")
# gpt-6-luna is OpenAI's efficient high-volume model ($0.10 / $0.50 per 1M
# input/output tokens, 2026-12). Override with the OPENAI_MODEL secret.
LLM_MODEL = os.getenv("OPENAI_MODEL", "").strip() or "gpt-6-luna"
LLM_URL = (os.getenv("OPENAI_BASE_URL", "").strip() or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
# Structured JSON output needs no reasoning, and reasoning tokens count against
# max_completion_tokens: with reasoning left on, a JSON answer can be truncated.
# Set the variable to an empty string to omit the parameter for an
# OpenAI-compatible provider that rejects it without naming the parameter.
REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "none").strip()

# OpenAI reports quota/billing problems as HTTP 429 too. Retrying them never
# restores access, so they must not be treated like a temporary rate limit.
# unsupported_country_region_territory: OpenAI refuses requests from regions
# outside its supported list, which excludes Hong Kong (checked 2026-12-11).
_FATAL_CODES = {
    "insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached",
    "billing_not_active", "invalid_api_key", "account_deactivated", "model_not_found",
    "unsupported_country_region_territory",
}
_RETRY_TYPES = {"server_error", "rate_limit_exceeded", "requests", "tokens",
                "overloaded_error", "rate_limit_error", "api_error"}
_FINISH_TO_STOP = {"stop": "end_turn", "length": "max_tokens", "content_filter": "refusal",
                   "tool_calls": "tool_use", "function_call": "tool_use"}

_circuit = {"open": False, "reason": ""}
_unsupported_reasoning = {"model": None}
# Provider answers seen by this process: the only evidence ai_health accepts
# for recovery. A build that sent nothing proves nothing either way.
_responses = {"ok": 0, "failed": 0}


def circuit_open() -> bool:
    return _circuit["open"]


def circuit_reason() -> str:
    return _circuit["reason"]


def reset_circuit() -> None:
    _circuit.update(open=False, reason="")
    _responses.update(ok=0, failed=0)


def response_counts() -> tuple[int, int]:
    """(HTTP 200 answers, other answers) received by this process."""
    return _responses["ok"], _responses["failed"]


def open_circuit(reason: str) -> None:
    """Skip every AI call in this process (used by the hourly probe gate)."""
    _circuit.update(open=True, reason=reason)


def provider_fingerprint() -> str:
    """Short hash of endpoint host + model, so a configuration change ends a
    backoff at once. Never derived from the key; stored in public state."""
    host = urlparse(LLM_URL).hostname or ""
    return hashlib.sha256(f"{host}|{LLM_MODEL}".encode("utf-8")).hexdigest()[:12]


def _error_code(err: dict, status: int) -> str:
    # Only known machine codes are kept: never a provider message or a key.
    for key in ("code", "type"):
        value = err.get(key)
        if isinstance(value, str) and value in _FATAL_CODES:
            return value
    return f"http_{int(status)}"


def is_fatal(err: dict, status: int) -> bool:
    """Errors that no retry inside this build can fix."""
    if status in (401, 403):
        return True
    code = err.get("code") if isinstance(err.get("code"), str) else ""
    kind = err.get("type") if isinstance(err.get("type"), str) else ""
    return code in _FATAL_CODES or kind in _FATAL_CODES


def should_retry(err: dict, status: int) -> bool:
    if err.get("type") == "circuit_open" or is_fatal(err, status):
        return False
    return status == 429 or status >= 500 or err.get("type") in _RETRY_TYPES or err.get("code") in _RETRY_TYPES


def _trip(err: dict, status: int) -> None:
    if not _circuit["open"]:
        _circuit.update(open=True, reason=_error_code(err, status))
        print(f"[llm] {LLM_PROVIDER} unavailable for this build: {_circuit['reason']} (HTTP {status})")


async def post_messages(
    session:    aiohttp.ClientSession,
    *,
    system:     str,
    user_text:  str,
    max_tokens: int,
    timeout:    float,
    connect:    float = 20,
    thinking:   dict | None = None,
    metadata:   dict | None = None,
) -> tuple[str, dict, int]:
    """POST one system + user message. Returns (raw_text, error_dict, http_status).

    ``thinking`` is accepted for caller compatibility; reasoning is controlled
    by OPENAI_REASONING_EFFORT. Per-request timeout is required: aiohttp drops
    the session default when a request-level timeout is set.
    """
    if _circuit["open"]:
        return "", {"type": "circuit_open", "code": _circuit["reason"]}, 0
    payload: dict = {
        "model":                 LLM_MODEL,
        "messages":              [{"role": "system", "content": system},
                                  {"role": "user", "content": user_text}],
        "max_completion_tokens": int(max_tokens),
    }
    if REASONING_EFFORT and _unsupported_reasoning["model"] != LLM_MODEL:
        payload["reasoning_effort"] = REASONING_EFFORT
    for _attempt in range(2):
        try:
            async with session.post(
                LLM_URL,
                headers={
                    "Authorization": f"Bearer {LLM_API_KEY}",
                    "Content-Type":  "application/json",
                },
                json=dict(payload),
                timeout=aiohttp.ClientTimeout(total=timeout, connect=connect),
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except ValueError:
                    # A gateway can answer 401/403 with an HTML page: keep the
                    # status so the answer is still classified and counted.
                    data = None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            # Connection, TLS and timeout failures never produce an
            # answer: count them, or a provider that never responds would
            # leave every build "unobserved" and no outage alert would
            # fire. Cancellation (our own budget) is not a failure.
            _responses["failed"] += 1
            raise
        data = data if isinstance(data, dict) else {}
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        # A model without reasoning support rejects the parameter: send the
        # same request once without it and remember that for this process.
        if (status == 400 and err.get("param") == "reasoning_effort"
                and "reasoning_effort" in payload):
            _unsupported_reasoning["model"] = LLM_MODEL
            payload.pop("reasoning_effort")
            continue
        break
    if metadata is not None:
        metadata["http_status"] = status
    answered = status == 200 and not err and isinstance(data.get("choices"), list)
    _responses["ok" if answered else "failed"] += 1
    if is_fatal(err, status):
        _trip(err, status)
    choices = data.get("choices") if isinstance(data.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    content = message.get("content")
    raw = content.strip() if isinstance(content, str) else ""
    if metadata is not None:
        finish = choice.get("finish_reason")
        if isinstance(finish, str):
            metadata["stop_reason"] = _FINISH_TO_STOP.get(finish, "other")
        usage = data.get("usage")
        if isinstance(usage, dict):
            for key, target in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
                value = usage.get(key)
                if type(value) is int and 0 <= value <= 1_000_000_000:
                    metadata[target] = value
        metadata["text_blocks"] = 1 if raw else 0
    return raw, err, status
