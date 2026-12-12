import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import entity_digest as ED


def _article(**overrides):
    base = {
        "id": "a1",
        "date": datetime.now(timezone.utc).isoformat(),
        "duplicate_of": None,
        "entities": {"people": [], "companies": [], "places": []},
    }
    base.update(overrides)
    return base


def test_aggregate_entities_requires_min_articles(monkeypatch):
    monkeypatch.setattr(ED, "ENTITY_MIN_ARTICLES", 2)
    articles = [
        _article(id="a1", entities={"people": ["馬斯克"], "companies": [], "places": []}),
        _article(id="a2", entities={"people": ["馬斯克"], "companies": [], "places": []}),
        _article(id="a3", entities={"people": ["王小明"], "companies": [], "places": []}),
    ]
    out = ED.aggregate_entities(articles)
    names = {e["name"]: e["count"] for e in out}
    assert names == {"馬斯克": 2}


def test_aggregate_entities_merges_simplified_and_traditional_variants(monkeypatch):
    # 2026-07-21 audit finding：AI extract 嘅 entity name 有時會混雜簡體字，
    # 同一個真實實體因為簡繁唔同會拆散做幾個 entry，各自 count 被稀釋。
    # 而家全部轉做 zh-hk 先做 key，簡繁變體應該合併埋一齊。
    monkeypatch.setattr(ED, "ENTITY_MIN_ARTICLES", 2)
    articles = [
        _article(id="a1", entities={"companies": ["谷歌"], "people": [], "places": []}),
        _article(id="a2", entities={"companies": ["谷歌"], "people": [], "places": []}),
        # 簡體「地区」風格嘅字混入 traditional 文本嘅情況，用簡體「腾讯」做例子
        _article(id="a3", entities={"companies": ["腾讯"], "people": [], "places": []}),
        _article(id="a4", entities={"companies": ["騰訊"], "people": [], "places": []}),
    ]
    out = ED.aggregate_entities(articles)
    companies = {e["name"]: e["count"] for e in out}
    assert companies.get("谷歌") == 2
    # 「腾讯」（簡）同「騰訊」（繁）應該 merge 做同一個 entry，count 加埋做 2
    assert len([n for n in companies if "腾讯" in n or "騰訊" in n]) == 1
    merged_name = next(n for n in companies if "腾讯" in n or "騰訊" in n)
    assert companies[merged_name] == 2


def test_aggregate_entities_skips_duplicates_and_old_and_short_names(monkeypatch):
    monkeypatch.setattr(ED, "ENTITY_MIN_ARTICLES", 1)
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(hours=ED.ENTITY_WINDOW_HOURS + 1)).isoformat()
    articles = [
        _article(id="dup", duplicate_of="a1", entities={"people": ["王大文"], "companies": [], "places": []}),
        _article(id="old", date=stale, entities={"people": ["陳小明"], "companies": [], "places": []}),
        _article(id="short", entities={"people": ["A"], "companies": [], "places": []}),  # len < 2, skipped
        _article(id="ok", entities={"people": ["李四"], "companies": [], "places": []}),
    ]
    out = ED.aggregate_entities(articles)
    names = {e["name"] for e in out}
    assert names == {"李四"}


def test_aggregate_entities_caps_per_type(monkeypatch):
    monkeypatch.setattr(ED, "ENTITY_MIN_ARTICLES", 1)
    monkeypatch.setattr(ED, "ENTITY_MAX_PER_TYPE", 2)
    articles = [
        _article(id=f"a{i}", entities={"people": [f"人物{i}"], "companies": [], "places": []})
        for i in range(5)
    ]
    out = ED.aggregate_entities(articles)
    assert len(out) == 2


# ── 別名合併（2026-07-25）──

def test_canonical_entity_merges_known_aliases():
    from src.entity_digest import canonical_entity
    assert canonical_entity("companies", "香港天文台") == "天文台"
    assert canonical_entity("companies", "港鐵公司") == "港鐵"
    assert canonical_entity("companies", "無綫集團") == "TVB"
    assert canonical_entity("companies", "電視廣播有限公司") == "TVB"


def test_canonical_entity_still_normalises_simplified():
    # 簡繁 normalize 要保留——AI 偶爾出簡體，唔轉就同繁體版拆成兩個實體。
    from src.entity_digest import canonical_entity
    assert canonical_entity("people", "李慧琼") == "李慧瓊"


def test_canonical_entity_is_type_scoped():
    # 「香港海關」係 companies、「香港」係 places——alias 一定要連 type 一齊
    # 比對，唔係會跨類撞名。
    from src.entity_digest import canonical_entity
    assert canonical_entity("companies", "海關") == "香港海關"
    assert canonical_entity("places", "海關") == "海關"


def test_canonical_entity_does_not_merge_lookalikes():
    # 呢個係唔可以用 substring 自動合併嘅原因——全部都係真數據入面出現過。
    from src.entity_digest import canonical_entity
    assert canonical_entity("places", "京都") == "京都"          # ⊂ 東京都
    assert canonical_entity("places", "東京都") == "東京都"
    assert canonical_entity("companies", "歐洲南方天文台") == "歐洲南方天文台"  # ⊂ 天文台
    assert canonical_entity("places", "香港會議展覽中心") == "香港會議展覽中心"  # ⊂ 香港


def test_canonical_entity_keeps_place_granularity():
    # 「廣東東部」唔可以 merge 落「廣東」——打風報道講嘅正正係東部沿岸。
    from src.entity_digest import canonical_entity
    assert canonical_entity("places", "廣東東部") == "廣東東部"
    assert canonical_entity("places", "廣東東部沿岸") == "廣東東部"


def test_apple_aliases_are_exact_and_company_scoped(monkeypatch):
    assert ED.canonical_entity('companies', 'Apple') == '蘋果'
    assert ED.canonical_entity('companies', '蘋果公司') == '蘋果'
    assert ED.canonical_entity('companies', 'Apple Daily') == 'Apple Daily'
    assert ED.canonical_entity('companies', '蘋果日報') == '蘋果日報'
    assert ED.canonical_entity('places', 'Apple') == 'Apple'
    monkeypatch.setattr(ED, 'ENTITY_MIN_ARTICLES', 2)
    rows = [_article(id='a', entities={'companies': ['Apple', '蘋果']}), _article(id='b', entities={'companies': ['蘋果公司']})]
    assert ED.aggregate_entities(rows) == [{'type': 'companies', 'name': '蘋果', 'count': 2, 'article_ids': ['a', 'b']}]


def test_entity_signature_tracks_input_and_prompt(monkeypatch):
    entity = {'type': 'companies', 'name': '蘋果', 'article_ids': ['a']}
    article = {'id': 'a', 'title': 'Original', 'summary': 'Summary', 'source': 'Publisher', 'date': '2026-10-10', 'url': 'https://example.com/a'}
    original = ED._entity_sig(entity, {'a': article})
    for field in ('title', 'summary', 'source', 'date', 'url'):
        assert ED._entity_sig(entity, {'a': {**article, field: 'Corrected'}}) != original
    monkeypatch.setattr(ED, 'ENTITY_SUMMARY_PROMPT', ED.ENTITY_SUMMARY_PROMPT + ' amended')
    assert ED._entity_sig(entity, {'a': article}) != original


def test_entity_correction_invalidates_cached_summary_without_ai(monkeypatch, tmp_path):
    import asyncio
    import json
    monkeypatch.setattr(ED, 'OUTPUT_PATH', tmp_path / 'entities.json')
    monkeypatch.setattr(ED, 'LLM_API_KEY', '')
    monkeypatch.setattr(ED, 'ENTITY_MIN_ARTICLES', 1)
    article = _article(title='Original', summary='Old summary', entities={'companies': ['Apple']})
    entity = ED.aggregate_entities([article])[0]
    entity.update(summary='Old cached conclusion', version=ED.ENTITY_VERSION,
                  sig=ED._entity_sig(entity, {article['id']: article}))
    ED.OUTPUT_PATH.write_text(json.dumps({'entities': [entity]}))
    asyncio.run(ED.generate_entity_digests([{**article, 'summary': 'Corrected facts'}]))
    output = json.loads(ED.OUTPUT_PATH.read_text(encoding="utf-8"))
    assert output['entities'][0]['summary'] == ''
    assert output['entities'][0]['sig'] != entity['sig']
    asyncio.run(ED.generate_entity_digests([]))
    assert json.loads(ED.OUTPUT_PATH.read_text(encoding="utf-8"))['entities'] == []


def _dated(i, **extra):
    return {'id': f'a{i:02}', 'title': f'Title {i}', 'summary': f'Summary {i}', 'source': 'Publisher',
            'date': f'2026-12-{i + 1:02}T08:00:00+08:00', 'url': f'https://example.com/{i}', **extra}


def test_entity_summary_reads_the_newest_articles():
    articles = {row['id']: row for row in (_dated(i) for i in range(12))}
    entity = {'type': 'people', 'name': '人物', 'article_ids': sorted(articles)}
    assert ED._input_article_ids(entity, articles) == [f'a{i:02}' for i in range(11, 3, -1)]
    message = ED._entity_user_message(entity, articles)
    assert 'Title 11' in message and 'Title 0：' not in message


def test_entity_input_order_uses_real_time_not_offset_text():
    # 08:30+08:00 (00:30Z) is later than 23:00+00:00 the day before.
    articles = {'late': {**_dated(1), 'id': 'late', 'date': '2026-12-02T08:30:00+08:00'},
                'early': {**_dated(1), 'id': 'early', 'date': '2026-12-01T23:00:00+00:00'}}
    entity = {'type': 'people', 'name': '人物', 'article_ids': ['early', 'late']}
    assert ED._input_article_ids(entity, articles) == ['late', 'early']


def test_entity_signature_ignores_members_outside_the_input():
    articles = {row['id']: row for row in (_dated(i) for i in range(2, 12))}
    entity = {'type': 'people', 'name': '人物', 'article_ids': sorted(articles)}
    before = ED._entity_sig(entity, articles)
    older = {**articles, 'a00': _dated(0)}
    assert ED._entity_sig({**entity, 'article_ids': sorted(older)}, older) == before
    newer = {**articles, 'a20': _dated(20)}
    assert ED._entity_sig({**entity, 'article_ids': sorted(newer)}, newer) != before


def test_entity_cap_matches_what_the_homepage_shows():
    source = (Path(__file__).resolve().parents[1] / 'docs/js/index.js').read_text(encoding='utf-8')
    block = source[source.index('function renderEntities'):]
    shown = int(re.search(r'\.slice\(0, (\d+)\)', block).group(1))
    assert ED.ENTITY_MAX_PER_TYPE == shown, '每類寫幾多個摘要要同首頁顯示數目一致'
