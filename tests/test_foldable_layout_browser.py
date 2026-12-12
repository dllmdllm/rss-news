"""Phone postures stay mobile; 801-1180px uses two columns, not three.

iPhone Duo's inner display in landscape is 951 CSS px wide and only ~600px
tall. The desktop three-column layout squeezed the article body to ~270px
(read time wrapped one character per line) and made the homepage topbar
overlap (owner screenshot, 2026-12-12). With Safari's vertical tab sidebar
open the same screen leaves ~866px, which used to fall back to the phone
layout (bottom tab bar on a ~585px-tall screen; second owner screenshot).
"""
import pytest
from test_browser_smoke import _body_record, browser, news_data, _route_data, _static_server

# Inner landscape with the vertical tab sidebar, the narrowest two-column
# width, and plain inner landscape.
TWO_COLUMN = [(801, 585), (866, 585), (951, 620)]
# Outer screen, inner portrait with and without the sidebar, and the widest
# width that is still a phone layout.
PHONE = [(382, 740), (584, 860), (669, 860), (800, 585)]
LEAD_SVG = ('<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="675">'
            '<rect width="1200" height="675" fill="#3a6"/></svg>')


def _context(browser, width, height):
    return browser.new_context(viewport={'width': width, 'height': height}, is_mobile=True,
                               has_touch=True, service_workers='block')


@pytest.mark.parametrize('font', ['small', 'normal', 'large'])
@pytest.mark.parametrize('width,height', TWO_COLUMN)
def test_article_keeps_a_readable_body_column_on_a_foldable(browser, news_data, font, width, height):
    with _static_server() as base:
        context = _context(browser, width, height)
        context.add_init_script(f"localStorage.setItem('rss_font_size', '{font}')")
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        classes = page.evaluate('document.body.className')
        assert ('fs-small' in classes) == (font == 'small') and ('fs-large' in classes) == (font == 'large')
        main = page.locator('.main').bounding_box()
        # Only the AI rail (at most 340px) comes off the width.
        assert main['width'] >= max(450, width - 345), main
        # One line, not one character per line.
        assert page.locator('#readTime').bounding_box()['height'] < 40
        assert page.locator('.toolbar .mobile-back').is_visible()
        assert not page.locator('.side .back').is_visible()
        ai = page.locator('.ai').bounding_box()
        assert ai['x'] >= main['x'] + main['width'] - 1
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        page.locator('#aiToggle').click()
        assert page.locator('.main').bounding_box()['width'] > width - 60
        context.close()


@pytest.mark.parametrize('width,height', TWO_COLUMN)
def test_homepage_uses_a_category_row_and_an_unbroken_topbar_on_a_foldable(browser, news_data, width, height):
    with _static_server() as base:
        context = _context(browser, width, height)
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/index.html')
        page.locator('#feed a.card').first.wait_for()
        assert not page.locator('#mobileTabs').is_visible()
        assert 'mobile-' not in page.evaluate('document.body.className')
        nav = page.locator('#categoryNav').bounding_box()
        assert nav['height'] < 70, nav  # one horizontal row of chips
        heads = page.locator('#categoryNav .tree-head').evaluate_all('(els) => els.map(e => e.getBoundingClientRect().height)')
        assert heads and max(heads) < 50  # labels never wrap
        search = page.locator('#search').bounding_box()
        mode = page.locator('#modeNav').bounding_box()
        assert search['width'] >= 140, search
        assert search['x'] + search['width'] <= mode['x']  # no overlap
        assert abs(search['y'] - mode['y']) < 20  # still one row
        assert page.locator('.ai').is_visible()
        assert not page.locator('.side .brand').is_visible()
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        page.locator('#categoryNav .tree-head').nth(1).click()
        page.wait_for_function('document.querySelector("#feedTitle").textContent.length > 0')
        assert page.locator('#categoryNav .tree-head.active').count() == 1
        context.close()


@pytest.mark.parametrize('width,height', PHONE)
def test_phone_postures_keep_the_mobile_layout(browser, news_data, width, height):
    with _static_server() as base:
        context = _context(browser, width, height)
        page = context.new_page()
        _route_data(page, news_data)
        page.goto(base + '/index.html')
        page.locator('#feed a.card').first.wait_for()
        assert page.locator('#mobileTabs').is_visible()
        assert 'mobile-home' in page.evaluate('document.body.className')
        assert not page.locator('.side').is_visible()
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        assert page.locator('.toolbar .mobile-back').is_visible()
        main = page.locator('.main').bounding_box()
        ai = page.locator('.ai').bounding_box()
        assert main['width'] > width - 2 and ai['y'] >= main['y'] + main['height'] - 1  # stacked
        assert not page.evaluate('document.documentElement.scrollWidth > innerWidth')
        context.close()


@pytest.mark.parametrize('width,height', [(382, 740), (669, 860), (866, 585), (951, 620), (1180, 820)])
def test_lead_image_spans_the_whole_card(browser, news_data, width, height):
    # aspect-ratio + max-height used to cap the image at 427/480px wide and
    # leave the rest of a wider card blank (owner screenshot, 2026-12-12).
    news_data['articles'][0]['thumbnail'] = 'https://example.com/lead.svg'
    with _static_server() as base:
        context = _context(browser, width, height)
        page = context.new_page()
        _route_data(page, news_data)
        page.route('**/lead.svg', lambda route: route.fulfill(content_type='image/svg+xml', body=LEAD_SVG))
        page.goto(base + '/index.html')
        page.locator('#leadStory .lead-media img').wait_for()
        lead = page.locator('#leadStory').bounding_box()
        media = page.locator('#leadStory .lead-media').bounding_box()
        assert lead['width'] - media['width'] <= 4, (lead, media)
        assert 150 <= media['height'] <= 240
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
