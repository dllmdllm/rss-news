"""AI-provider health: alert when analysis keeps failing.

Motivation (2026-12-11 review): MiniMax answered every request with HTTP 429
from 2026-11-04 to 2026-12-11. The build stayed green, no stage alert fired,
and the site showed no AI summaries for 37 days before anyone noticed. A
provider failure is now tracked like a dead source: one ntfy alert when the
AI stops working, a reminder every REMIND_EVERY_HOURS, and a 🟢 on recovery.

State lives in docs/data/ai_health.json, which update.yml must stage, or the
failing-since clock resets on every checkout.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from src.breaking_alert import NTFY_TOKEN, _send_ntfy

STATE_PATH = Path(__file__).parent.parent / "docs" / "data" / "ai_health.json"

# Ordinary failures (timeouts, 5xx, unparseable output) must persist this long
# before alerting; quota, billing, auth, model and region errors alert at once.
FAIL_ALERT_AFTER_MINUTES = 60
REMIND_EVERY_HOURS = 24
# After a provider refusal that no retry can fix, AI calls are skipped until
# this probe interval passes, so an unpaid or region-blocked account is not
# hit 72 times a day. A changed endpoint/model probes immediately.
PROBE_EVERY_MINUTES = 60
_BACKOFF = {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached",
            "billing_not_active", "invalid_api_key", "account_deactivated",
            "model_not_found", "unsupported_country_region_territory", "http_401", "http_403"}
_IMMEDIATE = _BACKOFF | {"not_configured"}
_LABELS = {
    "insufficient_quota": "額度不足，請檢查 OpenAI billing",
    "credit_balance_exhausted": "預付額度已用完",
    "billing_hard_limit_reached": "已達每月消費上限",
    "billing_not_active": "帳戶未啟用 billing",
    "invalid_api_key": "API key 無效",
    "account_deactivated": "帳戶已停用",
    "model_not_found": "搵唔到 model，請檢查 OPENAI_MODEL",
    "unsupported_country_region_territory": "OpenAI 唔支援呢個地區（香港 IP 會被拒）",
    "not_configured": "未設定 OPENAI_API_KEY",
    "requests_failed": "所有 AI 請求都失敗",
    "analysis_rejected": "AI 有回覆，但摘要格式全部唔合格",
}


def observe(*, configured: bool, circuit_reason: str, succeeded: int, failed: int,
            answered: int = 0, applied: int = 0, probed: bool = True, provider: str = "") -> dict:
    """Summarise one build's AI stages. Pure: no I/O.

    ``succeeded``/``failed`` count provider answers (llm_client); only an
    actual successful answer proves recovery. A build that sent no request,
    or too few to judge, is "unobserved" and leaves the stored state alone.
    ``answered``/``applied`` are the analysis stage's HTTP 200 answers and
    applied results. ``probed`` is False when the backoff gate skipped AI.
    """
    failing = lambda reason: {"ok": False, "reason": reason, "probed": probed, "provider": provider}
    if not configured:
        return failing("not_configured")
    if circuit_reason:
        return failing(circuit_reason)
    if answered >= 3 and applied == 0:
        return failing("analysis_rejected")
    if succeeded:
        return {"ok": True, "reason": ""}
    if failed >= 3:
        return failing("requests_failed")
    return {"ok": None, "reason": "", "unobserved": True}


def gate(*, now: datetime, provider: str, state: dict | None = None) -> str:
    """Reason to skip all AI calls this build, or "" to allow them."""
    state = _load_state() if state is None else state
    reason = state.get("reason", "")
    if reason not in _BACKOFF or state.get("provider") != provider:
        return ""
    probed = _parse(state.get("probed_at"))
    if probed is None or now - probed >= timedelta(minutes=PROBE_EVERY_MINUTES):
        return ""
    return reason


def _parse(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def evaluate(observation: dict, *, now: datetime, state: dict | None) -> tuple[dict, dict | None]:
    """Fold one observation into the persistent state. Returns (state, event)."""
    state = dict(state or {})
    if observation.get("unobserved"):
        return state, None
    if observation.get("ok"):
        event = {"kind": "recovered"} if state.get("alerted_at") else None
        return {}, event
    reason = str(observation.get("reason") or "requests_failed")
    since = _parse(state.get("failing_since")) or now
    new = {"failing_since": since.isoformat(), "reason": reason}
    if observation.get("provider"):
        new["provider"] = observation["provider"]
    probed = now if observation.get("probed", True) else _parse(state.get("probed_at"))
    if probed is not None:
        new["probed_at"] = probed.isoformat()
    last = _parse(state.get("alerted_at"))
    failing_minutes = (now - since).total_seconds() / 60
    due_first = last is None and (reason in _IMMEDIATE or failing_minutes >= FAIL_ALERT_AFTER_MINUTES)
    due_again = last is not None and (now - last) >= timedelta(hours=REMIND_EVERY_HOURS)
    if last is not None:
        new["alerted_at"] = last.isoformat()
    if due_first or due_again:
        new["alerted_at"] = now.isoformat()
        return new, {"kind": "failing", "reason": reason, "hours": failing_minutes / 60}
    return new, None


def _format(event: dict) -> str:
    if event["kind"] == "recovered":
        return "🟢 <b>AI 分析恢復</b>：AI 摘要已重新生成"
    reason = event.get("reason", "")
    label = _LABELS.get(reason) or (f"HTTP {reason[5:]}" if reason.startswith("http_") else reason)
    hours = event.get("hours", 0)
    span = f"，已持續 {hours:.0f} 小時" if hours >= 1 else ""
    return f"🔴 <b>AI 分析停咗</b>：{label}{span}。網站暫時冇新 AI 摘要。"


def _load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _pending(state: dict, previous: dict, event: dict) -> dict:
    """State to keep until ntfy acknowledges the event, so a failed or
    interrupted delivery is retried by the next build."""
    if event["kind"] == "recovered":
        return dict(previous)
    pending = dict(state)
    if previous.get("alerted_at"):
        pending["alerted_at"] = previous["alerted_at"]
    else:
        pending.pop("alerted_at", None)
    return pending


async def check_ai_health(observation: dict, *, now: datetime | None = None) -> dict | None:
    """Persist the AI health state and push an ntfy note on a transition."""
    now = now or datetime.now(timezone.utc)
    previous = _load_state()
    state, event = evaluate(observation, now=now, state=previous)
    if not event:
        _save_state(state)
        return None
    print(f"[ai-health] {event['kind']}: {event.get('reason', '')}")
    if not NTFY_TOKEN:
        _save_state(state)
        return event
    # Persist as pending first, the same order as source_health: a crash or
    # cancellation during delivery must not consume the alert.
    _save_state(_pending(state, previous, event))
    try:
        async with aiohttp.ClientSession() as session:
            status = await _send_ntfy(session, _format(event),
                                      priority=4 if event["kind"] == "failing" else 3)
        if not 200 <= status < 300:
            raise RuntimeError(f"ntfy returned {status}")
    except Exception as exc:
        print(f"[ai-health] send failed: {type(exc).__name__}")
        return event
    _save_state(state)
    return event
