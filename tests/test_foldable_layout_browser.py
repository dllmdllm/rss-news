"""Tablet/foldable-landscape widths (901-1180px) use two columns, not three.

iPhone Duo's inner display in landscape is 951 CSS px wide and only ~600px
tall. The desktop three-column layout squeezed the article body to ~270px
(read time wrapped one character per line) and made the homepage topbar
overlap (owner screenshot, 2026-12-12).
"""
import pytest
from test_browser_smoke import _body_record, browser, news_data, _route_data, _static_server

FOLDABLE = {'width': 951, 'height': 620}


def _context(browser):
    return browser.new_context(viewport=FOLDABLE, is_mobile=True, has_touch=True, service_workers='block')


@pytest.mark.parametrize('font', ['small', 'normal', 'large'])
def test_article_keeps_a_readable_body_column_on_a_foldable(browser, news_data, font):
    with _static_server() as base:
        context = _context(browser)
        context.add_init_script(f"localStorage.setItem('rss_font_size', '{font}')")
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        classes = page.evaluate('document.body.className')
        assert ('fs-small' in classes) == (font == 'small') and ('fs-large' in classes) == (font == 'large')
        main = page.locator('.main').bounding_box()
        assert main['width'] >= 560, main
        # One line, not one character per line.
        assert page.locator('#readTime').bounding_box()['height'] < 40
        assert page.locator('.toolbar .mobile-back').is_visible()
        assert not page.locator('.side .back').is_visible()
        ai = page.locator('.ai').bounding_box()
        assert ai['x'] >= main['x'] + main['width'] - 1
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        page.locator('#aiToggle').click()
        assert page.locator('.main').bounding_box()['width'] > 900
        context.close()


def test_homepage_uses_a_category_row_and_an_unbroken_topbar_on_a_foldable(browser, news_data):
    with _static_server() as base:
        context = _context(browser)
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/index.html')
        page.locator('#feed a.card').first.wait_for()
        nav = page.locator('#categoryNav').bounding_box()
        assert nav['height'] < 70, nav  # one horizontal row of chips
        heads = page.locator('#categoryNav .tree-head').evaluate_all('(els) => els.map(e => e.getBoundingClientRect().height)')
        assert heads and max(heads) < 50  # labels never wrap
        search = page.locator('#search').bounding_box()
        mode = page.locator('#modeNav').bounding_box()
        assert search['width'] >= 150
        assert search['x'] + search['width'] <= mode['x']  # no overlap
        assert page.locator('.ai').is_visible()
        assert not page.locator('.side .brand').is_visible()
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        page.locator('#categoryNav .tree-head').nth(1).click()
        page.wait_for_function('document.querySelector("#feedTitle").textContent.length > 0')
        assert page.locator('#categoryNav .tree-head.active').count() == 1
        context.close()


@pytest.mark.parametrize('width', [1280, 1440])
def test_desktop_keeps_three_columns(browser, news_data, width):
    with _static_server() as base:
        context = browser.new_context(viewport={'width': width, 'height': 900}, service_workers='block')
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/index.html')
        page.locator('#feed a.card').first.wait_for()
        side = page.locator('.side').bounding_box()
        assert side['height'] > 600 and side['width'] < 260  # vertical sidebar
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        assert page.locator('.side .back').is_visible()
        context.close()
