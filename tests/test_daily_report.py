"""Morning health report carried by the daily ntfy heartbeat."""
import json
from datetime import datetime, timedelta, timezone

from tools import daily_report

NOW = datetime(2026, 12, 12, 0, 9, tzinfo=timezone.utc)  # 08:09 HKT


def article(aid, hours_ago, *, analysed=True, full=True, **extra):
    row = {"id": aid, "source": "S", "date": (NOW - timedelta(hours=hours_ago)).isoformat(),
           "analysis_status": "available" if analysed else "pending-budget",
           "content_quality": {"fallback": "none" if full else "rss-http-error"},
           "body_status": "available" if full else "failed"}
    row.update(extra)
    return row


def write_docs(tmp_path, articles, *, sources=None, health=None, ai=None, updated="2026-12-12 08:09 HKT"):
    data = tmp_path / "data"
    data.mkdir()
    (data / "articles_index.json").write_text(json.dumps(
        {"articles": articles, "sources": sources or {"S": {"fetch_status": "success"}}}), encoding="utf-8")
    (data / "source_health.json").write_text(json.dumps({"sources": health or {}}), encoding="utf-8")
    if ai is not None:
        (data / "ai_health.json").write_text(json.dumps(ai), encoding="utf-8")
    (data / "build_status.json").write_text(json.dumps({"updated": updated}), encoding="utf-8")
    return tmp_path


def test_healthy_day_reads_all_clear(tmp_path):
    docs = write_docs(tmp_path, [article(f"a{i}", i) for i in range(10)], ai={})
    report = daily_report.build_report(docs, now=NOW)
    assert report["priority"] == 3 and "⚠️" not in report["title"]
    lines = report["message"].splitlines()
    assert lines[0] == "✅ 一切正常"
    assert "過去 24 小時：10 篇文" in lines
    assert "AI 摘要：10／10 篇（100%）" in lines and "AI 狀態：正常" in lines
    assert "最後更新：2026-12-12 08:09 HKT" in lines


def test_problems_are_listed_first_with_high_priority(tmp_path):
    rows = [article("ok", 1), *[article(f"p{i}", 2, analysed=False, full=False) for i in range(4)]]
    health = {"Dead": {"zero_since": (NOW - timedelta(hours=30)).isoformat()},
              "Quiet": {"zero_since": (NOW - timedelta(hours=8)).isoformat()},
              "Blip": {"zero_since": (NOW - timedelta(hours=1)).isoformat()}}
    ai = {"reason": "insufficient_quota", "failing_since": (NOW - timedelta(hours=5)).isoformat()}
    sources = {"S": {"fetch_status": "success"}, "Broken": {"fetch_status": "failed"},
               "Cached": {"fetch_status": "not_modified"}}
    report = daily_report.build_report(write_docs(tmp_path, rows, sources=sources, health=health, ai=ai), now=NOW)
    message = report["message"]
    assert report["priority"] == 4 and "⚠️" in report["title"]
    assert message.startswith("⚠️ 要留意 4 樣：")
    assert "• AI 摘要得 20%，低過 60%" in message
    assert "• 全文得 20%，低過 80%" in message and "抓唔到 4 篇" in message
    assert "• Dead 30 小時冇新文" in message
    assert "暫時冇新文：Quiet（8 小時）" in message and "Blip" not in message
    assert "• AI 停咗：額度不足，請檢查 OpenAI billing（已 5 小時）" in message
    assert "今次抓取出錯：Broken" in message and "Cached" not in message


def test_window_and_ineligible_text_are_respected(tmp_path):
    rows = [article("new", 3), article("old", 30, analysed=False),
            article("image", 2, analysed=False, content_quality={"fallback": "none", "text_status": "image-only"})]
    report = daily_report.build_report(write_docs(tmp_path, rows, ai={}), now=NOW)
    assert "過去 24 小時：2 篇文" in report["message"]
    assert "AI 摘要：1／1 篇（100%）" in report["message"]


def test_missing_ai_record_is_reported_not_guessed(tmp_path):
    report = daily_report.build_report(write_docs(tmp_path, [article("a", 1)]), now=NOW)
    assert "AI 狀態：未有記錄" in report["message"]


def test_cli_prints_the_ntfy_body_and_fails_without_an_index(tmp_path, capsys):
    (tmp_path / "ok").mkdir()
    docs = write_docs(tmp_path / "ok", [article("a", 1)], ai={})
    assert daily_report.main([str(docs), "--topic", "news-rss"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["topic"] == "news-rss" and body["title"].startswith("rss-news 每日報告")
    assert daily_report.main([str(tmp_path / "missing"), "--topic", "news-rss"]) == 1


def test_heartbeat_sends_the_report_and_keeps_the_plain_fallback():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / ".github/workflows/update.yml").read_text(encoding="utf-8")
    heartbeat = source.split("- name: Daily heartbeat", 1)[1].split("- name:", 1)[0]
    assert "python tools/daily_report.py docs --topic \"$NTFY_TOPIC\"" in heartbeat
    assert "OK rss-news heartbeat" in heartbeat
    assert heartbeat.index("tools/daily_report.py") < heartbeat.index('response=$(curl -s -X POST "$NTFY_URL"')
