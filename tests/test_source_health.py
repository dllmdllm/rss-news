import json
from datetime import datetime, timedelta, timezone

import pytest

from src import source_health as SH


NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def _stats(**counts):
    return {name: {"effective_count": n} for name, n in counts.items()}


def test_healthy_source_is_not_tracked():
    state, events = SH.evaluate_sources(_stats(**{"RTHK 本地": 20}), now=NOW)
    assert state["sources"] == {}
    assert events == []


def test_first_zero_cycle_starts_clock_without_alerting():
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    assert events == []
    assert state["sources"]["SkyPost"]["zero_since"] == NOW.isoformat()


def test_no_alert_before_threshold():
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    later = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS - 1)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=later, state=state)
    assert events == []


def test_alerts_once_threshold_is_crossed():
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    later = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=later, state=state)
    assert [e["kind"] for e in events] == ["dead"]
    assert events[0]["source"] == "SkyPost"


def test_does_not_renag_every_build_while_dead():
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    t1 = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t1, state=state)
    assert len(events) == 1
    # 20 minutes later — the very next build — must stay quiet.
    t2 = t1 + timedelta(minutes=20)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t2, state=state)
    assert events == []


def test_reminds_again_after_remind_window():
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    t1 = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS)
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t1, state=state)
    t2 = t1 + timedelta(hours=SH.REMIND_EVERY_HOURS)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t2, state=state)
    assert [e["kind"] for e in events] == ["dead"]


def test_recovery_emits_event_and_clears_state():
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    t1 = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS)
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t1, state=state)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 5}), now=t1, state=state)
    assert [e["kind"] for e in events] == ["recovered"]
    assert state["sources"] == {}


def test_silent_recovery_when_never_alerted():
    # Zero for one cycle then back — nobody needs to hear about it.
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    state, events = SH.evaluate_sources(_stats(**{"SkyPost": 3}), now=NOW, state=state)
    assert events == []
    assert state["sources"] == {}


def test_falls_back_to_count_when_effective_count_missing():
    stats = {"法庭線": {"count": 4}}
    state, events = SH.evaluate_sources(stats, now=NOW)
    assert state["sources"] == {}


def test_zero_clock_survives_across_many_builds():
    # The real failure mode: SkyPost sat at 0 for a month. zero_since must
    # keep pointing at the FIRST zero, not get reset each build.
    state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=NOW)
    t = NOW
    for _ in range(10):
        t += timedelta(minutes=20)
        state, _ = SH.evaluate_sources(_stats(**{"SkyPost": 0}), now=t, state=state)
    assert state["sources"]["SkyPost"]["zero_since"] == NOW.isoformat()


def test_format_dead_and_recovered():
    assert "來源斷更" in SH._format({"source": "SkyPost", "kind": "dead", "hours": 48})
    assert "2.0 日" in SH._format({"source": "SkyPost", "kind": "dead", "hours": 48})
    assert "來源恢復" in SH._format({"source": "SkyPost", "kind": "recovered", "hours": 0})


def test_format_escapes_html():
    out = SH._format({"source": "<b>x</b>", "kind": "recovered", "hours": 0})
    assert "&lt;b&gt;" in out


def test_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(SH, "STATE_PATH", tmp_path / "source_health.json")
    SH._save_state({"sources": {"A": {"zero_since": NOW.isoformat()}}})
    assert SH._load_state()["sources"]["A"]["zero_since"] == NOW.isoformat()


def test_load_state_tolerates_corrupt_file(tmp_path, monkeypatch):
    p = tmp_path / "source_health.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(SH, "STATE_PATH", p)
    assert SH._load_state() == {"sources": {}}


def test_check_source_health_persists_and_sends(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(SH, "STATE_PATH", tmp_path / "source_health.json")
    monkeypatch.setattr(SH, "NTFY_TOKEN", "")   # no real ntfy POST
    asyncio.run(SH.check_source_health(_stats(**{"SkyPost": 0}), now=NOW))
    saved = json.loads((tmp_path / "source_health.json").read_text(encoding="utf-8"))
    assert saved["sources"]["SkyPost"]["zero_since"] == NOW.isoformat()


@pytest.mark.parametrize('recovery', [False, True])
@pytest.mark.parametrize('failure', ['status', 'exception'])
def test_failed_transition_is_retried_next_build(tmp_path, monkeypatch, recovery, failure):
    import asyncio
    monkeypatch.setattr(SH, 'STATE_PATH', tmp_path / 'health.json')
    monkeypatch.setattr(SH, 'NTFY_TOKEN', 'fake-test-token')
    initial = {'sources': {'A': {'zero_since': (NOW-timedelta(days=2)).isoformat()}}}
    if recovery:
        initial['sources']['A']['alerted_at'] = (NOW-timedelta(days=1)).isoformat()
    SH._save_state(initial)
    calls = []
    async def send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            if failure == 'exception': raise RuntimeError('mock failure')
            return 500
        return 200
    monkeypatch.setattr(SH, '_send_ntfy', send)
    stats = _stats(A=3 if recovery else 0)
    with pytest.raises(RuntimeError):
        asyncio.run(SH.check_source_health(stats, now=NOW))
    assert SH._load_state() == initial
    asyncio.run(SH.check_source_health(stats, now=NOW+timedelta(minutes=20)))
    assert len(calls) == 2
    saved = SH._load_state()['sources']
    if recovery: assert 'A' not in saved
    else: assert saved['A']['alerted_at'] == (NOW+timedelta(minutes=20)).isoformat()


def test_cancelled_delivery_keeps_transition_pending(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(SH, 'STATE_PATH', tmp_path / 'health.json')
    monkeypatch.setattr(SH, 'NTFY_TOKEN', 'fake-test-token')
    initial = {'sources': {'A': {'zero_since': (NOW-timedelta(days=2)).isoformat()}}}
    SH._save_state(initial)
    async def cancelled(*args, **kwargs): raise asyncio.CancelledError()
    monkeypatch.setattr(SH, '_send_ntfy', cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(SH.check_source_health(_stats(A=0), now=NOW))
    assert SH._load_state() == initial


def test_retained_history_does_not_mask_fresh_parse_failure():
    stats = {'法庭線': {'fresh_count': 0, 'count': 0, 'effective_count': 12, 'error': 'empty feed'}}
    state, _ = SH.evaluate_sources(stats, now=NOW)
    later = NOW + timedelta(hours=SH.ZERO_ALERT_AFTER_HOURS)
    state, events = SH.evaluate_sources(stats, now=later, state=state)
    assert [e['kind'] for e in events] == ['dead']


def test_304_is_successful_observation_not_an_empty_parse():
    stats = {'法庭線': {'fresh_count': 0, 'effective_count': 12, 'not_modified': True, 'error': None}}
    state, events = SH.evaluate_sources(stats, now=NOW)
    assert state['sources'] == {}
    assert events == []


def test_pipeline_ratio_ignores_restored_rows_and_accepts_304(monkeypatch, tmp_path):
    monkeypatch.setattr(SH, 'PIPELINE_STATE_PATH', tmp_path/'pipeline.json')
    result = SH.record_pipeline_health({'A': {'count': 0, 'restored': 100, 'effective_count': 100, 'error':'dead'},
                                       'B': {'count':0, 'not_modified':True}},
                                      {'translate':{'ok':True},'analyse':{'ok':True}}, ['A','B','C'], now=NOW)
    assert result['successful_sources'] == 1 and result['success_ratio'] < .5
    assert not result['ok'] and result['pending']
    timestamp = result['last_successful_fetch_at']
    result = SH.record_pipeline_health({}, {'translate':{'ok':True},'analyse':{'ok':True}}, ['A','B','C'], now=NOW+timedelta(minutes=20))
    assert result['last_successful_fetch_at'] == timestamp


def test_ai_alert_on_three_consecutive_failures_and_recovery(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(SH, 'PIPELINE_STATE_PATH', tmp_path/'pipeline.json')
    monkeypatch.setattr(SH, 'NTFY_TOKEN', '')
    for count in range(1, 4):
        result = SH.record_pipeline_health({'A':{'count':1}}, {'translate':{'ok':False},'analyse':{'ok':False}}, ['A'], now=NOW)
        assert result['consecutive_failures']['analyse'] == count
        assert bool(result['pending']) == (count >= 3)
    with pytest.raises(RuntimeError, match='pending'):
        asyncio.run(SH.notify_pipeline_health(result))
    assert SH.PIPELINE_STATE_PATH.read_text(encoding='utf-8').find('consecutive') >= 0
    result = SH.record_pipeline_health({'A':{'count':1}}, {'translate':{'ok':True},'analyse':{'ok':True}}, ['A'], now=NOW)
    assert result['ok'] and result['consecutive_failures']['analyse'] == 0


def test_pipeline_alert_only_acknowledged_delivery_consumes_reminder(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(SH, 'PIPELINE_STATE_PATH', tmp_path/'pipeline.json')
    monkeypatch.setattr(SH, 'NTFY_TOKEN', 'fake')
    async def send(*a, **k): return 200
    monkeypatch.setattr(SH, '_send_ntfy', send)
    row = SH.record_pipeline_health({}, {}, ['A'])
    asyncio.run(SH.notify_pipeline_health(row))
    repeated = SH.record_pipeline_health({}, {}, ['A'])
    assert not repeated['ok'] and not repeated['pending']


def test_recovered_then_fails_again_crosses_a_new_alert_threshold(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(SH, 'PIPELINE_STATE_PATH', tmp_path/'pipeline.json')
    monkeypatch.setattr(SH, 'NTFY_TOKEN', 'fixture')
    async def send(*a, **k): return 200
    monkeypatch.setattr(SH, '_send_ntfy', send)
    failed = {'translate':{'ok':False}, 'analyse':{'ok':False}}
    good = {'translate':{'ok':True}, 'analyse':{'ok':True}}
    stats = {'A':{'count':1}}
    for _ in range(3): row = SH.record_pipeline_health(stats, failed, ['A'])
    asyncio.run(SH.notify_pipeline_health(row))
    SH.record_pipeline_health(stats, good, ['A'])
    for _ in range(3): row = SH.record_pipeline_health(stats, failed, ['A'])
    assert row['pending']


def test_successful_fetch_time_is_not_advanced_by_later_analysis(monkeypatch, tmp_path):
    monkeypatch.setattr(SH, 'PIPELINE_STATE_PATH', tmp_path/'pipeline.json')
    fetched = NOW-timedelta(minutes=10)
    row = SH.record_pipeline_health({'A':{'count':1}},
        {'fetch':{'ok':True,'observed_at':fetched.isoformat()},'translate':{'ok':True},'analyse':{'ok':True}}, ['A'], now=NOW)
    assert row['last_successful_fetch_at'] == fetched.isoformat()
