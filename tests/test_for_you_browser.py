"""為你推介 card on the homepage: device history in, picks out, nothing uploaded."""
import json
import time

import pytest
from test_browser_smoke import browser, news_data, _route_data, _static_server

TITLES = ["尖沙咀酒店職員揭私家車司機酒後駕駛", "荔景專線小巴失控撼消防栓",
          "元朗過路男遭的士撞飛上車頭蓋腳傷送院　警方正調查事故原因及司機有否違例駕駛",
          "小米18正式發布", "天文台預測季候風", "玫瑰戰爭大結局"]
SIMILAR = {"a0": ["a1", "a2"], "a1": ["a3"], "a2": [], "a3": [], "a4": [], "a5": []}


@pytest.fixture
def picks_data(news_data):
    base = news_data["articles"][0]
    news_data["articles"] = [dict(base, id=f"a{i}", title=title, topic=f"話題{i}")
                             for i, title in enumerate(TITLES)]
    news_data["sources"] = {"測試來源": {"count": 6, "effective_count": 6}}
    return news_data


def _open(browser, data, width, history=None):
    context = browser.new_context(viewport={'width': width, 'height': 900}, is_mobile=width < 800,
                                  has_touch=width < 800, service_workers='block')
    if history is not None:
        context.add_init_script(f"localStorage.setItem('rss_reader_state_v1', {json.dumps(json.dumps(history))})")
    page = context.new_page()
    requested = []
    _route_data(page, data)
    def similar(route):
        requested.append(route.request.url)
        route.fulfill(json=SIMILAR)
    page.route('**/data/similar.json', similar)
    return context, page, requested


def _read_first_article():
    return {"a0": {"read": False, "saved": False, "position": 0.5, "updated": int(time.time() * 1000)}}


@pytest.mark.parametrize('width', [390, 951, 1280])
def test_card_lists_unread_related_articles_with_the_reason(browser, picks_data, width):
    with _static_server() as base:
        context, page, requested = _open(browser, picks_data, width, _read_first_article())
        page.goto(base + '/index.html')
        card = page.locator('#forYou')
        card.locator('.for-you-list li').first.wait_for()
        titles = card.locator('.for-you-list a').all_inner_texts()
        assert titles[:2] == [TITLES[1], TITLES[2]] and TITLES[0] not in titles
        assert f'因為你睇過《{TITLES[0][:11]}…》' in card.inner_text()
        assert card.locator('.for-you-list a').first.get_attribute('href') == 'article.html?id=a1'
        assert len(requested) == 1
        # Long titles wrap inside the card instead of running off its edge.
        right = card.bounding_box()['x'] + card.bounding_box()['width']
        edges = card.locator('.for-you-list li').evaluate_all('(els) => els.map(e => e.getBoundingClientRect().right)')
        assert max(edges) <= right + 0.5, (edges, right)
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        context.close()


def test_no_history_means_no_card_and_no_download(browser, picks_data):
    with _static_server() as base:
        context, page, requested = _open(browser, picks_data, 1280)
        page.goto(base + '/index.html')
        page.locator('#feed a.card').first.wait_for()
        page.wait_for_timeout(300)
        assert page.locator('#forYou').is_hidden()
        assert requested == []
        context.close()


def test_collapse_is_remembered_and_mobile_shows_it_only_on_the_timeline(browser, picks_data):
    with _static_server() as base:
        context, page, _ = _open(browser, picks_data, 390, _read_first_article())
        page.goto(base + '/index.html')
        page.locator('#forYou .for-you-list li').first.wait_for()
        page.locator('#forYouToggle').click()
        assert page.locator('#forYou .for-you-list').is_hidden()
        page.reload()
        page.locator('#forYouToggle').wait_for()
        assert page.locator('#forYouToggle').get_attribute('aria-expanded') == 'false'
        assert page.locator('#forYou .for-you-list').is_hidden()
        page.locator('#mobileTabs [data-view="ai"]').click()
        assert page.locator('#forYou').is_hidden()
        page.locator('#mobileTabs [data-view="home"]').click()
        assert page.locator('#forYou').is_visible()
        context.close()
