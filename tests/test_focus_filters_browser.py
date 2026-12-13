"""話題聚焦 and 今日焦點 are one focus at a time, never ANDed together.

Owner screenshot 2026-12-12: after tapping 特朗普 in 今日焦點 and then a
topic, the feed showed "特朗普 · 焦點 · 0 篇" with a "清除話題" button and
the topic tile highlighted. Both filters were active and ANDed to nothing.
"""
import pytest
from test_browser_smoke import browser, news_data, _route_data, _static_server

ENTITY = {"type": "people", "name": "甲先生", "count": 2, "article_ids": ["a2", "a4"]}


@pytest.fixture
def focus_data(news_data):
    base = news_data["articles"][0]
    articles = []
    for i in range(6):
        row = dict(base, id=f"a{i}", title=f"焦點測試新聞 {i}", topic=f"測試話題{i}",
                   category="新聞" if i < 4 else "國際")
        row["date"] = news_data["articles"][min(i, 2)]["date"]
        articles.append(row)
    news_data["articles"] = articles
    news_data["sources"] = {"測試來源": {"count": 6, "effective_count": 6}}
    news_data["trending_topics"] = [
        {"topic": "話題甲", "count": 2, "heat": 50, "article_ids": ["a0", "a1"]},
        {"topic": "話題乙", "count": 2, "heat": 40, "article_ids": ["a2", "a3"]},
    ]
    return news_data


def _open(browser, focus_data, width, base):
    context = browser.new_context(viewport={'width': width, 'height': 900}, is_mobile=width < 800,
                                  has_touch=width < 800, service_workers='block')
    page = context.new_page()
    _route_data(page, focus_data)
    page.route('**/data/entities.json', lambda route: route.fulfill(json={"entities": [ENTITY]}))
    page.goto(base + '/index.html')
    page.locator('#feed a.card').first.wait_for()
    page.locator('#entityList button[data-entity]').first.wait_for(state='attached')
    return context, page


def _show_ai_rail(page, width):
    if width < 800:
        page.locator('#mobileTabs [data-view="ai"]').click()
        page.locator('[data-ai-mode="analysis"]').first.click()


def _title_and_count(page):
    return page.locator('#feedTitle').inner_text(), page.locator('#resultCount').inner_text()


@pytest.mark.parametrize('width', [390, 951, 1280])
def test_topic_after_entity_shows_only_the_topic(browser, focus_data, width):
    with _static_server() as base:
        context, page = _open(browser, focus_data, width, base)
        _show_ai_rail(page, width)
        page.locator('#entityList button[data-entity]').first.click()
        title, count = _title_and_count(page)
        assert title == '甲先生 · 焦點' and count.startswith('2 篇') and '清除焦點' in count
        _show_ai_rail(page, width)
        page.locator('#topicGrid button[data-topic="話題甲"]').click()
        title, count = _title_and_count(page)
        assert title == '話題甲 · 話題', title
        assert count.startswith('2 篇') and '清除話題' in count and '清除焦點' not in count, count
        assert page.locator('#entityList button.active').count() == 0
        context.close()


@pytest.mark.parametrize('width', [390, 1280])
def test_entity_after_topic_shows_only_the_entity(browser, focus_data, width):
    with _static_server() as base:
        context, page = _open(browser, focus_data, width, base)
        _show_ai_rail(page, width)
        page.locator('#topicGrid button[data-topic="話題甲"]').click()
        assert _title_and_count(page)[0] == '話題甲 · 話題'
        _show_ai_rail(page, width)
        page.locator('#entityList button[data-entity]').first.click()
        title, count = _title_and_count(page)
        assert title == '甲先生 · 焦點', title
        assert count.startswith('2 篇') and '清除焦點' in count and '清除話題' not in count, count
        assert page.locator('#topicGrid button.topic.active').count() == 0
        # Clearing the entity returns to the plain feed, not a hidden topic.
        page.locator('#clearEntity').click()
        assert '清除' not in _title_and_count(page)[1]
        context.close()


def test_category_navigation_ends_an_entity_focus(browser, focus_data):
    with _static_server() as base:
        context, page = _open(browser, focus_data, 1280, base)
        page.locator('#entityList button[data-entity]').first.click()
        assert _title_and_count(page)[0] == '甲先生 · 焦點'
        page.locator('#categoryNav [data-tree-category="國際"]').click()
        title, count = _title_and_count(page)
        assert title == '國際新聞流' and '清除焦點' not in count, (title, count)
        context.close()


def test_mobile_category_chip_ends_an_entity_focus(browser, focus_data):
    with _static_server() as base:
        context, page = _open(browser, focus_data, 390, base)
        _show_ai_rail(page, 390)
        page.locator('#entityList button[data-entity]').first.click()
        assert _title_and_count(page)[0] == '甲先生 · 焦點'
        page.locator('#mobileSubHome [data-time-mode="category"]').click()
        assert '清除焦點' not in _title_and_count(page)[1]
        context.close()


@pytest.mark.parametrize('width', [390, 1280])
def test_entity_highlight_follows_the_focus(browser, focus_data, width):
    # The list was only built when entities.json arrived, so a tap never
    # lit the chosen item, and nothing un-lit it either (audit 2026-12-14).
    with _static_server() as base:
        context, page = _open(browser, focus_data, width, base)
        button = page.locator('#entityList button[data-entity]').first
        lit = lambda: ('active' in (button.get_attribute('class') or '').split(), button.get_attribute('aria-pressed'))
        assert lit() == (False, 'false')
        _show_ai_rail(page, width)
        button.click()
        assert lit() == (True, 'true')
        _show_ai_rail(page, width)
        page.locator('#topicGrid button[data-topic="話題甲"]').click()
        assert lit() == (False, 'false')        # a topic replaces the focus
        _show_ai_rail(page, width)
        button.click()
        assert lit() == (True, 'true')
        page.locator('#clearEntity').click()
        assert lit() == (False, 'false')        # cleared from the feed header
        _show_ai_rail(page, width)
        button.click()
        assert lit() == (True, 'true')
        if width >= 800:
            button.click()                      # desktop: second tap on the same item
        else:
            _show_ai_rail(page, width)          # mobile: changing view ends the focus
        assert lit() == (False, 'false')
        context.close()
