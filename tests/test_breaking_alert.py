import asyncio
import pytest


@pytest.fixture(autouse=True)
def fake_notification_token(monkeypatch):
    monkeypatch.setattr(breaking_alert, "NTFY_TOKEN", "test-token")


import src.breaking_alert as breaking_alert
from src.breaking_alert import _send_ntfy, detect_breaking_clusters


class _FakeResp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return ""

    async def json(self, **kwargs):
        # ntfy publish acknowledgement: the stored message object, with id.
        return {'id': 'test-message-id'} if 200 <= self.status < 300 else {}


class _FakeSession:
    """Records each session.post(...) call and returns statuses in order."""

    def __init__(self, statuses):
        self._statuses = list(statuses)
        self.calls = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        status = self._statuses.pop(0) if self._statuses else 200
        return _FakeResp(status)


def test_send_ntfy_publishes_json_with_attach_when_photo_url_given():
    session = _FakeSession([200])
    status = asyncio.run(_send_ntfy(session, "caption text", photo_url="https://example.com/a.jpg", priority=5))
    assert status == 200
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == breaking_alert.NTFY_URL
    assert call["headers"]["Authorization"] == f"Bearer {breaking_alert.NTFY_TOKEN}"
    assert call["json"]["topic"] == breaking_alert.NTFY_TOPIC
    assert call["json"]["message"] == "caption text"
    assert call["json"]["attach"] == "https://example.com/a.jpg"
    assert call["json"]["priority"] == 5


def test_send_ntfy_omits_attach_field_when_no_photo_url():
    session = _FakeSession([200])
    asyncio.run(_send_ntfy(session, "text only"))
    call = session.calls[0]
    assert call["json"]["message"] == "text only"
    assert "attach" not in call["json"]
    assert call["json"]["priority"] == 3


def test_send_ntfy_converts_html_to_plain_text_and_sets_click():
    session = _FakeSession([200])
    asyncio.run(_send_ntfy(
        session,
        '🔴 <b>突發</b>：標題 &lt;b&gt;\n<a href="https://example.com/x">睇原文</a>',
    ))
    payload = session.calls[0]["json"]
    assert payload["message"] == "🔴 突發：標題 <b>\n睇原文 (https://example.com/x)"
    assert payload["click"] == "https://example.com/x"


def test_detect_breaking_clusters_includes_thumbnail_of_best_article():
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    articles = [
        {"id": "a", "cluster_id": "c1", "source": "A", "date": now, "score": 5,
         "title": "同一事件：最新消息", "thumbnail": "https://example.com/low.jpg", "url": "https://example.com/low"},
        {"id": "b", "cluster_id": "c1", "source": "B", "date": now, "score": 9,
         "title": "同一事件最新消息", "thumbnail": "https://example.com/high.jpg", "url": "https://example.com/high"},
        {"id": "c", "cluster_id": "c1", "source": "C", "date": now, "score": 3,
         "title": "同一事件，最新消息", "thumbnail": ""},
    ]
    breaking = detect_breaking_clusters(articles)
    assert len(breaking) == 1
    assert breaking[0]["thumbnail"] == "https://example.com/high.jpg"
    assert breaking[0]["url"] == "https://example.com/high"


def test_detect_breaking_clusters_picks_best_from_recent_not_full_history():
    # 2026-07-21 audit finding：之前 `best` 揀自成個 cluster 嘅全部歷史
    # （可達 ~30h），唔係真正令個 cluster 變 breaking 嘅 fresh member——
    # 一篇舊、高分文章可以蓋過真正觸發 breaking 嘅新報導。
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=15)).isoformat()
    fresh = now.isoformat()
    articles = [
        # 15 小時前嘅高分舊文——唔喺 BREAKING_WINDOW_HOURS(2h) 之內，
        # 唔應該被揀做 best，就算分數最高。
        {"id": "old", "cluster_id": "c1", "source": "A", "date": old, "score": 10,
         "title": "舊文高分", "url": "https://example.com/old"},
        # 3 個新 source 先真正觸發 breaking。
        {"id": "b", "cluster_id": "c1", "source": "B", "date": fresh, "score": 5,
         "title": "同一新事件：消息", "url": "https://example.com/b"},
        {"id": "c", "cluster_id": "c1", "source": "C", "date": fresh, "score": 6,
         "title": "同一新事件消息", "url": "https://example.com/c"},
        {"id": "d", "cluster_id": "c1", "source": "D", "date": fresh, "score": 4,
         "title": "同一新事件，消息", "url": "https://example.com/d"},
    ]
    breaking = detect_breaking_clusters(articles)
    assert len(breaking) == 1
    assert breaking[0]["article_id"] == "c"   # fresh 入面分數最高嗰篇（6），唔係「old」
    assert breaking[0]["headline"] == "同一新事件消息"


def test_format_alert_text_includes_summary_bullets_and_sources_last():
    from src.breaking_alert import _format_alert_text

    text = _format_alert_text({
        "headline": "測試突發標題 <b>",
        "summary": "・重點一\n・重點二\n・重點三\n・重點四\n・重點五\n・重點六",
        "sources": ["明報", "東網", "RTHK", "星島", "HK01", "am730"],
    })
    lines = text.split("\n")
    assert lines[0] == "🔴 <b>突發</b>：測試突發標題 &lt;b&gt;"
    # 最多 5 點
    assert [l for l in lines if l.startswith("・")] == [
        "・重點一", "・重點二", "・重點三", "・重點四", "・重點五"]
    # 來源最尾，最多 5 個
    assert lines[-1] == "來源：明報、東網、RTHK、星島、HK01"


def test_format_alert_text_without_summary_keeps_headline_and_sources():
    from src.breaking_alert import _format_alert_text

    text = _format_alert_text({"headline": "冇摘要", "summary": "", "sources": ["明報"]})
    assert text == "🔴 <b>突發</b>：冇摘要\n來源：明報"


def test_format_alert_text_appends_link_when_url_present():
    from src.breaking_alert import _format_alert_text

    text = _format_alert_text({
        "headline": "有連結", "summary": "", "sources": ["明報"], "url": "https://example.com/x",
    })
    assert text.endswith('<a href="https://example.com/x">睇原文</a>')


def test_ntfy_http_success_requires_message_acknowledgement():
    class Rejected(_FakeResp):
        async def json(self, **kwargs): return {}
    class Session:
        def post(self, *args, **kwargs): return Rejected(200)
    import pytest
    with pytest.raises(RuntimeError, match='acknowledge'):
        asyncio.run(_send_ntfy(Session(), 'message'))


def test_missing_token_fails_without_network(monkeypatch):
    monkeypatch.setattr(breaking_alert, 'NTFY_TOKEN', '')
    with pytest.raises(RuntimeError, match='NTFY_TOKEN'):
        asyncio.run(breaking_alert.send_breaking_alerts([]))
    session = _FakeSession([200])
    with pytest.raises(RuntimeError, match='NTFY_TOKEN'):
        asyncio.run(_send_ntfy(session, 'message'))
    assert not session.calls


@pytest.mark.parametrize('statuses,expected,calls', [([401],401,1),([403],403,1),([500,503,200],200,3),([503,503,503],503,3)])
def test_retry_is_bounded_and_auth_is_not_retried(monkeypatch, statuses, expected, calls):
    async def no_sleep(*args): pass
    monkeypatch.setattr(breaking_alert.asyncio, 'sleep', no_sleep)
    session = _FakeSession(statuses)
    assert asyncio.run(_send_ntfy(session, 'message')) == expected
    assert len(session.calls) == calls


def _breaking_articles(title):
    from datetime import datetime, timezone
    return [dict(id=title+source, cluster_id='weather', source=source,
                 title=title, date=datetime.now(timezone.utc).isoformat(), score=5,
                 url='https://example.com/'+source) for source in ('A','B','C')]


def test_same_topic_new_event_alerts_and_local_state_survives_failed_publication(tmp_path, monkeypatch):
    import json
    local, seed = tmp_path/'local.json', tmp_path/'seed.json'
    seed.write_text('{"alerted":{}}', encoding='utf-8')
    monkeypatch.setattr(breaking_alert, 'STATE_PATH', local)
    monkeypatch.setattr(breaking_alert, 'SEED_PATH', seed)
    calls = []
    async def send(*args, **kwargs): calls.append(1); return 200
    monkeypatch.setattr(breaking_alert, '_send_ntfy', send)
    rows = _breaking_articles('三號風球生效')
    asyncio.run(breaking_alert.send_breaking_alerts(rows))
    # Seed/repo unchanged: simulate push failing then workspace being recreated.
    assert json.loads(seed.read_text(encoding='utf-8')) == {'alerted': {}}
    asyncio.run(breaking_alert.send_breaking_alerts(rows))
    assert len(calls) == 1
    rows += _breaking_articles('八號風球生效')
    assert len(detect_breaking_clusters(rows)) == 2
    asyncio.run(breaking_alert.send_breaking_alerts(rows))
    assert len(calls) == 2
    assert len(json.loads(local.read_text(encoding='utf-8'))['alerted']) == 2


def test_ack_is_persisted_before_later_cancellation(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(breaking_alert, 'STATE_PATH', tmp_path/'state.json')
    monkeypatch.setattr(breaking_alert, 'SEED_PATH', tmp_path/'absent.json')
    calls = []
    async def send(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2: raise asyncio.CancelledError()
        return 200
    monkeypatch.setattr(breaking_alert, '_send_ntfy', send)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(breaking_alert.send_breaking_alerts(_breaking_articles('事件一')+_breaking_articles('事件二')))
    assert len(json.loads(breaking_alert.STATE_PATH.read_text(encoding='utf-8'))['alerted']) == 1


def test_corrupt_local_dedup_does_not_reset_or_send(tmp_path, monkeypatch):
    path = tmp_path/'state.json'; path.write_text('broken', encoding='utf-8')
    monkeypatch.setattr(breaking_alert, 'STATE_PATH', path)
    with pytest.raises(RuntimeError, match='state unreadable'):
        asyncio.run(breaking_alert.send_breaking_alerts(_breaking_articles('事件一')))
    assert path.read_text(encoding='utf-8') == 'broken'
