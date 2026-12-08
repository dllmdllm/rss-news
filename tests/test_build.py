import json
import asyncio
from datetime import datetime, timedelta, timezone

import build
import pytest


def _article(article_id: str, content=None):
    return {
        "id": article_id,
        "title": "Test article",
        "url": "https://example.com/test",
        "date": datetime.now(timezone.utc).isoformat(),
        "source": "Test source",
        "category": "Test",
        "summary": "summary",
        "content": content,
    }


def test_image_only_rejection_uses_honest_minimal_body_without_weakening_gate():
    from src.media_qa import inventory
    row=_article('image-only','<figure><img src="https://127.0.0.1/private.png"></figure>')
    row['content_quality']={'fallback':'none','images':1}
    build._prepare_article_media(row)
    assert row['content_quality']['fallback']=='minimal'
    assert row['content_quality']['omitted_invalid_images']==1
    assert row['content_quality']['images']==0
    assert row['title'] in row['content'] and '127.0.0.1' not in row['content']
    assert inventory([row])['records']==1


def _topic_article(article_id: str, topic: str, now: datetime, hours_ago: int, source: str = "Test source"):
    article = _article(article_id, content="<p>full text</p>")
    article.update({
        "date": (now - timedelta(hours=hours_ago)).isoformat(),
        "source": source,
        "topic": topic,
        "score": 8,
    })
    return article


def test_build_trending_topics_groups_recent_articles_only():
    now = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
    articles = [
        _topic_article("t1", "特朗普關稅", now, 1, source="A"),
        _topic_article("t2", "特朗普關稅", now, 2, source="B"),
        _topic_article("old", "特朗普關稅", now, 5, source="C"),
        _topic_article("solo", "單篇新聞", now, 1, source="D"),
    ]

    topics = build.build_trending_topics(articles, now=now, hours=4, limit=10)

    assert len(topics) == 1
    assert topics[0]["topic"] == "特朗普關稅"
    assert topics[0]["count"] == 2
    assert topics[0]["source_count"] == 2
    assert topics[0]["article_ids"] == ["t1", "t2"]


def test_topic_grouping_uses_exact_ai_topic():
    now = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
    articles = [
        _topic_article("t1", "  伊朗局勢  ", now, 1, source="A"),
        _topic_article("t2", "伊朗局勢", now, 2, source="B"),
        _topic_article("t3", "伊朗局勢 ", now, 3, source="C"),
    ]

    topics = build.build_trending_topics(articles, now=now, hours=4, limit=10)

    assert topics[0]["topic"] == "伊朗局勢"
    assert topics[0]["count"] == 3


def test_topic_grouping_canonicalises_known_aliases():
    now = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
    articles = [
        _topic_article("t1", "中東動向", now, 1, source="A"),
        _topic_article("t2", "國際焦點", now, 2, source="B"),
    ]
    articles[0]["title"] = "美伊局勢升溫"
    articles[0]["summary"] = "霍爾木茲航道受關注"
    articles[1]["title"] = "以色列回應美伊緊張"
    articles[1]["summary"] = "伊朗與以色列互相施壓"

    topics = build.build_trending_topics(articles, now=now, hours=4, limit=10)

    assert len(topics) == 1
    assert topics[0]["topic"] == "伊朗局勢"
    assert topics[0]["count"] == 2


def test_cluster_articles_clears_stale_cluster_fields():
    article = _article("solo", content="<p>full text</p>")
    article.update({
        "topic": "single",
        "cluster_id": "deadbeef",
        "cluster_size": 9,
    })

    clustered = build.cluster_articles([article])

    assert "cluster_id" not in clustered[0]
    assert "cluster_size" not in clustered[0]


def test_annotate_ai_features_marks_uncertainty_flags():
    articles = [
        {
            "id": "a",
            "title": "消息指大型事故仍未證實",
            "summary": "據悉事件仍有變數",
            "score": 8,
            "content_quality": {"score": 1, "fallback": "minimal"},
        },
        {
            "id": "b",
            "title": "多來源確認消息",
            "summary": "已有多間傳媒報道",
            "score": 6,
            "cluster_id": "c1",
            "source": "A",
            "content_quality": {"score": 3, "fallback": "scraped"},
        },
        {
            "id": "c",
            "title": "多來源確認消息",
            "summary": "另一來源跟進",
            "score": 6,
            "cluster_id": "c1",
            "source": "B",
            "content_quality": {"score": 3, "fallback": "scraped"},
        },
    ]
    out = build.annotate_ai_features(articles)
    assert out[0]["uncertainty_flags"][:3] == ["消息未證實", "仍有變數", "全文不足"]
    assert "uncertainty_flags" not in out[1]


def test_detect_duplicates_marks_near_duplicate_titles():
    a = _article("aaa")
    a.update({"title": "港股今日收市升300點，恆指突破兩萬五", "score": 7, "date": "2026-04-21T12:00:00+00:00"})
    b = _article("bbb")
    b.update({"title": "港股今日收市升300點，恆指突破兩萬五!", "score": 9, "date": "2026-04-21T12:10:00+00:00"})
    c = _article("ccc")
    c.update({"title": "天文台下午發出黃色暴雨警告", "score": 6})

    result = build.detect_duplicates([a, b, c])

    canonical = next(x for x in result if x["id"] in {"aaa", "bbb"} and "duplicate_of" not in x)
    duped = next(x for x in result if x["id"] in {"aaa", "bbb"} and x is not canonical)

    assert canonical["id"] == "bbb"  # higher score wins
    assert canonical["duplicate_count"] == 2
    assert duped["duplicate_of"] == "bbb"
    assert "duplicate_of" not in next(x for x in result if x["id"] == "ccc")


def test_detect_duplicates_leaves_distinct_titles_untouched():
    items = [
        {**_article("x"), "title": "A 局勢 最新發展"},
        {**_article("y"), "title": "完全無關的娛樂新聞"},
    ]
    result = build.detect_duplicates(items)
    for art in result:
        assert "duplicate_of" not in art
        assert "duplicate_count" not in art


def test_save_json_writes_trending_topics(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    build.save_json([
        _topic_article("t1", "公共交通事故", now, 1, source="A"),
        _topic_article("t2", "公共交通事故", now, 2, source="B"),
    ], {})

    payload = json.loads((data_dir / "articles.json").read_text(encoding="utf-8"))
    assert payload["trending_topics"][0]["topic"] == "公共交通事故"


def test_save_json_writes_minimal_sidecar_when_content_missing(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    articles = [_article("minimal", content=None)]
    build.save_json(articles, {})

    saved = json.loads((content_dir / "minimal.json").read_text(encoding="utf-8"))
    payload = json.loads((data_dir / "articles.json").read_text(encoding="utf-8"))
    assert saved["version"] == build.CONTENT_SCHEMA_VERSION
    assert saved["content"]
    assert saved["quality"]["fallback"] == "minimal"
    assert payload["articles"][0]["content_quality"]["fallback"] == "minimal"


def test_save_json_reuses_existing_content_when_current_scrape_has_none(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"
    content_dir.mkdir(parents=True)
    old_content = "<p>old full text</p>"
    (content_dir / "abc123.json").write_text(
        json.dumps({"content": old_content}),
        encoding="utf-8",
    )

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    articles = [_article("abc123", content=None)]
    build.save_json(articles, {})

    saved = json.loads((content_dir / "abc123.json").read_text(encoding="utf-8"))
    assert saved["version"] == build.CONTENT_SCHEMA_VERSION
    assert saved["content"] == old_content
    assert saved["quality"]["fallback"] == "reused"
    assert saved["quality"]["chars"] == 13
    assert articles[0]["content"] == old_content


def test_save_json_removes_duplicate_leading_thumbnail(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = '<html><body><img src="https://example.com/a.jpg"><p>body text</p></body></html>'
    articles = [_article("dupimg", content=content)]
    articles[0]["thumbnail"] = "https://example.com/a.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "dupimg.json").read_text(encoding="utf-8"))
    assert "<img" not in saved["content"]
    assert saved["quality"]["images"] == 0


def test_save_json_preserves_caption_after_thumbnail_deduplication(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = (
        '<html><body>'
        '<figure><img src="https://example.com/a.jpg">'
        '<figcaption>caption text</figcaption></figure>'
        '<p>body text</p></body></html>'
    )
    articles = [_article("dupfig", content=content)]
    articles[0]["thumbnail"] = "https://example.com/a.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "dupfig.json").read_text(encoding="utf-8"))
    assert "<img" in saved["content"]
    assert "caption text" in saved["content"]


def test_save_json_preserves_unproven_thumbnail_variant(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = (
        '<html><body>'
        '<img src="https://image.cdn.example/f/1024p0/0x0/abc/2026/New_Project_456.jpg">'
        '<p>body text</p></body></html>'
    )
    articles = [_article("dupvariant", content=content)]
    articles[0]["thumbnail"] = "https://image.cdn.example/f/1200p0/0x0/xyz/2026/New_Project_456.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "dupvariant.json").read_text(encoding="utf-8"))
    assert "<img" in saved["content"]


def test_save_json_keeps_distinct_images_with_different_filenames(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = (
        '<html><body>'
        '<img src="https://example.com/genuinely_different.jpg">'
        '<p>body text</p></body></html>'
    )
    articles = [_article("nodupe", content=content)]
    articles[0]["thumbnail"] = "https://example.com/the_thumbnail.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "nodupe.json").read_text(encoding="utf-8"))
    assert '<img src="https://example.com/genuinely_different.jpg"' in saved["content"]


def test_save_json_preserves_unproven_short_filename_variant(tmp_path, monkeypatch):
    # A shared short basename is insufficient proof: the CDN path tokens
    # differ, so preserve the editorial occurrence until a mapping is verified.
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = (
        '<html><body>'
        '<img src="https://image.hkhl.hk/f/1024p0/0x0/abc/2026-05/0_2.png">'
        '<p>body</p></body></html>'
    )
    articles = [_article("hkhlshort", content=content)]
    articles[0]["thumbnail"] = "https://image.hkhl.hk/f/1200p0/0x0/xyz/2026-05/0_2.png"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "hkhlshort.json").read_text(encoding="utf-8"))
    assert "<img" in saved["content"]


def test_save_json_does_not_dedupe_on_bare_numeric_filename(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    # "1.jpg" appears across many unrelated articles; never treat it as a
    # signal of the-same-image.
    content = (
        '<html><body>'
        '<img src="https://siteA.example/path/1.jpg">'
        '<p>body</p></body></html>'
    )
    articles = [_article("bareindex", content=content)]
    articles[0]["thumbnail"] = "https://siteB.example/other/1.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "bareindex.json").read_text(encoding="utf-8"))
    assert "<img" in saved["content"]


def test_save_json_does_not_dedupe_on_generic_filenames(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    content = (
        '<html><body>'
        '<img src="https://siteA.example/path/image.jpg">'
        '<p>body</p></body></html>'
    )
    articles = [_article("generic", content=content)]
    articles[0]["thumbnail"] = "https://siteB.example/other/image.jpg"

    build.save_json(articles, {})

    saved = json.loads((content_dir / "generic.json").read_text(encoding="utf-8"))
    assert "<img" in saved["content"]


def test_save_json_prunes_only_articles_missing_from_metadata(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"
    content_dir.mkdir(parents=True)
    (content_dir / "active.json").write_text(
        json.dumps({"content": "<p>keep</p>"}),
        encoding="utf-8",
    )
    (content_dir / "stale.json").write_text(
        json.dumps({"content": "<p>drop</p>"}),
        encoding="utf-8",
    )

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)

    build.save_json([_article("active", content=None)], {})

    assert (content_dir / "active.json").exists()
    assert not (content_dir / "stale.json").exists()


def test_merge_missing_sources_respects_article_max_age(monkeypatch):
    now = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(build, "ARTICLE_MAX_AGE_HOURS", 30)
    monkeypatch.setattr(build, "datetime", type("FixedDateTime", (datetime,), {
        "now": classmethod(lambda cls, tz=None: now if tz else now.replace(tzinfo=None)),
    }))

    recent = _topic_article("recent", "fallback", now, 29, source="Missing source")
    old = _topic_article("old", "fallback", now, 31, source="Missing source")

    merged = build._merge_missing_sources([], [recent, old], {"Missing source": {"count": 0}})

    assert [a["id"] for a in merged] == ["recent"]


def test_merge_missing_sources_populates_stats_when_source_stats_starts_empty(monkeypatch):
    # 2026-07-21 audit finding: fetch_all() 撞到 outer 150s timeout 時
    # source_stats 會直接變 {}，之前個 `if src in source_stats` gate 令
    # 呢個情況下所有 restored source 都冧唔到落 source_stats，
    # articles_index.json 嘅 "sources" 就會係空 object。
    now = datetime(2026, 4, 21, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(build, "ARTICLE_MAX_AGE_HOURS", 30)
    monkeypatch.setattr(build, "datetime", type("FixedDateTime", (datetime,), {
        "now": classmethod(lambda cls, tz=None: now if tz else now.replace(tzinfo=None)),
    }))

    recent = _topic_article("recent", "fallback", now, 5, source="Missing source")
    source_stats = {}  # 模擬 fetch_all() outer timeout 之後嘅狀態

    merged = build._merge_missing_sources([], [recent], source_stats)

    assert [a["id"] for a in merged] == ["recent"]
    assert "Missing source" in source_stats
    assert source_stats["Missing source"]["restored"] == 1
    assert source_stats["Missing source"]["effective_count"] == 1


def test_build_upcoming_merges_same_event_across_sources():
    today = datetime(2026, 4, 27).date()
    arts = [
        {"id": "a1", "title": "T1", "source": "明報",
         "upcoming_events": [{"date": "2026-05-01", "title": "勞動節活動"}]},
        {"id": "a2", "title": "T2", "source": "RTHK",
         "upcoming_events": [{"date": "2026-05-01", "title": "勞動節活動"}]},
    ]
    for article in arts:
        article["date"] = "2026-04-27T00:00:00Z"
        article["content"] = "<p>勞動節活動2026-05-01</p>"
        article["upcoming_events"][0].update(date_expression="2026-05-01", evidence="勞動節活動2026-05-01")
    out = build.build_upcoming(arts, today=today)
    assert len(out["events"]) == 1
    assert {a["id"] for a in out["events"][0]["articles"]} == {"a1", "a2"}


def test_build_upcoming_filters_past_and_too_distant():
    today = datetime(2026, 4, 27).date()
    arts = [
        {"id": "a1", "title": "T1", "source": "X",
         "upcoming_events": [
             {"date": "2025-01-01", "title": "過去"},
             {"date": "2099-01-01", "title": "太遠未來"},
             {"date": "2026-05-15", "title": "合理範圍"},
         ]},
    ]
    for article in arts:
        article["content"] = "<p>" + " ".join(event["title"] + event["date"] for event in article["upcoming_events"]) + "</p>"
        for event in article["upcoming_events"]:
            event.update(date_expression=event["date"], evidence=event["title"] + event["date"])
    out = build.build_upcoming(arts, today=today)
    assert [e["title"] for e in out["events"]] == ["合理範圍"]


def test_build_upcoming_skips_duplicates_and_invalid_dates():
    today = datetime(2026, 4, 27).date()
    arts = [
        {"id": "a1", "title": "T1", "source": "X", "duplicate_of": "real",
         "upcoming_events": [{"date": "2026-05-01", "title": "活動"}]},
        {"id": "a2", "title": "T2", "source": "X",
         "upcoming_events": [
             {"date": "2026/05/02", "title": "格式錯"},
             {"title": "缺日期"},
         ]},
    ]
    out = build.build_upcoming(arts, today=today)
    assert out["events"] == []


def test_build_upcoming_corrects_monday_and_merges_narrow_equivalent_titles():
    arts = []
    for aid, title in (("7aa89c0490ff", "新皇崗口岸早上6時半正式通關"), ("other", "皇崗口岸正式開通")):
        arts.append(dict(id=aid, title="皇崗口岸下周一開通", source=aid,
                         date="2026-10-09T13:39:00Z", content="<p>皇崗口岸將於下周一開通</p>",
                         upcoming_events=[dict(date="2026-10-13", title=title, date_expression="下周一", evidence="皇崗口岸將於下周一開通")]))
    result = build.build_upcoming(arts, today=datetime(2026, 10, 10).date())
    assert len(result["events"]) == 1
    assert result["events"][0]["date"] == "2026-10-12"
    assert len(result["events"][0]["articles"]) == 2


def test_build_upcoming_conflict_and_month_end_stay_out_of_exact_calendar():
    arts = []
    for aid, expression, title in (("a", "2026-10-12", "新皇崗口岸正式開通"),
                                   ("b", "2026-10-13", "皇崗口岸啟用"),
                                   ("c", "月底", "報告公布")):
        quote = title + expression
        arts.append(dict(id=aid, title=quote, source=aid, date="2026-10-09T00:00:00Z",
                         upcoming_events=[dict(date="2026-10-31", title=title, date_expression=expression, evidence=quote)]))
    result = build.build_upcoming(arts, today=datetime(2026, 10, 10).date())
    assert result["events"] == []
    assert len(result["uncertain_events"]) == 2
    assert all(event["date"] is None for event in result["uncertain_events"])
    assert result["timezone"] == "Asia/Hong_Kong"


def test_save_index_preserves_duplicate_provenance(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(build, "CONTENT_DIR", tmp_path / "data/content")
    articles = [_article("canonical", "<p>same body</p>"), _article("duplicate", "<p>same body</p>")]
    articles[1]["duplicate_of"] = "canonical"
    articles[0]["duplicate_count"] = 2
    build.save_json(articles, {})
    saved = json.loads((tmp_path / "data/articles_index.json").read_text(encoding="utf-8"))["articles"]
    assert saved[1]["duplicate_of"] == "canonical"
    assert saved[0]["duplicate_count"] == 2


def test_corrected_input_does_not_restore_obsolete_summary():
    article = _article("same", "<p>corrected body</p>")
    article["summary"] = ""
    old = dict(article, summary="・old", analysis_version=build.ANALYSIS_VERSION,
               analysis_input_hash=build.analysis_input_hash(dict(article, title="old title")))
    assert not build._apply_fallback_summaries([article], [old])[0].get("summary")


def test_main_dry_run_writes_expected_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(build.analysis_provider, "OPENAI_API_KEY", "offline-fake")
    import src.translate_content as tc
    monkeypatch.setattr(tc, "OPENAI_API_KEY", "offline-fake")
    data_dir = tmp_path / "data"
    content_dir = data_dir / "content"

    async def fake_fetch_all():
        return ([_article("dryrun", content=None)], {"Test source": {"category": "Test", "count": 1}})

    async def fake_scrape_all(articles):
        articles[0]["content"] = "<p>fresh full text</p><img src=\"https://example.com/a.jpg\"><img src=\"data:image/png;base64,AAAA\">"
        articles[0]["content_quality"] = {
            "score": 1,
            "chars": 15,
            "images": 1,
            "source": "Test source",
            "fallback": "none",
        }
        return articles

    async def fake_analyse_all(articles):
        assert 'data:image' not in articles[0]['content']
        assert articles[0]['content_quality']['omitted_invalid_images']==1
        articles[0].update({
            "summary": "summary",
            "score": 5,
            "tags": ["tag"],
            "sentiment": "neutral",
            "topic": "dry",
        })
        return articles

    embed_call = {}

    async def fake_compute_embeddings(articles, data_dir=None):
        embed_call["data_dir"] = data_dir

    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "CONTENT_DIR", content_dir)
    monkeypatch.setattr(build, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(build, "scrape_all", fake_scrape_all)
    monkeypatch.setattr(build, "analyse_all", fake_analyse_all)
    monkeypatch.setattr(build, "compute_embeddings", fake_compute_embeddings)
    # main() 會行埋 panel digest / entity digest / breaking alert，呢啲 module
    # 有自己嘅絕對輸出路徑（唔跟 build.DATA_DIR）——唔 patch 嘅話 dry run 會
    # 直接改寫真嘅 docs/data/*.json（試過 wipe 咗 panel_digests.json）。
    import src.panel_digest as panel_digest
    import src.entity_digest as entity_digest
    import src.breaking_alert as breaking_alert
    import src.keyword_alert as keyword_alert
    import src.translate_content as translate_content
    monkeypatch.setattr(panel_digest, "CACHE_PATH", data_dir / "panel_digests.json")
    monkeypatch.setattr(entity_digest, "OUTPUT_PATH", data_dir / "entities.json")
    monkeypatch.setattr(breaking_alert, "STATE_PATH", data_dir / "breaking_alerts.json")
    monkeypatch.setattr(keyword_alert, "STATE_PATH", data_dir / "keyword_alerts.json")
    # sync_watch_keywords_from_vault() reads/writes real machine-specific
    # paths (the Obsidian vault + config/watch_keywords.txt) — same class of
    # bug as the paths above, redirect both so a dry run can't touch them.
    monkeypatch.setattr(keyword_alert, "VAULT_PATH", tmp_path / "no_such_vault_note.md")
    monkeypatch.setattr(keyword_alert, "CONFIG_PATH", data_dir / "watch_keywords.txt")
    # translate_content.CACHE_PATH is the same class of bug as the paths
    # above and was previously missed (2026-07-21 audit finding).
    monkeypatch.setattr(translate_content, "CACHE_PATH", data_dir / "translated_content.json")
    # A real .env with a real NTFY_TOKEN exists on this machine —
    # `from src.breaking_alert import NTFY_TOKEN` in keyword_alert.py
    # is a separate binding (not a live reference), so both modules must be
    # patched independently or a fixture with a real keyword/cluster match
    # would POST a real message to the production ntfy topic
    # (2026-07-21 audit finding).
    monkeypatch.setattr(breaking_alert, "NTFY_TOKEN", "")
    monkeypatch.setattr(keyword_alert, "NTFY_TOKEN", "")
    # source_health has the same module-level absolute STATE_PATH + its own
    # NTFY_TOKEN binding as the modules above — sandbox both or a dry
    # run rewrites the real docs/data/source_health.json and can POST a
    # "來源斷更" alert to the production channel.
    import src.source_health as source_health
    monkeypatch.setattr(source_health, "STATE_PATH", data_dir / "source_health.json")
    monkeypatch.setattr(source_health, "NTFY_TOKEN", "")

    # media QA 會真打網絡兼可能推 ntfy——dry run 一定要 stub 走，
    # 唔係測試會嘥錢兼真係出 message。
    async def fake_skipped_stage(_articles):
        return None

    monkeypatch.setattr(build, "run_media_qa", fake_skipped_stage)
    async def fake_media_notification():
        return []
    monkeypatch.setattr(build, "notify_media_qa", fake_media_notification)

    # sync_trending_keywords() 會真.打 Google Trends RSS endpoint——dry run
    # 唔應該喺跑 test 嗰陣觸發真實網絡請求（同上面 ntfy 嘅道理一樣）。
    async def fake_sync_trending_keywords():
        return []
    monkeypatch.setattr(build, "sync_trending_keywords", fake_sync_trending_keywords)

    asyncio.run(build.main())

    articles = json.loads((data_dir / "articles.json").read_text(encoding="utf-8"))
    content = json.loads((content_dir / "dryrun.json").read_text(encoding="utf-8"))
    feed = (data_dir / "feed.xml").read_text(encoding="utf-8")

    assert articles["articles"][0]["id"] == "dryrun"
    assert articles["sources"]["Test source"]["effective_count"] == 1
    assert content["version"] == build.CONTENT_SCHEMA_VERSION
    assert content["quality"]["fallback"] == "none"
    assert "<guid isPermaLink=\"false\">dryrun</guid>" in feed
    assert embed_call["data_dir"] == data_dir
    assert (data_dir / "build_status.json").exists()
    build_status = json.loads((data_dir / "build_status.json").read_text(encoding="utf-8"))
    steps = build_status["steps"]
    # 2026-07-21 audit finding: fetch/retranslate/scrape/analyse 之前完全
    # 冇 mark_step，build_status.json 淨係 track 到 translate 之後嘅 stage。
    for stage in ("fetch", "retranslate", "scrape", "analyse", "translate"):
        assert stage in steps, f"{stage} missing from build_status.json"
        assert steps[stage]["ok"] is True
    # 2026-07-22：慢速通道停用（SLOW_KEYWORD_ALERTS_ENABLED = False），
    # send_keyword_alerts() 唔應該再被 call，呢個 stage 唔應該出現。
    assert "keyword_alert" not in steps


def test_timeout_status_records_build_failure(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(build, "DATA_DIR", data_dir)
    monkeypatch.setattr(build, "_build_status", {"panel_digest": {"ok": True}})

    build._write_timeout_build_status(saved=True)

    payload = json.loads((data_dir / "build_status.json").read_text(encoding="utf-8"))
    assert payload["steps"]["panel_digest"]["ok"] is True
    assert payload["steps"]["build"]["ok"] is False
    assert "after core save" in payload["steps"]["build"]["error"]


def _isolate_core(monkeypatch, tmp_path):
    monkeypatch.setattr(build.analysis_provider, 'OPENAI_API_KEY', 'offline-fake')
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'data' / 'content')
    monkeypatch.setattr(build, '_load_old_articles', lambda: [])
    monkeypatch.setattr(build, '_tlog', lambda *a: None)
    monkeypatch.setattr(build, 'sync_watch_keywords_from_vault', lambda: None)
    async def noop(*a, **k):
        pass
    for name in ['sync_trending_keywords', 'retranslate_english_titles', 'translate_english_content',
                 'generate_panel_digests', 'compute_embeddings', 'send_breaking_alerts',
                 'send_keyword_alerts', 'check_source_health', 'generate_entity_digests', 'run_media_qa', 'notify_media_qa']:
        monkeypatch.setattr(build, name, noop)
    async def fetch():
        return [_article('partial', '<p>完整內文</p>')], {'Test source': {'category':'Test', 'count':1}}
    async def identity(articles):
        return articles
    monkeypatch.setattr(build, 'fetch_all', fetch)
    monkeypatch.setattr(build, 'scrape_all', identity)
    monkeypatch.setattr(build, 'analyse_all', identity)


def test_matching_first_image_after_text_keeps_original_position():
    content='<p>原始導言</p><img src="https://example.com/coverphoto.jpg"><p>後文</p>'
    result,removed=build.remove_duplicate_leading_thumbnail(content,'https://example.com/coverphoto.jpg')
    assert not removed and result==content


@pytest.fixture
def windows_read_defaults(monkeypatch):
    """Keep UTF-8 snapshot tests independent of the host's default locale."""
    from pathlib import Path
    original = Path.read_text
    def read(self, encoding=None, errors=None, **kwargs):
        return original(self, encoding=encoding or "cp1252", errors=errors, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)


def test_global_cancellation_saves_partial_core(monkeypatch, tmp_path, windows_read_defaults):
    _isolate_core(monkeypatch, tmp_path)
    async def scenario():
        entered = asyncio.Event()
        async def analyse(articles):
            articles[0]['summary'] = '已完成摘要'
            entered.set()
            await asyncio.Future()
        monkeypatch.setattr(build, 'analyse_all', analyse)
        task = asyncio.create_task(build.main())
        await entered.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Cancellation must propagate')
    asyncio.run(scenario())
    data = json.loads((build.DATA_DIR / 'articles.json').read_text(encoding="utf-8"))
    assert data['articles'][0]['summary'] == '已完成摘要'
    assert '完整內文' in (build.CONTENT_DIR / 'partial.json').read_text(encoding="utf-8")
    assert build._core_saved


def test_exhausted_core_budget_skips_analysis_but_saves(monkeypatch, tmp_path, windows_read_defaults):
    _isolate_core(monkeypatch, tmp_path)
    async def scrape(articles):
        monkeypatch.setattr(build, 'CORE_BUDGET_SECONDS', 0)
        return articles
    async def no_analysis(*a):
        raise AssertionError('Analysis must not start after core budget expires')
    monkeypatch.setattr(build, 'scrape_all', scrape)
    monkeypatch.setattr(build, 'analyse_all', no_analysis)
    asyncio.run(build.main())
    assert build._core_saved
    assert (build.CONTENT_DIR / 'partial.json').exists()
    status = json.loads((build.DATA_DIR / 'build_status.json').read_text(encoding="utf-8"))
    assert status['steps']['analyse']['ok'] is False


@pytest.mark.parametrize('body', [
    '<img src="https://example.com/cover.jpg">',
    '<html><body><figure><img src="https://example.com/cover.jpg"></figure></body></html>',
])
def test_image_only_body_stays_readable_after_hero_dedup(tmp_path, monkeypatch, body, windows_read_defaults):
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'data' / 'content')
    article = _article('image-only', body)
    article['thumbnail'] = 'https://example.com/cover.jpg'
    article['summary'] = '摘要內容'
    build.save_json([article], {})
    record = json.loads((build.CONTENT_DIR / 'image-only.json').read_text(encoding="utf-8"))
    assert '摘要內容' in record['content']
    assert '閱讀原文' in record['content']
    assert '<img' not in record['content']
    assert record['quality']['fallback'] == 'minimal'


@pytest.mark.parametrize('fallback,body', [('rss-blocked', '<p>RSS</p>'), ('rss-empty', '<p>RSS</p>'), ('minimal', '<p>link</p>'), ('', None)])
def test_verified_body_survives_degraded_fetch(tmp_path, monkeypatch, fallback, body):
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'content')
    build.CONTENT_DIR.mkdir()
    old = _article('retained')
    old['thumbnail'] = 'https://example.com/hero.jpg'
    full = '<p>Verified complete body.</p><img src="https://example.com/inline.jpg">'
    quality = build.content_quality(full, source=old['source'], fallback='none')
    stamp = '2026-10-01T12:00:00+00:00'
    path = build.CONTENT_DIR / 'retained.json'
    path.write_text(json.dumps({'version': build.CONTENT_SCHEMA_VERSION, 'content': full, 'quality': quality, 'scraped_at': stamp}))
    (tmp_path / 'articles.json').write_text(json.dumps({'articles': [old]}))
    current = _article('retained', body)
    current.update(thumbnail='https://example.com/degraded.jpg', scrape_error='HTTP 403', content_quality={'fallback': fallback})
    build._retain_verified_content([current], [old])
    assert current['content'] == full  # selected before analysis
    assert current['thumbnail'] == old['thumbnail']
    assert current['content_quality'] == quality
    assert current['content_retention']['scraped_at'] == stamp
    assert current['content_retention']['latest_error'] == 'HTTP 403'
    build._write_content_sidecars([current])
    assert json.loads(path.read_text(encoding="utf-8"))['scraped_at'] == stamp
    assert json.loads(path.read_text(encoding="utf-8"))['content'] == full


@pytest.mark.parametrize('old_fallback,new_fallback,same_url,expected', [
    ('none', 'none', True, '<p>new full</p>'),
    ('rss-blocked', 'rss-blocked', True, '<p>new full</p>'),
    ('unknown', 'rss-blocked', True, '<p>new full</p>'),
    (None, 'rss-blocked', True, '<p>new full</p>'),
    ('none', 'rss-blocked', False, '<p>new full</p>'),
])
def test_retention_never_promotes_unverified_or_wrong_url(tmp_path, monkeypatch, old_fallback, new_fallback, same_url, expected):
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    old = _article('same')
    record = {'content': '<p>old body</p>'}
    if old_fallback:
        record['quality'] = {'fallback': old_fallback}
    (tmp_path / 'same.json').write_text(json.dumps(record))
    current = _article('same', '<p>new full</p>')
    current['content_quality'] = {'fallback': new_fallback}
    if not same_url:
        current['url'] += '/different'
    build._retain_verified_content([current], [old])
    assert current['content'] == expected
    assert 'content_retention' not in current


def test_retained_thumbnail_dedup_keeps_original_retrieval_time(tmp_path, monkeypatch):
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'content')
    build.CONTENT_DIR.mkdir()
    old = _article('hero')
    old['thumbnail'] = 'https://example.com/hero.jpg'
    full = '<img src="https://example.com/hero.jpg"><p>Full body</p><img src="https://example.com/inline.jpg">'
    record = {'version': build.CONTENT_SCHEMA_VERSION, 'content': full,
              'quality': build.content_quality(full, source=old['source'], fallback='none'),
              'scraped_at': '2026-10-01T12:00:00+00:00'}
    path = build.CONTENT_DIR / 'hero.json'
    path.write_text(json.dumps(record))
    (tmp_path / 'articles.json').write_text(json.dumps({'articles': [old]}))
    current = _article('hero', '<p>RSS summary</p>')
    current['content_quality'] = {'fallback': 'rss-blocked'}
    build._write_content_sidecars([current])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved['scraped_at'] == record['scraped_at']
    assert 'inline.jpg' in saved['content'] and 'hero.jpg' not in saved['content']
    assert current['thumbnail'] == old['thumbnail']
    before = path.read_bytes()
    build._write_content_sidecars([current])
    assert path.read_bytes() == before


def test_unchanged_verified_carryover_keeps_sidecar_time(tmp_path, monkeypatch):
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    article = _article('cached', '<p>full body</p>')
    article['content_quality'] = build.content_quality(article['content'], source=article['source'], fallback='none')
    record = {'version': build.CONTENT_SCHEMA_VERSION, 'content': article['content'],
              'quality': article['content_quality'], 'scraped_at': '2026-10-01T00:00:00+00:00'}
    path = tmp_path / 'cached.json'
    path.write_text(json.dumps(record))
    before = path.read_bytes()
    result = build._write_content_sidecars([article])
    assert result['unchanged'] == 1
    assert path.read_bytes() == before
    assert 'content_retention' not in article


def test_build_upcoming_keeps_conflict_when_one_candidate_becomes_past():
    articles = []
    for aid, day in [('a', '2026-10-12'), ('b', '2026-10-13')]:
        quote = '皇崗口岸啟用' + day
        articles.append(dict(id=aid, title=quote, source=aid, date='2026-10-09',
                             upcoming_events=[dict(title='皇崗口岸啟用', date_expression=day, evidence=quote)]))
    result = build.build_upcoming(articles, today=datetime(2026, 10, 13).date())
    assert result['events'] == []
    assert result['uncertain_events'][0]['candidate_dates'] == ['2026-10-12', '2026-10-13']
    assert len(result['uncertain_events'][0]['articles']) == 2
    assert build.build_upcoming(articles, today=datetime(2026, 10, 14).date())['uncertain_events'] == []


def test_build_upcoming_preserves_distinct_recurring_occurrences():
    articles = []
    for aid, day in [('a', '2026-10-12'), ('b', '2026-10-19')]:
        quote = '周會' + day + '舉行'
        articles.append(dict(id=aid, cluster_id='weekly', title=quote, source=aid, date='2026-10-09',
                             upcoming_events=[dict(title='周會', date_expression=day, evidence=quote)]))
    result = build.build_upcoming(articles, today=datetime(2026, 10, 10).date())
    assert [event['date'] for event in result['events']] == ['2026-10-12', '2026-10-19']
    assert result['uncertain_events'] == []
    single = dict(articles[0], title='周會消息',
                  content='<p>周會2026-10-12舉行。周會2026-10-19舉行。</p>',
                  upcoming_events=articles[0]['upcoming_events'] + articles[1]['upcoming_events'])
    result = build.build_upcoming([single], today=datetime(2026, 10, 10).date())
    assert [event['date'] for event in result['events']] == ['2026-10-12', '2026-10-19']


def test_corrupt_article_cache_is_quarantined_without_blocking_other_articles(monkeypatch, tmp_path):
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'data/content')
    monkeypatch.setattr(build, '_load_old_articles', lambda: [])
    monkeypatch.setattr(build, '_build_status', {})
    good = _article('good', '<p>完整內文</p>')
    bad = _article('bad', '<p>損壞快取</p>'); bad['content_hash'] = '0'*64
    stale_analysis = _article('stale', '<p>新正文</p>')
    stale_analysis.update(summary_format=1, analysis_input_hash='wrong')
    rows = [bad, good, stale_analysis]
    build.save_json(rows, {})
    assert [row['id'] for row in rows] == ['good']
    meta = json.loads((build.DATA_DIR/'articles.json').read_text(encoding='utf-8'))
    index = json.loads((build.DATA_DIR/'articles_index.json').read_text(encoding='utf-8'))
    assert [row['id'] for row in meta['articles']] == [row['id'] for row in index['articles']] == ['good']
    assert (build.CONTENT_DIR/'good.json').exists()
    assert not (build.CONTENT_DIR/'bad.json').exists()
    assert {r['id'] for r in build._build_status['cache_warnings']['quarantined']} == {'bad','stale'}
