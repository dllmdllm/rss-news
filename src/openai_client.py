"""Shared OpenAI Chat Completions transport; retries remain with callers."""
import os

import aiohttp

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "") or "gpt-4o-mini"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
_RETRY_ERR_TYPES = {"overloaded_error", "rate_limit_error", "api_error",
                    "server_error", "rate_limit_exceeded", "engine_overloaded"}


def should_retry(err: dict, status: int) -> bool:
    if status in (400, 401, 403):
        return False
    return status == 429 or status >= 500 or err.get("type") in _RETRY_ERR_TYPES


async def post_messages(
    session: aiohttp.ClientSession,
    *,
    system: str,
    user_text: str,
    max_tokens: int,
    timeout: float,
    connect: float = 20,
    thinking: dict | None = None,
    metadata: dict | None = None,
    response_format: dict | None = None,
) -> tuple[str, dict, int]:
    """Return (text, error, HTTP status), propagating transport/timeouts.

    `thinking` is accepted for caller compatibility and intentionally omitted.
    Keep total and connect limits even when overriding the session timeout.
    """
    if not OPENAI_API_KEY:
        if metadata is not None:
            metadata['http_status'] = 0
            metadata['text_blocks'] = 0
        return "", {"type": "provider_disabled", "message": "OPENAI_API_KEY empty"}, 0
    payload = {"model": OPENAI_MODEL, "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user_text}]}
    if response_format is not None:
        payload["response_format"] = response_format
    async with session.post(
        OPENAI_URL,
        headers={"Authorization": "Bearer " + OPENAI_API_KEY,
                 "Content-Type": "application/json"},
        json=payload,
        timeout=aiohttp.ClientTimeout(total=timeout, connect=connect),
    ) as resp:
        status = resp.status
        if metadata is not None:
            metadata['http_status'] = status
        data = await resp.json(content_type=None)
    err = data.get("error") or {}
    if not isinstance(err, dict):
        err = {}
    if status >= 400:
        err = dict(err)
        err.setdefault("type", "rate_limit_error" if status == 429 else
                       "api_error" if status >= 500 else "request_error")
    choices = data.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    content = message.get("content")
    raw = content.strip() if isinstance(content, str) else ""
    if metadata is not None:
        reason = choice.get('finish_reason')
        if isinstance(reason, str):
            metadata['stop_reason'] = {'stop': 'end_turn', 'length': 'max_tokens',
                'tool_calls': 'tool_use', 'function_call': 'tool_use',
                'content_filter': 'refusal'}.get(reason, 'other')
        usage = data.get('usage')
        if isinstance(usage, dict):
            for source, target in (('prompt_tokens', 'input_tokens'),
                                   ('completion_tokens', 'output_tokens')):
                value = usage.get(source)
                if type(value) is int and 0 <= value <= 1_000_000_000:
                    metadata[target] = value
        # Preserve diagnostics' text-block count for the one plain-text message.
        metadata['text_blocks'] = int(isinstance(content, str))
    return raw, err, status
