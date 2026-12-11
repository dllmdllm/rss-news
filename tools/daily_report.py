"""Daily health report for the morning ntfy heartbeat. Offline: reads docs/data only.

The pipeline's recurring failure is "green build, broken output": MiniMax
answered 429 for 37 days, Engadget and SkyPost were dead for a month, am730's
newest articles had no full text (2026-12-11 review). The heartbeat used to say
only "OK"; it now carries the few numbers that expose those failures at a
glance, with a ⚠️ section and a higher priority when one needs attention.

Prints the ntfy JSON body. Exits non-zero when the article index cannot be
read, so the workflow falls back to the plain heartbeat.
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.ai_health import _LABELS as AI_LABELS  # noqa: E402
from src.source_health import ZERO_ALERT_AFTER_HOURS as SILENT_HOURS  # noqa: E402

HKT = timezone(timedelta(hours=8))
WINDOW_HOURS = 24
# Below these shares the report flags the metric. After the AI backlog has
# caught up, both are normally well above (2026-12-11: full text 99%).
SUMMARY_MIN = 0.6
FULL_TEXT_MIN = 0.8
QUIET_SOURCE_HOURS = 6
# Text the pipeline never sends to AI by design (CLAUDE.md, text_status).
_NOT_ANALYSABLE = {"image-only", "title-only", "boilerplate", "withdrawn", "unavailable"}


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _when(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _share(part: int, whole: int) -> str:
    return f"{round(100 * part / whole)}%" if whole else "—"


def _hours(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours / 24:.1f} 日" if hours >= 48 else f"{round(hours)} 小時"


def build_report(docs: Path, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    data = Path(docs) / "data"
    index = json.loads((data / "articles_index.json").read_text(encoding="utf-8"))
    since = now - timedelta(hours=WINDOW_HOURS)
    recent = [a for a in index.get("articles", [])
              if (dt := _when(a.get("date"))) is not None and since <= dt <= now + timedelta(minutes=5)]

    eligible = [a for a in recent if (a.get("content_quality") or {}).get("text_status") not in _NOT_ANALYSABLE]
    # A valid but empty "limited" analysis is also "available": count only
    # articles that actually show a summary (partial ones included).
    summarised = sum(1 for a in eligible if a.get("analysis_status") == "available"
                     and (str(a.get("summary") or "").strip() or a.get("summary_points")))
    full_text = sum(1 for a in recent if (a.get("content_quality") or {}).get("fallback") == "none")
    body_failed = sum(1 for a in recent if a.get("body_status") == "failed")

    issues, lines = [], []
    lines.append(f"過去 {WINDOW_HOURS} 小時：{len(recent):,} 篇文")
    summary_line = f"AI 摘要：{summarised:,}／{len(eligible):,} 篇（{_share(summarised, len(eligible))}）"
    lines.append(summary_line)
    if eligible and summarised / len(eligible) < SUMMARY_MIN:
        issues.append(f"AI 摘要得 {_share(summarised, len(eligible))}，低過 {round(SUMMARY_MIN * 100)}%")
    full_line = f"全文：{full_text:,}／{len(recent):,} 篇（{_share(full_text, len(recent))}）"
    if body_failed:
        full_line += f"，抓唔到 {body_failed} 篇"
    lines.append(full_line)
    if recent and full_text / len(recent) < FULL_TEXT_MIN:
        issues.append(f"全文得 {_share(full_text, len(recent))}，低過 {round(FULL_TEXT_MIN * 100)}%")

    # Sources: silence is measured from each source's newest article, not
    # from fetch results (a frozen feed can keep answering 304 or re-listing
    # old items). A source without any article in the index has been silent
    # for longer than the retained window.
    latest = {}
    for a in index.get("articles", []):
        dt = _when(a.get("date"))
        if dt is not None and dt <= now + timedelta(minutes=5):
            source = a.get("source")
            if source and (source not in latest or dt > latest[source]):
                latest[source] = dt
    quiet, failed_fetch, partial_fetch = [], [], []
    for name, info in sorted((index.get("sources") or {}).items()):
        newest = latest.get(name)
        gap = now - newest if newest else None
        if gap is None:
            issues.append(f"{name} 超過 {SILENT_HOURS} 小時冇新文")
        elif gap >= timedelta(hours=SILENT_HOURS):
            issues.append(f"{name} {_hours(gap)}冇新文")
        elif gap >= timedelta(hours=QUIET_SOURCE_HOURS):
            quiet.append(f"{name}（{_hours(gap)}）")
        status = info.get("fetch_status") if isinstance(info, dict) else None
        if status == "failed":
            failed_fetch.append(name)
        elif status == "partial":
            partial_fetch.append(name)
    if failed_fetch:
        issues.append("今次抓取失敗：" + "、".join(failed_fetch))
    if quiet:
        lines.append("暫時冇新文：" + "、".join(quiet))
    if partial_fetch:
        lines.append("今次只抓到部分：" + "、".join(partial_fetch))

    ai = _read(data / "ai_health.json")
    if ai is None:
        lines.append("AI 狀態：未有記錄")
    elif not ai.get("reason"):
        lines.append("AI 狀態：正常")
    else:
        reason = str(ai["reason"])
        label = AI_LABELS.get(reason) or (f"HTTP {reason[5:]}" if reason.startswith("http_") else reason)
        since_fail = _when(ai.get("failing_since"))
        span = f"（已 {_hours(now - since_fail)}）" if since_fail else ""
        issues.append(f"AI 停咗：{label}{span}")

    updated = (_read(data / "build_status.json", {}) or {}).get("updated")
    if updated:
        lines.append(f"最後更新：{updated}")

    stamp = now.astimezone(HKT).strftime("%m-%d %H:%M")
    if issues:
        head = [f"⚠️ 要留意 {len(issues)} 樣：", *[f"• {item}" for item in issues], "—"]
        title = f"rss-news 每日報告 ⚠️ {stamp}"
    else:
        head = ["✅ 一切正常", "—"]
        title = f"rss-news 每日報告 {stamp}"
    return {"title": title, "message": "\n".join(head + lines), "priority": 4 if issues else 3}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("docs", nargs="?", default="docs")
    parser.add_argument("--topic", required=True)
    args = parser.parse_args(argv)
    try:
        report = build_report(Path(args.docs))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"daily report unavailable: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"topic": args.topic, **report}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
