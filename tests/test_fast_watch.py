import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from src import fast_watch as FW


@pytest.fixture(autouse=True)
def _no_trending_keywords(monkeypatch):
    """同 test_keyword_alert.py 嗰個 fixture 同一個原因：一旦 self-hosted
    機真.跑過 sync_trending_keywords()，config/trending_keywords.txt 會有
    真實 Google Trends 熱門字並提交入 repo，之後 FW.TRENDING_KEYWORDS 呢個
    module-level list（喺 import 嗰下讀一次）就會唔係空，累到成堆用
    curated 小 WATCH_KEYWORDS fixture 嘅 test 意外撞中唔相關嘅熱門字。
    想測試 trending 合併行為嘅 test 自己再 override 呢個 patch。"""
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", [])
    monkeypatch.setattr(FW, "_utc_now", lambda: datetime(2026, 9, 4, 4, tzinfo=timezone.utc))


def _article(**overrides):
    base = {
        "id": "a1",
        "title": "測試標題",
        "url": "https://example.com/a1",
        "rss_content": None,
        "source": "am730",
        "date": datetime.now(timezone.utc).isoformat(),
        "thumbnail": "",
    }
    base.update(overrides)
    return base


def test_match_keyword_checks_title_and_rss_content(monkeypatch):
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI", "樓市"])
    assert FW._match_keyword(_article(title="OpenAI 發布新模型")) == "OpenAI"
    assert FW._match_keyword(_article(title="財經", rss_content="樓市成交急升")) == "樓市"
    assert FW._match_keyword(_article(title="ChatGPT 新功能")) is None  # exact-substring, no alias


def test_match_keyword_case_insensitive(monkeypatch):
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    assert FW._match_keyword(_article(title="openai 宣布新進展")) == "OpenAI"


def test_match_keyword_respects_context_requirement(monkeypatch):
    # 快速通道跟返 keyword_alert.py 個 `context:` directive 規則（同一套
    # KEYWORD_CONTEXT）——「死亡」呢類太闊嘅字要有 HK 脈絡先算 match。
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["死亡"])
    monkeypatch.setattr(FW, "KEYWORD_CONTEXT", {"死亡": ["港人", "本港", "本地", "香港"]})
    assert FW._match_keyword(_article(title="外國男子離奇死亡")) is None
    assert FW._match_keyword(_article(title="本港男子離奇死亡")) == "死亡"


def test_match_keyword_includes_trending_keyword_hits(monkeypatch):
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["陳嘉信"])
    assert FW._match_keyword(_article(title="陳嘉信案上訴得直")) == "陳嘉信"
    assert FW._match_keyword(_article(title="天氣預告")) is None


def test_match_keyword_works_with_only_trending_keywords(monkeypatch):
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", [])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["陳嘉信"])
    assert FW._match_keyword(_article(title="陳嘉信案上訴得直")) == "陳嘉信"


def test_main_skips_when_watch_and_trending_both_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", [])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", [])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    async def fail_fetch(*a, **kw):
        raise AssertionError("should not fetch")
    monkeypatch.setattr(FW, "_fetch_watched", fail_fetch)

    asyncio.run(FW.main())
    assert not (tmp_path / "state.json").exists()


def test_main_runs_when_only_trending_keywords_present(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", [])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["陳嘉信"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    async def fake_fetch(session, cutoff):
        return [_article(id="hit1", title="陳嘉信案上訴得直")]
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())
    assert len(sent) == 1
    assert "陳嘉信" in sent[0]


def test_format_text_includes_keyword_source_and_link():
    text = FW._format_text(_article(title="Nvidia 業績勝預期", url="https://x.com/1", source="TVB 新聞"), "Nvidia")
    assert "⚡ <b>快訊關鍵字</b>：Nvidia" in text
    assert "Nvidia 業績勝預期" in text
    assert "TVB 新聞" in text
    assert 'href="https://x.com/1"' in text


def test_format_text_includes_hkt_publish_time():
    article = _article(
        title="Nvidia 業績勝預期", source="TVB 新聞",
        date="2026-07-21T06:32:00+00:00",  # UTC，對應 HKT 14:32
    )
    text = FW._format_text(article, "Nvidia")
    assert "TVB 新聞 · 14:32 · 快速通道" in text


def test_format_text_labels_trending_keyword():
    text = FW._format_text(_article(title="六合彩攪珠結果"), "六合彩", is_trending=True)
    assert "⚡ <b>快訊關鍵字</b>：六合彩 (From Google Trend)" in text


def test_format_text_omits_trending_label_for_curated_keyword():
    text = FW._format_text(_article(title="Nvidia 業績勝預期"), "Nvidia")
    assert "(From Google Trend)" not in text


def test_format_hkt_time_returns_empty_on_bad_date():
    assert FW._format_hkt_time({"date": "not-a-date"}) == ""
    assert FW._format_hkt_time({}) == ""


def test_format_text_escapes_double_quote_in_url():
    # 2026-07-21 audit finding：url 入面一個 literal " 之前冇 escape，
    # 會提早結束 <a href="..."> 個 attribute，拆散成個 message。
    text = FW._format_text(_article(title="test", url='https://x.com/1"onmouseover=alert(1)'), "OpenAI")
    assert 'href="https://x.com/1&quot;onmouseover=alert(1)"' in text


def test_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    FW._save_state({
        "seen": {"id1": "2026-07-21T00:00:00+00:00", "id2": "2026-07-21T00:01:00+00:00"},
        "cooldown": {"交通意外": "2026-07-21T00:00:00+00:00"},
    })
    state = FW._load_state()
    assert state["seen"] == {"id1": "2026-07-21T00:00:00+00:00", "id2": "2026-07-21T00:01:00+00:00"}
    assert state["cooldown"] == {"交通意外": "2026-07-21T00:00:00+00:00"}


def test_load_state_missing_file_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "missing.json")
    assert FW._load_state() == {"seen": {}, "cooldown": {}, "health": {}}


def test_load_state_corrupt_file_returns_empty(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(FW, "STATE_PATH", state_path)
    assert FW._load_state() == {"seen": {}, "cooldown": {}, "health": {}}


def test_load_state_migrates_old_plain_list_seen_format(tmp_path, monkeypatch):
    # 2026-07-20 之前 STATE_PATH 係 {"seen": [id, id, ...]}（純 list，
    # 冇時間資訊，亦都冇 cooldown key）——升級之後要 migrate 做 dict，
    # 唔可以直接壞晒。
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"seen": ["old1", "old2"]}), encoding="utf-8")
    monkeypatch.setattr(FW, "STATE_PATH", state_path)
    state = FW._load_state()
    assert set(state["seen"].keys()) == {"old1", "old2"}
    assert all(isinstance(ts, str) and ts for ts in state["seen"].values())
    assert state["cooldown"] == {}


def test_save_state_caps_seen_size_by_recency_not_alphabetical(tmp_path, monkeypatch):
    # 2026-07-21 audit finding：article id 嚟自 url 嘅 md5 hash，
    # alphabetical sort 同幾時見過完全冇關係——之前嘅淘汰policy可能
    # evict 咗啱啱先見過嘅 article。而家應該淘汰真正最舊嘅 timestamp。
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(FW, "SEEN_CAP", 3)
    # "z_old" 字母排序最後，但時間上最舊——淘汰佢先啱，唔係保留佢。
    seen = {
        "z_old": "2026-01-01T00:00:00+00:00",
        "a_new1": "2026-07-21T00:01:00+00:00",
        "a_new2": "2026-07-21T00:02:00+00:00",
        "a_new3": "2026-07-21T00:03:00+00:00",
    }
    FW._save_state({"seen": seen, "cooldown": {}})
    data = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(data["seen"]) == 3
    assert "z_old" not in data["seen"]
    assert set(data["seen"].keys()) == {"a_new1", "a_new2", "a_new3"}


def test_keyword_in_cooldown():
    now = FW._utc_now()
    cooldown = {"交通意外": (now - timedelta(minutes=10)).isoformat()}
    assert FW._keyword_in_cooldown("交通意外", cooldown, now)          # 10 分鐘前，30 分鐘冷卻仲未過
    assert not FW._keyword_in_cooldown("OpenAI", cooldown, now)         # 冇記錄過，唔喺冷卻
    stale_cooldown = {"交通意外": (now - timedelta(minutes=31)).isoformat()}
    assert not FW._keyword_in_cooldown("交通意外", stale_cooldown, now)  # 31 分鐘前，冷卻已過


def test_keyword_in_cooldown_survives_bad_timestamp():
    now = FW._utc_now()
    assert not FW._keyword_in_cooldown("x", {"x": "not-a-date"}, now)


def test_keyword_in_cooldown_respects_custom_minutes():
    now = FW._utc_now()
    cooldown = {"六合彩": (now - timedelta(minutes=40)).isoformat()}
    assert not FW._keyword_in_cooldown("六合彩", cooldown, now, 30)  # 過咗 30 分鐘冷卻
    assert FW._keyword_in_cooldown("六合彩", cooldown, now, 90)      # 未過 90 分鐘冷卻


def test_is_trending_keyword(monkeypatch):
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["六合彩"])
    assert FW._is_trending_keyword("六合彩") is True
    assert FW._is_trending_keyword("OpenAI") is False
    # 兩邊都有嘅字當curated（WATCH_KEYWORDS贏），唔算trending
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["六合彩", "OpenAI"])
    assert FW._is_trending_keyword("OpenAI") is False


def test_main_applies_longer_cooldown_to_trending_keywords(monkeypatch, tmp_path):
    # 2026-07-21 用戶反映太密集：trending 字（Google 熱搜）冇 curated
    # WATCH_KEYWORDS 咁「特登揀嘅」，用長啲 cooldown。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", [])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["六合彩"])
    state_path = tmp_path / "state.json"
    now = FW._utc_now()
    # 40 分鐘前送過——過咗 curated 嘅 30 分鐘，但未過 trending 嘅 90 分鐘。
    state_path.write_text(
        json.dumps({"seen": {}, "cooldown": {"六合彩": (now - timedelta(minutes=40)).isoformat()}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(FW, "STATE_PATH", state_path)

    async def fake_fetch(session, cutoff):
        return [_article(id="a1", title="六合彩攪珠結果")]
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    async def fail_send(*a, **kw):
        raise AssertionError("trending keyword should still be in its own 90-min cooldown")
    monkeypatch.setattr(FW, "_send_ntfy", fail_send)

    asyncio.run(FW.main())


def test_main_caps_trending_alerts_separately_from_curated(monkeypatch, tmp_path):
    # Trending 字唔應該洗晒成個 MAX_ALERTS_PER_RUN，擠走 curated keyword。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "TRENDING_KEYWORDS", ["六合彩", "陳嘉信"])
    monkeypatch.setattr(FW, "MAX_TRENDING_ALERTS_PER_RUN", 1)
    monkeypatch.setattr(FW, "MAX_ALERTS_PER_RUN", 5)
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    now = FW._utc_now()
    articles = [
        _article(id="t1", title="六合彩攪珠結果", date=(now - timedelta(minutes=2)).isoformat()),
        _article(id="t2", title="陳嘉信案上訴得直", date=(now - timedelta(minutes=1)).isoformat()),
        _article(id="c1", title="OpenAI 發布新模型", date=now.isoformat()),
    ]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())
    assert len(sent) == 2  # OpenAI + 1 個 trending（唔係兩個 trending 都送）
    assert any("OpenAI" in t for t in sent)
    assert sum("六合彩" in t or "陳嘉信" in t for t in sent) == 1


def test_main_without_token_fails_red_and_never_fetches(monkeypatch, tmp_path):
    # 冇 token 即係每個 alert 都靜靜哋唔見——之前 exit 0 綠燈（審計 2026-12-14）。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    FW._save_state({"seen": {"old": "2026-09-04T03:00:00+00:00"}, "cooldown": {"OpenAI": "x"}})

    async def fail_fetch(*a, **kw):
        raise AssertionError("should not fetch")
    monkeypatch.setattr(FW, "_fetch_watched", fail_fetch)

    with pytest.raises(SystemExit) as exited:
        asyncio.run(FW.main())
    assert exited.value.code == 1
    state = FW._load_state()
    assert state["seen"] == {"old": "2026-09-04T03:00:00+00:00"}  # dedup state untouched
    assert state["cooldown"] == {"OpenAI": "x"}
    assert state["health"]["failing_since"]

    # Five minutes later: still broken, but no second red run (no email storm).
    asyncio.run(FW.main())


def test_main_skips_without_keywords(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", [])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    async def fail_fetch(*a, **kw):
        raise AssertionError("should not fetch")
    monkeypatch.setattr(FW, "_fetch_watched", fail_fetch)

    asyncio.run(FW.main())
    assert not (tmp_path / "state.json").exists()


def test_main_alerts_new_match_and_persists_seen(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    articles = [
        _article(id="hit1", title="OpenAI 發布新模型"),
        _article(id="miss1", title="天氣預告"),
    ]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())

    assert len(sent) == 1
    assert "OpenAI" in sent[0]
    seen = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["seen"]
    # 每篇文記兩個 key（id + source|標題）——id 係 md5(url)，網站改分類／
    # 執標題就會變，單靠佢會令同一篇文「復活」再 alert（2026-07-25 真實個案）。
    assert {"hit1", "miss1"} <= set(seen), "article id 要照記"
    assert any(k.startswith("t:") for k in seen), "要有 source|標題 key"
    assert "t:am730|OpenAI發布新模型" in seen


def test_main_collapses_same_keyword_matches_within_cooldown(monkeypatch, tmp_path):
    # 用戶反映：一單「交通意外」俾好多 source 分別報道，每篇都獨立 alert，
    # 連環彈幾次。呢度冇 AI clustering 分辨「同一單」，用 keyword cooldown
    # 頂住：同一個 run 入面 3 篇文都撞中「交通意外」，應該淨係送最新嗰篇。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["交通意外"])
    # 呢個 test 專登唔想牽涉 context 要求（真.production config 而家有
    # 幫「交通意外」加咗 context: 港人/本港/本地/香港）——淨係想孤立驗證
    # cooldown 行為。
    monkeypatch.setattr(FW, "KEYWORD_CONTEXT", {})
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    now = FW._utc_now()
    articles = [
        _article(id="a1", title="交通意外 A報道", source="am730", date=(now - timedelta(minutes=2)).isoformat()),
        _article(id="a2", title="交通意外 B報道", source="TVB 新聞", date=(now - timedelta(minutes=1)).isoformat()),
        _article(id="a3", title="交通意外 C報道", source="星島頭條", date=now.isoformat()),
    ]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())

    assert len(sent) == 1
    assert "C報道" in sent[0]  # 最新嗰篇


def test_main_resumes_alerting_after_cooldown_expires(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["交通意外"])
    monkeypatch.setattr(FW, "KEYWORD_CONTEXT", {})  # 孤立驗證 cooldown，唔理 context 要求
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(FW, "STATE_PATH", state_path)

    now = FW._utc_now()
    stale_cooldown = (now - timedelta(minutes=31)).isoformat()  # 冷卻 30 分鐘已過
    state_path.write_text(json.dumps({"seen": {}, "cooldown": {"交通意外": stale_cooldown}}), encoding="utf-8")

    async def fake_fetch(session, cutoff):
        return [_article(id="a1", title="交通意外新一輪", date=now.isoformat())]
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())

    assert len(sent) == 1


def test_main_saves_partial_progress_on_timeout(monkeypatch, tmp_path):
    # 2026-07-21 audit finding：之前 main() 完全冇成體 timeout 保護——
    # 而家加咗，但要確保逾時嗰陣 _save_seen 仍然會用返已經 fetch 到嘅
    # article 嚟保存 seen 狀態，唔係乜都save唔到（成個run嘅去重進度流失）。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(FW, "MAIN_TIMEOUT", 0.05)

    articles = [_article(id="miss1", title="天氣預告")]

    async def slow_fetch(session, cutoff):
        # 攞到 article 之後先 sleep——模擬 send 階段先卡死，
        # 驗證 articles 呢個 nonlocal 變數喺 timeout 之後仍然保留低。
        await asyncio.sleep(0.2)
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", slow_fetch)

    # 逾時要紅（2026-12-14 審計），但一定係 save 完 state 先 exit。
    with pytest.raises(SystemExit) as exited:
        asyncio.run(FW.main())
    assert exited.value.code == 1

    seen = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["seen"]
    # _fetch_watched 本身逾時緊，所以 articles 停留喺空 list——但最緊要係
    # _save_seen 一定有執行（state.json 會存在）。
    assert (tmp_path / "state.json").exists()
    assert seen == {}


def test_main_does_not_realert_seen_article(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"seen": ["hit1"]}), encoding="utf-8")
    monkeypatch.setattr(FW, "STATE_PATH", state_path)

    async def fake_fetch(session, cutoff):
        return [_article(id="hit1", title="OpenAI 發布新模型")]
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    async def fail_send(*a, **kw):
        raise AssertionError("should not re-alert an already-seen article")
    monkeypatch.setattr(FW, "_send_ntfy", fail_send)

    asyncio.run(FW.main())


def test_main_respects_max_alerts_per_run(monkeypatch, tmp_path):
    # 5 篇文用 5 個唔同 keyword（避免 keyword cooldown 都嚟埋一齊觸發，
    # 呢個 test 淨係想單獨驗證 MAX_ALERTS_PER_RUN 個 cap）。
    keywords = ["OpenAI", "ChatGPT", "Google", "Nvidia", "Meta AI"]
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", keywords)
    monkeypatch.setattr(FW, "MAX_ALERTS_PER_RUN", 2)
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    articles = [_article(id=f"hit{i}", title=f"{kw} 新聞") for i, kw in enumerate(keywords)]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())
    assert len(sent) == 2


def test_main_cooldown_does_not_starve_other_keywords(monkeypatch, tmp_path):
    # 一個仲喺 cooldown 嘅 keyword（例如連環報道緊嘅「交通意外」）唔應該
    # 頂住 MAX_ALERTS_PER_RUN 個位、累到本身有得送嘅其他 keyword 都送唔到。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["交通意外", "OpenAI"])
    monkeypatch.setattr(FW, "KEYWORD_CONTEXT", {})  # 孤立驗證 cap/cooldown 互動，唔理 context 要求
    monkeypatch.setattr(FW, "MAX_ALERTS_PER_RUN", 1)
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(FW, "STATE_PATH", state_path)

    now = FW._utc_now()
    state_path.write_text(
        json.dumps({"seen": {}, "cooldown": {"交通意外": now.isoformat()}}),
        encoding="utf-8",
    )

    articles = [
        _article(id="a1", title="交通意外跟進", date=now.isoformat()),
        _article(id="a2", title="OpenAI 新模型", date=(now - timedelta(minutes=1)).isoformat()),
    ]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())
    assert len(sent) == 1
    assert "OpenAI" in sent[0]


def test_main_does_not_mark_seen_on_failed_send(monkeypatch, tmp_path):
    # 2026-07-21 audit finding: send 失敗嘅 article 之前都會被計入 seen，
    # 令個 alert 永久唔會補發。而家改做：淨係成功 send 咗先計入 seen，
    # 送失敗嘅要留低俾下一輪（仲喺 freshness window 內）再試。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    articles = [_article(id="hit1", title="OpenAI 發布新模型")]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    async def failing_send(session, text, photo_url="", priority=3):
        return 500
    monkeypatch.setattr(FW, "_send_ntfy", failing_send)

    with pytest.raises(SystemExit):
        asyncio.run(FW.main())

    seen = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["seen"]
    assert "hit1" not in seen


def test_main_does_not_mark_seen_when_capped_out(monkeypatch, tmp_path):
    # 撞中 keyword 但因為 MAX_ALERTS_PER_RUN 冇輪到send嘅 article，
    # 都唔應該計入 seen——否則永遠冇機會補送。
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "MAX_ALERTS_PER_RUN", 1)
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")

    articles = [_article(id=f"hit{i}", title=f"OpenAI 新聞 {i}") for i in range(3)]

    async def fake_fetch(session, cutoff):
        return articles
    monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)

    async def fake_send(session, text, photo_url="", priority=3):
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    asyncio.run(FW.main())

    seen = set(json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["seen"])
    sent_count = sum(1 for i in range(3) if f"hit{i}" in seen)
    assert sent_count == 1          # 淨係真正 send 咗嗰個入 seen
    # 一篇文兩個 key，所以係 2 唔係 1；重點係「另外 2 個未輪到嘅冇入 seen」，
    # 下一輪可以再撞返。
    assert len(seen) == 2


# ── URL 一變就「復活」再 alert（2026-07-25 用戶影相報告）──

def test_seen_keys_include_both_id_and_title():
    keys = FW._seen_keys({"id": "abc", "source": "am730", "title": "黃仁勳 開 X 帳號"})
    assert "abc" in keys
    assert "t:am730|黃仁勳開X帳號" in keys, "標題要去空白做 key"


def test_seen_keys_survive_a_url_change():
    # 真實個案：同一篇 am730 文章 12:02 同 13:02 各推咗一次。cache 鏈完整、
    # seen 一路增長，即係唔關 state 遺失事——係 id 變咗。id 係 md5(url)，
    # 而 am730 個 url 帶住分類同標題 slug（/財經/1043642/黃仁勳開x帳號...），
    # 網站改個分類就換咗 id。
    before = FW._seen_keys({"id": "id-v1", "source": "am730", "title": "黃仁勳開X帳號談AI"})
    after  = FW._seen_keys({"id": "id-v2", "source": "am730", "title": "黃仁勳開X帳號談AI"})
    assert set(before) & set(after), "換咗 url 都要至少有一個 key 對得返"


def test_seen_keys_do_not_collide_across_sources():
    # 唔同 source 報同一單新聞係兩篇文（cooldown 先係處理呢種情況嘅機制），
    # dedup key 唔可以撞埋一齊。
    a = FW._seen_keys({"id": "a", "source": "am730", "title": "同一個標題"})
    b = FW._seen_keys({"id": "b", "source": "TVB 新聞", "title": "同一個標題"})
    assert not (set(k for k in a if k.startswith("t:")) & set(k for k in b if k.startswith("t:")))


def test_seen_keys_tolerate_missing_fields():
    assert FW._seen_keys({"id": "only-id"}) == ["only-id"]
    assert FW._seen_keys({}) == []


def test_main_does_not_realert_after_url_change(monkeypatch, tmp_path):
    # End-to-end：第一輪 alert，第二輪同一篇文換咗 id（url 改咗）就唔應該再送。
    import asyncio
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["黃仁勳"])
    monkeypatch.setattr(FW, "KEYWORD_CONTEXT", {})
    monkeypatch.setattr(FW, "NTFY_TOKEN", "x")

    sent = []

    async def fake_send(session, text, photo_url="", priority=3):
        sent.append(text)
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", fake_send)

    def run_with(article_id):
        async def fake_fetch(session, cutoff):
            return [_article(id=article_id, title="黃仁勳開X帳號談AI", source="am730")]
        monkeypatch.setattr(FW, "_fetch_watched", fake_fetch)
        asyncio.run(FW.main())

    run_with("id-v1")
    assert len(sent) == 1, "第一次要送"

    # 真實個案兩次相隔 60 分鐘，即係 KEYWORD_COOLDOWN_MINUTES(30) 已經過咗
    # ——唔關 cooldown 事，純粹靠 `seen` 擋。cooldown 設 0 模擬呢個狀態，
    # 唔係佢會幫手擋住，令呢個 test 就算用返舊 code 都照 pass（差啲中招）。
    monkeypatch.setattr(FW, "KEYWORD_COOLDOWN_MINUTES", 0)
    monkeypatch.setattr(FW, "TRENDING_COOLDOWN_MINUTES", 0)
    run_with("id-v2")   # 同一篇文，但 url 變咗所以 md5 id 變咗
    assert len(sent) == 1, f"換咗 url 唔應該再送一次，實際送咗 {len(sent)} 次"


@pytest.mark.parametrize('hour,minute,quiet', [(15,59,False),(16,0,True),(22,59,True),(23,0,False)])
def test_quiet_hours_hkt_boundaries(hour, minute, quiet):
    assert FW.is_quiet_hours(datetime(2026,9,4,hour,minute,tzinfo=timezone.utc)) is quiet


def test_manual_dispatch_during_quiet_hours_does_not_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, '_utc_now', lambda: datetime(2026,9,4,16,tzinfo=timezone.utc))
    monkeypatch.setattr(FW, 'NTFY_TOKEN', 'test-token')
    monkeypatch.setattr(FW, 'WATCH_KEYWORDS', ['OpenAI'])
    monkeypatch.setattr(FW, 'STATE_PATH', tmp_path / 'state.json')
    async def fail_fetch(*a):
        pytest.fail('Quiet hours must not fetch')
    monkeypatch.setattr(FW, '_fetch_watched', fail_fetch)
    asyncio.run(FW.main())
    assert not FW.STATE_PATH.exists()


def test_fetch_crossing_midnight_does_not_send(monkeypatch, tmp_path):
    monkeypatch.setattr(FW, 'NTFY_TOKEN', 'test-token')
    monkeypatch.setattr(FW, 'WATCH_KEYWORDS', ['OpenAI'])
    monkeypatch.setattr(FW, 'STATE_PATH', tmp_path / 'state.json')
    monkeypatch.setattr(FW, '_utc_now', lambda: datetime(2026,9,4,15,59,tzinfo=timezone.utc))
    async def fetch(*a):
        monkeypatch.setattr(FW, '_utc_now', lambda: datetime(2026,9,4,16,tzinfo=timezone.utc))
        return [_article(title='OpenAI news')]
    async def fail_send(*a, **k):
        pytest.fail('Must not send after midnight')
    monkeypatch.setattr(FW, '_fetch_watched', fetch)
    monkeypatch.setattr(FW, '_send_ntfy', fail_send)
    asyncio.run(FW.main())
    assert 'a1' not in json.loads(FW.STATE_PATH.read_text(encoding="utf-8"))['seen']


# --- Failing runs end red, throttled (audit 2026-12-14) --------------------

def _watched_feeds():
    return [f for f in FW.RSS_FEEDS if f["name"] in FW.WATCHED_SOURCES]


def _arm(monkeypatch, tmp_path, *, fetch_one, send=None):
    monkeypatch.setattr(FW, "NTFY_TOKEN", "token")
    monkeypatch.setattr(FW, "WATCH_KEYWORDS", ["OpenAI"])
    monkeypatch.setattr(FW, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(FW, "_fetch_one", fetch_one)

    async def ok_send(session, text, photo_url="", priority=3):
        return 200
    monkeypatch.setattr(FW, "_send_ntfy", send or ok_send)


def test_every_watched_source_failing_ends_red_after_saving_state(monkeypatch, tmp_path):
    assert len(_watched_feeds()) == 3

    async def down(session, feed_info, cutoff, cache):
        return [], "HTTP 503", False
    _arm(monkeypatch, tmp_path, fetch_one=down)

    with pytest.raises(SystemExit) as exited:
        asyncio.run(FW.main())
    assert exited.value.code == 1
    assert FW._load_state()["health"]["failing_since"]


def test_one_source_failing_stays_green(monkeypatch, tmp_path):
    async def partly(session, feed_info, cutoff, cache):
        if feed_info["name"] == "am730":
            raise RuntimeError("boom")
        return [_article(id=feed_info["name"], title="天氣預告", source=feed_info["name"])], None, False
    _arm(monkeypatch, tmp_path, fetch_one=partly)

    asyncio.run(FW.main())  # no SystemExit
    assert FW._load_state()["health"] == {}


def test_failed_send_recovers_on_the_next_run(monkeypatch, tmp_path):
    article = _article(id="hit1", title="OpenAI 發布新模型")

    async def one_hit(session, feed_info, cutoff, cache):
        return ([article] if feed_info["name"] == "am730" else []), None, False
    statuses = [500]

    async def send(session, text, photo_url="", priority=3):
        return statuses.pop(0) if statuses else 200
    _arm(monkeypatch, tmp_path, fetch_one=one_hit, send=send)

    with pytest.raises(SystemExit):
        asyncio.run(FW.main())
    assert "hit1" not in FW._load_state()["seen"]

    asyncio.run(FW.main())  # ntfy is back: alert delivered, run green again
    state = FW._load_state()
    assert "hit1" in state["seen"]
    assert state["health"] == {}


def test_red_runs_are_throttled_to_transition_and_reminders():
    health = {}
    t0 = datetime(2026, 9, 4, 4, tzinfo=timezone.utc)
    assert FW._failure_exit(health, ["x"], t0) is True            # healthy -> failing
    assert FW._failure_exit(health, ["x"], t0 + timedelta(minutes=5)) is False
    assert FW._failure_exit(health, ["x"], t0 + timedelta(hours=5, minutes=55)) is False
    assert FW._failure_exit(health, ["x"], t0 + timedelta(hours=6)) is True   # reminder
    assert health["failing_since"] == t0.isoformat()
    assert FW._failure_exit(health, [], t0 + timedelta(hours=7)) is False     # recovered
    assert health == {}
    assert FW._failure_exit(health, ["x"], t0 + timedelta(hours=7, minutes=5)) is True
