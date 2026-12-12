"""Local fixtures; no production data. Speech is mocked only to prove pages stay silent."""
import pytest
from test_browser_smoke import _body_record, browser, news_data, _route_data, _static_server


def _long_body(page, news_data):
    record = _body_record(news_data, {
        "content": "<p>今日有<strong>重要</strong>消息。</p>" + "".join(f"<p>第{i}段。" + "長文章內容。" * 30 + "</p>" for i in range(40))})
    for article in news_data['articles']:
        article['key_sentences_content_hash'] = record['content_hash']
    page.route('**/data/content/**', lambda route: route.fulfill(json=record))


def _speech(page):
    page.add_init_script('''
      window.ttsCalls=[];
      window.speechSynthesis.getVoices=()=>[];
      window.speechSynthesis.speak=u=>{window.currentUtterance=u;ttsCalls.push(u.text)};
      window.speechSynthesis.cancel=()=>{window.didCancel=true};
      window.speechSynthesis.pause=()=>{};window.speechSynthesis.resume=()=>{};
    ''')


def _seed_saved(page):
    """A device's existing data survives even though its save controls are gone."""
    page.add_init_script('''
      if(localStorage.getItem('rss_reader_state_v1')===null)
        localStorage.setItem('rss_reader_state_v1',JSON.stringify({a0:{saved:true,read:false,updated:1}}));
    ''')


@pytest.mark.parametrize('width', [390, 1280])
def test_local_status_preferences_and_manual_resume_without_autoplay(browser, news_data, width):
    with _static_server() as base:
        context = browser.new_context(viewport={'width': width, 'height': 900}, service_workers='block')
        page = context.new_page()
        _route_data(page, news_data)
        _long_body(page, news_data)
        _speech(page)
        _seed_saved(page)
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        assert page.locator('#readerSaveLater').count() == 0
        assert page.evaluate("RssReaderState.articleState('a0').saved")
        page.locator('#readerRead').click()
        page.locator('#fontSmall').click()
        page.locator('#highlightToggle').click()
        page.evaluate("scrollTo(0, document.querySelector('#content').offsetTop + 1500)")
        page.wait_for_function("RssReaderState.articleState('a0').position > 0")
        position = page.evaluate("RssReaderState.articleState('a0').position")
        page.reload()
        page.locator('#readerResume').wait_for()
        assert page.evaluate("RssReaderState.articleState('a0').saved")
        assert page.locator('#readerRead').get_attribute('aria-pressed') == 'true'
        assert page.locator('#fontSmall').get_attribute('aria-pressed') == 'true'
        assert page.locator('#highlightToggle').get_attribute('aria-pressed') == 'false'
        assert page.evaluate('ttsCalls.length') == 0
        assert page.evaluate("RssReaderState.articleState('a0').position") == position
        page.locator('#readerResume').click()
        assert page.evaluate('scrollY') > 1000
        assert page.locator('#readerSaveLater').count() == 0
        assert page.evaluate("RssReaderState.articleState('a0').saved")
        context.close()


def test_denied_storage_keeps_current_page_state_and_discloses_limit(browser, news_data):
    with _static_server() as base:
        context = browser.new_context(viewport={'width': 390, 'height': 900}, service_workers='block')
        page = context.new_page()
        _route_data(page, news_data)
        _speech(page)
        page.add_init_script("Storage.prototype.getItem=Storage.prototype.setItem=()=>{throw new DOMException('blocked','SecurityError')}")
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        page.locator('#readerRead').click()
        assert page.locator('#readerSaveLater').count() == 0
        assert page.evaluate("RssReaderState.articleState('a0').read")
        assert '本次頁面' in page.locator('#readerLocalStatus').inner_text()
        page.reload()
        page.locator('#content strong').wait_for()
        assert not page.evaluate("RssReaderState.articleState('a0').read")
        assert page.evaluate('ttsCalls.length') == 0
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        context.close()


def test_loaded_reader_keeps_local_actions_offline_and_isolates_articles(browser, news_data):
    with _static_server() as base:
        context = browser.new_context(viewport={'width': 390, 'height': 900}, service_workers='block')
        page = context.new_page()
        _route_data(page, news_data)
        _speech(page)
        _seed_saved(page)
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        context.set_offline(True)
        page.locator('#readerRead').click()
        assert page.evaluate("RssReaderState.articleState('a0').saved")
        assert page.locator('#readerSaveLater').count() == 0
        context.set_offline(False)
        page.goto(base + '/article.html?id=a1')
        page.locator('#content strong').wait_for()
        assert not page.evaluate("RssReaderState.articleState('a1').saved")
        assert page.locator('#readerRead').get_attribute('aria-pressed') == 'false'
        assert page.evaluate('ttsCalls.length') == 0
        page.goto(base + '/article.html?id=a0')
        page.locator('#content strong').wait_for()
        assert page.locator('#readerRead').get_attribute('aria-pressed') == 'true'
        assert page.evaluate("RssReaderState.articleState('a0').saved")
        assert page.evaluate('ttsCalls.length') == 0
        context.close()


def test_two_tabs_sync_read_state_preserve_saved_data_position_and_silence(browser, news_data):
    with _static_server() as base:
        context = browser.new_context(service_workers='block')
        first, second = context.new_page(), context.new_page()
        for page in (first, second):
            _route_data(page, news_data)
            _long_body(page, news_data)
            _speech(page)
            page.goto(base + '/article.html?id=a0')
            page.locator('#content strong').wait_for()
        first.evaluate("scrollTo(0, document.querySelector('#content').offsetTop + 1500)")
        first.wait_for_function("RssReaderState.articleState('a0').position > 0")
        first.evaluate('window.didCancel=false')
        scroll = first.evaluate('scrollY')

        second.locator('#readerRead').click()
        first.wait_for_function("document.querySelector('#readerRead').getAttribute('aria-pressed') === 'true'")
        assert first.locator('#readerRead').inner_text() == '標記未讀'
        # An older cached tab can still use the retained state API. The new UI
        # observes its saved flag without recreating a bookmark control.
        second.evaluate("RssReaderState.saveLater('a0',true)")
        first.wait_for_function("RssReaderState.articleState('a0').saved")
        assert first.locator('#readerSaveLater').count() == 0
        assert first.evaluate('scrollY') == scroll
        assert first.evaluate('ttsCalls.length') == 0
        assert not first.evaluate('didCancel')

        first.locator('#readerRead').click()
        second.wait_for_function("document.querySelector('#readerRead').getAttribute('aria-pressed') === 'false'")
        assert second.locator('#readerRead').inner_text() == '標記已讀'
        first.evaluate("RssReaderState.saveLater('a0',false)")
        second.wait_for_function("!RssReaderState.articleState('a0').saved")
        assert second.locator('#readerSaveLater').count() == 0
        assert not second.evaluate("RssReaderState.articleState('a0').read")
        assert not second.evaluate("RssReaderState.articleState('a0').saved")
        context.close()
