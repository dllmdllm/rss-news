"""AI provider health alerts: transitions, reminders, delivery acknowledgement."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

import src.ai_health as AH

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
FAIL = {"ok": False, "reason": "requests_failed"}
QUOTA = {"ok": False, "reason": "insufficient_quota"}
OK = {"ok": True, "reason": ""}


def test_observe_reports_configuration_circuit_and_total_failure():
    observe = lambda **kw: AH.observe(**{"configured": True, "circuit_reason": "", "succeeded": 0,
                                        "failed": 0, **kw})
    assert observe(configured=False)["reason"] == "not_configured"
    assert observe(circuit_reason="invalid_api_key", failed=1)["reason"] == "invalid_api_key"
    failed = observe(failed=5, provider="abc")
    assert (failed["ok"], failed["reason"], failed["provider"]) == (False, "requests_failed", "abc")
    assert observe(succeeded=1, failed=4) == OK
    # Answers arrive, but every analysis fails the summary contract.
    assert observe(succeeded=6, answered=6, applied=0)["reason"] == "analysis_rejected"


def test_a_build_without_provider_answers_proves_nothing():
    # Nothing to analyse (all cached), or the shared budget ran out before
    # any request: neither failure nor recovery.
    assert AH.observe(configured=True, circuit_reason="", succeeded=0, failed=0)["unobserved"]
    assert AH.observe(configured=True, circuit_reason="", succeeded=0, failed=2)["unobserved"]
    blocked = {"failing_since": NOW.isoformat(), "reason": "insufficient_quota",
               "alerted_at": NOW.isoformat(), "probed_at": NOW.isoformat(), "provider": "abc"}
    quiet = AH.observe(configured=True, circuit_reason="", succeeded=0, failed=0, provider="abc")
    state, event = AH.evaluate(quiet, now=NOW + timedelta(hours=2), state=blocked)
    assert event is None and state == blocked
    # The backoff stays until a real answer arrives.
    assert AH.gate(now=NOW + timedelta(minutes=30), provider="abc", state=state) == "insufficient_quota"
    answered = AH.observe(configured=True, circuit_reason="", succeeded=1, failed=0, provider="abc")
    state, event = AH.evaluate(answered, now=NOW + timedelta(hours=3), state=state)
    assert event == {"kind": "recovered"} and state == {}


def test_quota_alerts_immediately_and_reminds_daily():
    state, event = AH.evaluate(QUOTA, now=NOW, state={})
    assert event["kind"] == "failing" and state["alerted_at"] == NOW.isoformat()
    state, event = AH.evaluate(QUOTA, now=NOW + timedelta(hours=5), state=state)
    assert event is None
    state, event = AH.evaluate(QUOTA, now=NOW + timedelta(hours=24), state=state)
    assert event["kind"] == "failing" and event["hours"] == pytest.approx(24)


def test_ordinary_failure_waits_an_hour_before_alerting():
    state, event = AH.evaluate(FAIL, now=NOW, state={})
    assert event is None and "alerted_at" not in state
    state, event = AH.evaluate(FAIL, now=NOW + timedelta(minutes=40), state=state)
    assert event is None
    state, event = AH.evaluate(FAIL, now=NOW + timedelta(minutes=60), state=state)
    assert event["kind"] == "failing"


def test_recovery_is_reported_only_after_an_alert():
    state, event = AH.evaluate(OK, now=NOW, state={"failing_since": NOW.isoformat(), "reason": "requests_failed"})
    assert state == {} and event is None
    alerted = {"failing_since": NOW.isoformat(), "reason": "insufficient_quota", "alerted_at": NOW.isoformat()}
    state, event = AH.evaluate(OK, now=NOW + timedelta(hours=2), state=alerted)
    assert state == {} and event == {"kind": "recovered"}


def test_region_refusal_backs_off_to_an_hourly_probe():
    region = {"ok": False, "reason": "unsupported_country_region_territory", "probed": True, "provider": "abc"}
    state, event = AH.evaluate(region, now=NOW, state={})
    assert event["kind"] == "failing" and state["probed_at"] == NOW.isoformat()
    assert AH.gate(now=NOW + timedelta(minutes=20), provider="abc", state=state) == region["reason"]
    # A skipped build keeps the stored failure without counting as a probe.
    skipped = {**region, "probed": False}
    state, event = AH.evaluate(skipped, now=NOW + timedelta(minutes=20), state=state)
    assert event is None and state["probed_at"] == NOW.isoformat()
    assert AH.gate(now=NOW + timedelta(minutes=60), provider="abc", state=state) == ""
    # A new endpoint or model is probed at once.
    assert AH.gate(now=NOW + timedelta(minutes=5), provider="new", state=state) == ""


def test_ordinary_failures_never_skip_ai():
    state, _ = AH.evaluate({**FAIL, "probed": True, "provider": "abc"}, now=NOW, state={})
    assert AH.gate(now=NOW + timedelta(minutes=1), provider="abc", state=state) == ""


def test_messages_are_cantonese_and_never_echo_unknown_text():
    failing = AH._format({"kind": "failing", "reason": "insufficient_quota", "hours": 30})
    assert "AI 分析停咗" in failing and "billing" in failing and "30 小時" in failing
    assert "HTTP 503" in AH._format({"kind": "failing", "reason": "http_503", "hours": 0})
    assert "香港" in AH._format({"kind": "failing", "reason": "unsupported_country_region_territory", "hours": 0})
    assert "恢復" in AH._format({"kind": "recovered"})


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(AH, "STATE_PATH", tmp_path / "ai_health.json")
    monkeypatch.setattr(AH, "NTFY_TOKEN", "test-token")
    sent = []

    def install(status=200, error=None):
        async def fake_send(session, text, priority=3):
            sent.append((text, priority))
            if error:
                raise error
            return status
        monkeypatch.setattr(AH, "_send_ntfy", fake_send)
    return tmp_path / "ai_health.json", sent, install


def test_failed_delivery_keeps_the_alert_pending(sandbox):
    path, sent, install = sandbox
    install(status=500)
    assert asyncio.run(AH.check_ai_health(QUOTA, now=NOW))["kind"] == "failing"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "alerted_at" not in saved and saved["reason"] == "insufficient_quota"
    install(status=200)
    asyncio.run(AH.check_ai_health(QUOTA, now=NOW + timedelta(minutes=20)))
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["alerted_at"] == (NOW + timedelta(minutes=20)).isoformat()
    assert len(sent) == 2 and sent[-1][1] == 4


def test_failed_recovery_delivery_retries_next_build(sandbox):
    path, sent, install = sandbox
    alerted = {"failing_since": NOW.isoformat(), "reason": "insufficient_quota", "alerted_at": NOW.isoformat()}
    path.write_text(json.dumps(alerted), encoding="utf-8")
    install(error=RuntimeError("offline"))
    asyncio.run(AH.check_ai_health(OK, now=NOW + timedelta(hours=1)))
    assert json.loads(path.read_text(encoding="utf-8")) == alerted
    install(status=200)
    assert asyncio.run(AH.check_ai_health(OK, now=NOW + timedelta(hours=2))) == {"kind": "recovered"}
    assert json.loads(path.read_text(encoding="utf-8")) == {}
