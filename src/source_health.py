"""Dead-source detection — catch feeds that quietly stop producing articles.

Motivation (2026-07-25): SkyPost 要聞 and Engadget 中文 both sat at 0
articles for over a month without anyone noticing. Nothing was broken
loudly enough to show up: the build stayed green, every stage reported
ok, and `_fetch_skypost()` returns `error=None` even when it collects
zero articles, so `articles.json` just carried `effective_count: 0`
forever. This is the same silent-failure class CLAUDE.md already
records for 東網娛樂 ("error=None 所以冇人發現") — the third time it
has bitten, hence a general mechanism rather than another per-fetcher
patch.

A single empty cycle means nothing (upstream hiccups, quiet news hours,
HTTP 304 on a slow feed), so a source has to stay empty for
ZERO_ALERT_AFTER_HOURS before it is called dead. Alerting follows
guardian.yml's shape: fire once on the healthy→dead transition, send a
🟢 when it comes back, and re-nag only every REMIND_EVERY_HOURS while
it stays dead.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from src.breaking_alert import NTFY_TOKEN, _send_ntfy

STATE_PATH = Path(__file__).parent.parent / "docs" / "data" / "source_health.json"

# A source must produce nothing for this long before we call it dead. Long
# enough to ride out an upstream outage or a slow news night, short enough
# that a genuinely dead feed surfaces the next day instead of next month.
ZERO_ALERT_AFTER_HOURS = 24
REMIND_EVERY_HOURS     = 24


def _load_state() -> dict:
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sources"), dict):
                return data
        except Exception as exc:
            print(f"[source-health] state load failed: {exc!r}")
    return {"sources": {}}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def evaluate_sources(source_stats: dict, *, now: datetime | None = None, state: dict | None = None) -> tuple[dict, list[dict]]:
    """Fold this build's per-source counts into the persistent health state.

    Returns (new_state, events) where each event is
    {"source", "kind": "dead"|"recovered", "hours"}. Pure bookkeeping —
    no I/O — so tests can drive it directly with a fake clock.
    """
    now = now or datetime.now(timezone.utc)
    state = state or {"sources": {}}
    tracked = dict(state.get("sources") or {})
    events: list[dict] = []

    for name, stats in (source_stats or {}).items():
        stats = stats or {}
        # Retained history is availability, not proof this feed parsed today.
        count = stats.get("fresh_count", stats.get("count", stats.get("effective_count", 0)))
        if stats.get("error"):
            count = 0
        elif stats.get("not_modified"):
            # A validated 304 is a successful observation, even with no batch.
            count = max(count or 0, 1)
        entry = dict(tracked.get(name) or {})

        if count and count > 0:
            # Recovered — only worth announcing if we had called it dead.
            if entry.get("alerted_at"):
                events.append({"source": name, "kind": "recovered", "hours": 0.0})
            tracked.pop(name, None)
            continue

        zero_since = _parse(entry.get("zero_since")) or now
        entry["zero_since"] = zero_since.isoformat()
        hours = (now - zero_since).total_seconds() / 3600

        last_alert = _parse(entry.get("alerted_at"))
        due = (
            hours >= ZERO_ALERT_AFTER_HOURS
            and (last_alert is None or (now - last_alert).total_seconds() / 3600 >= REMIND_EVERY_HOURS)
        )
        if due:
            entry["alerted_at"] = now.isoformat()
            events.append({"source": name, "kind": "dead", "hours": hours})
        tracked[name] = entry

    return {"sources": tracked}, events


def _format(event: dict) -> str:
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    name = esc(event["source"])
    if event["kind"] == "recovered":
        return f"🟢 <b>來源恢復</b>：{name} 又有新文章"
    days = event["hours"] / 24
    span = f"{days:.1f} 日" if days >= 1 else f"{event['hours']:.0f} 小時"
    return (
        f"🟠 <b>來源斷更</b>：{name}\n"
        f"連續 {span} 抓唔到任何文章，可能係網站改版／關閉。"
    )


async def check_source_health(source_stats: dict, *, now: datetime | None = None) -> list[dict]:
    """Update the health state and push an ntfy note on any transition."""
    now = now or datetime.now(timezone.utc)
    state = _load_state()
    new_state, events = evaluate_sources(source_stats, now=now, state=state)
    # Persist transitions as pending before sending: cancellation/crash during
    # delivery must not consume the reminder window either.
    delivered_state = {"sources": {k: dict(v) for k, v in new_state["sources"].items()}}
    if events:
        for event in events:
            name = event["source"]
            previous = (state.get("sources") or {}).get(name) or {}
            if event["kind"] == "recovered":
                new_state["sources"][name] = dict(previous)
            elif previous.get("alerted_at"):
                new_state["sources"][name]["alerted_at"] = previous["alerted_at"]
            else:
                new_state["sources"][name].pop("alerted_at", None)
    _save_state(new_state)

    if not events:
        return events
    for e in events:
        print(f"[source-health] {e['kind']}: {e['source']} ({e['hours']:.0f}h)")
    if not NTFY_TOKEN:
        raise RuntimeError("NTFY_TOKEN missing; source-health delivery pending")

    failed = False
    async with aiohttp.ClientSession() as session:
        for e in events:
            try:
                status = await _send_ntfy(session, _format(e), priority=3)
                if not 200 <= status < 300:
                    raise RuntimeError(f"ntfy returned {status}")
            except Exception as exc:
                failed = True
                print("[source-health] send failed; delivery pending")
            else:
                name = e["source"]
                if name in delivered_state["sources"]:
                    new_state["sources"][name] = delivered_state["sources"][name]
                else:
                    new_state["sources"].pop(name, None)
            _save_state(new_state)
    if failed:
        raise RuntimeError("source-health notification delivery failed")
    return events


PIPELINE_STATE_PATH = Path(os.getenv('RSS_NEWS_HEALTH_STATE', str(
    Path.home() / 'rss-news-state' / 'pipeline_health.json'))).expanduser()


def record_pipeline_health(source_stats: dict, steps: dict, expected_sources: list[str], *, now=None) -> dict:
    """Count actual feed observations and consecutive AI failures, never retained rows.

    Persist counters before delivery, independently of commit/push. Pending events
    survive a failed send and an interrupted build.
    """
    now = now or datetime.now(timezone.utc)
    try:
        previous = json.loads(PIPELINE_STATE_PATH.read_text(encoding='utf-8'))
        if not isinstance(previous, dict):
            raise ValueError('invalid health state')
    except FileNotFoundError:
        previous = {}
    except (ValueError, OSError):
        print('[source-health] WARNING: pipeline state unreadable; counters unknown')
        previous = {}
    successful = sum(
        bool((stats := source_stats.get(name) or {})) and not stats.get('error') and
        bool(stats.get('not_modified') or stats.get('fresh_count', stats.get('count', 0)))
        for name in expected_sources
    )
    total = len(expected_sources)
    ratio = successful / total if total else 0
    last_success = previous.get('last_successful_fetch_at')
    if successful:
        observed = _parse((steps.get("fetch") or {}).get("observed_at"))
        last_success = (observed or now).isoformat()
    failures = dict(previous.get('consecutive_failures') or {})
    conditions = []
    if ratio < .5:
        conditions.append('source-health: fewer than 50% sources fetched successfully')
    for name in ('translate', 'analyse'):
        row = steps.get(name) or {}
        failures[name] = 0 if row.get('ok') is True else failures.get(name, 0) + 1
        if failures[name] >= 3:
            conditions.append(f'{name}: {failures[name]} consecutive failed builds')
    pending = []
    # Alert on a threshold crossing, retry pending deliveries, then remind at
    # most every six hours. Counter changes alone must not create new alerts.
    signature = ['source-health' if c.startswith('source-health') else c.split(':')[0] for c in conditions]
    delivered_at = _parse(previous.get('delivered_at'))
    due = (signature != previous.get('conditions') or
           signature != previous.get('delivered_conditions') or not delivered_at or
           (now - delivered_at).total_seconds() >= 21600)
    if conditions and (previous.get('pending') or due):
        pending = conditions
    result = dict(ok=not conditions, successful_sources=successful, total_sources=total,
                  success_ratio=ratio, last_successful_fetch_at=last_success,
                  consecutive_failures=failures, pending=pending,
                  observed_at=now.isoformat(), conditions=signature,
                  delivered_conditions=previous.get('delivered_conditions', []),
                  delivered_at=previous.get('delivered_at'))
    _save_pipeline_state(result)
    return result


def _save_pipeline_state(state):
    PIPELINE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PIPELINE_STATE_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, PIPELINE_STATE_PATH)


async def notify_pipeline_health(state: dict) -> None:
    if not state.get('pending'):
        return
    if not NTFY_TOKEN:
        raise RuntimeError('NTFY_TOKEN missing; pipeline health alert pending')
    async with aiohttp.ClientSession() as session:
        status = await _send_ntfy(session, '🔴 rss-news source-health\n' + '\n'.join(state['pending']), priority=4)
        if not 200 <= status < 300:
            raise RuntimeError(f'pipeline health ntfy returned {status}')
    state['pending'] = []
    state['delivered_conditions'] = state['conditions']
    state['delivered_at'] = datetime.now(timezone.utc).isoformat()
    _save_pipeline_state(state)
