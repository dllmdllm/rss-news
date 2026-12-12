"""Morning AI brief: selection, parsing, once-a-day generation and ntfy retry."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import daily_brief as DB

HKT = timezone(timedelta(hours=8))
MORNING = datetime(2026, 12, 12, 7, 15, tzinfo=HKT)


def _article(i, **extra):
    row = {'id': f'a{i}', 'title': f'標題{i}', 'summary': f'・重點{i}\n・細節{i}', 'source': '來源',
           'category': '新聞', 'score': 5, 'cluster_id': f'c{i}', 'analysis_status': 'available',
           'date': (MORNING - timedelta(hours=1, minutes=i)).astimezone(timezone.utc).isoformat()}
    row.update(extra)
    return row


def _reply(ids, *, title='今日焦點', text='第一段\n第二段'):
    return json.dumps({'title': title, 'text': text,
                       'highlights': [{'point': f'重點{i}', 'id': i} for i in ids]}, ensure_ascii=False)


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    monkeypatch.setattr(DB, 'OUTPUT_PATH', tmp_path / 'daily_brief.json')
    monkeypatch.setattr(DB, 'LLM_API_KEY', 'test-key')
    monkeypatch.setattr(DB, 'NTFY_TOKEN', 'test-token')
    calls = {'ai': [], 'ntfy': []}
    replies = []

    async def fake_post(session, **kwargs):
        calls['ai'].append(kwargs)
        return replies.pop(0) if replies else (_reply(['a0', 'a1', 'a2', 'a3']), {}, 200)

    async def fake_ntfy(session, text, photo_url='', priority=3):
        calls['ntfy'].append(text)
        return calls.get('ntfy_status', 200)

    monkeypatch.setattr(DB, 'post_messages', fake_post)
    monkeypatch.setattr(DB, '_send_ntfy', fake_ntfy)
    return calls, replies


def _saved():
    return json.loads(DB.OUTPUT_PATH.read_text(encoding='utf-8'))


def test_selection_keeps_recent_summarised_one_per_cluster_ranked_by_score():
    rows = [_article(0, score=9), _article(1, score=7, cluster_id='c0'), _article(2, score=8),
            _article(3, analysis_status='pending-budget'), _article(4, summary='', summary_points=[]),
            _article(5, duplicate_of='a0'),
            _article(6, date=(MORNING - timedelta(hours=25)).isoformat()),
            _article(7, date=(MORNING + timedelta(hours=2)).isoformat())]
    assert [a['id'] for a in DB.select_top_articles(rows, MORNING)] == ['a0', 'a2']


def test_selection_compares_real_time_across_utc_offsets():
    # 23:30 UTC the day before is 07:30 HKT today — inside the window even
    # though its ISO text sorts before an HKT cutoff string.
    row = _article(0, date=(MORNING - timedelta(hours=23)).astimezone(timezone.utc).isoformat())
    assert DB.select_top_articles([row], MORNING)


def test_parse_drops_highlights_without_a_matching_input_article():
    raw = '```json\n' + _reply(['a0', 'zz', 'a1', 'a2']) + '\n```'
    brief = DB.parse_brief(raw, {'a0', 'a1', 'a2'})
    assert [h['id'] for h in brief['highlights']] == ['a0', 'a1', 'a2']
    assert DB.parse_brief(_reply(['a0', 'zz']), {'a0'}) is None
    assert DB.parse_brief(_reply(['a0', 'a1', 'a2'], text=''), {'a0', 'a1', 'a2'}) is None
    assert DB.parse_brief('not json', {'a0'}) is None


def test_generates_once_per_day_and_pushes_once(sandbox):
    calls, _ = sandbox
    rows = [_article(i) for i in range(6)]
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING))
    saved = _saved()
    assert saved['date'] == '2026-12-12' and saved['ntfy_delivery_pending'] is False
    assert saved['input_ids'] == [a['id'] for a in DB.select_top_articles(rows, MORNING)]
    assert saved['input_hash'] == DB.input_hash(DB.build_user_text(DB.select_top_articles(rows, MORNING)))
    assert len(calls['ai']) == 1 and len(calls['ntfy']) == 1
    assert calls['ntfy'][0].startswith('🌅 今日早報 · 12月12日') and DB.SITE_URL in calls['ntfy'][0]
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING + timedelta(hours=1)))
    assert len(calls['ai']) == 1 and len(calls['ntfy']) == 1


def test_failed_push_retries_from_saved_text_without_paying_again(sandbox):
    calls, _ = sandbox
    calls['ntfy_status'] = 500
    rows = [_article(i) for i in range(6)]
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING))
    assert _saved()['ntfy_delivery_pending'] is True
    calls['ntfy_status'] = 200
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING + timedelta(minutes=30)))
    assert len(calls['ai']) == 1 and len(calls['ntfy']) == 2
    assert _saved()['ntfy_delivery_pending'] is False


def test_no_push_after_noon_and_nothing_before_seven(sandbox):
    calls, _ = sandbox
    calls['ntfy_status'] = 500
    rows = [_article(i) for i in range(6)]
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING.replace(hour=6, minute=50)))
    assert not DB.OUTPUT_PATH.exists() and not calls['ai']
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING))
    calls['ntfy_status'] = 200
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING.replace(hour=12, minute=5)))
    assert len(calls['ntfy']) == 1 and _saved()['ntfy_delivery_pending'] is True


def test_ai_failure_keeps_the_previous_brief(sandbox):
    calls, replies = sandbox
    DB.OUTPUT_PATH.write_text(json.dumps({'date': '2026-12-11', 'text': '舊', 'highlights': [{'point': 'x', 'id': ''}]}), encoding='utf-8')
    replies.extend([('', {'type': 'circuit_open'}, 0)])
    asyncio.run(DB.generate_daily_brief([_article(i) for i in range(6)], now=MORNING))
    assert _saved()['date'] == '2026-12-11' and not calls['ntfy']


def test_unusable_output_is_retried_once_then_skipped(sandbox):
    calls, replies = sandbox
    replies.extend([('垃圾', {}, 200), ('仍然垃圾', {}, 200)])
    asyncio.run(DB.generate_daily_brief([_article(i) for i in range(6)], now=MORNING))
    saved = _saved()
    assert len(calls['ai']) == 2 and not saved.get('text') and saved['requests'] == 2


def test_failed_generation_records_spend_and_stops_at_the_daily_cap(sandbox):
    calls, replies = sandbox
    DB.OUTPUT_PATH.write_text(json.dumps({'date': '2026-12-11', 'text': '舊', 'highlights': [{'point': 'x', 'id': ''}]}), encoding='utf-8')
    replies.extend([('垃圾', {}, 200)] * 10)
    rows = [_article(i) for i in range(6)]
    for minutes in (0, 30, 60, 90):
        asyncio.run(DB.generate_daily_brief(rows, now=MORNING + timedelta(minutes=minutes)))
    saved = _saved()
    assert len(calls['ai']) == DB.MAX_DAILY_REQUESTS == saved['requests']
    assert saved['date'] == '2026-12-11' and saved['text'] == '舊'
    # A new day starts a fresh budget.
    tomorrow = [{**row, 'date': (datetime.fromisoformat(row['date']) + timedelta(days=1)).isoformat()} for row in rows]
    asyncio.run(DB.generate_daily_brief(tomorrow, now=MORNING + timedelta(days=1)))
    assert len(calls['ai']) == DB.MAX_DAILY_REQUESTS + 2


def test_circuit_open_costs_nothing_and_retries_next_build(sandbox):
    calls, replies = sandbox
    replies.extend([('', {'type': 'circuit_open'}, 0)])
    rows = [_article(i) for i in range(6)]
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING))
    assert not DB.OUTPUT_PATH.exists()
    asyncio.run(DB.generate_daily_brief(rows, now=MORNING + timedelta(minutes=30)))
    assert _saved()['text'] and _saved()['requests'] == 1


def test_no_generation_after_noon(sandbox):
    calls, _ = sandbox
    asyncio.run(DB.generate_daily_brief([_article(i) for i in range(6)], now=MORNING.replace(hour=12, minute=5)))
    assert not calls['ai'] and not DB.OUTPUT_PATH.exists()


def test_too_few_articles_skips_without_a_request(sandbox):
    calls, _ = sandbox
    asyncio.run(DB.generate_daily_brief([_article(i) for i in range(3)], now=MORNING))
    assert not calls['ai'] and not DB.OUTPUT_PATH.exists()


def test_brief_file_is_staged_by_the_publisher():
    from pathlib import Path
    workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/update.yml').read_text(encoding='utf-8')
    assert 'git add docs/data/daily_brief.json' in workflow
