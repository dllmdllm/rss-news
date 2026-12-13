"""Source-verified boilerplate removal (src/boilerplate.py) and date bounds."""
import hashlib
from datetime import datetime, timedelta, timezone

import pytest

import build
from src import fetch
from src.boilerplate import strip_known_boilerplate


def text_of(html):
    from bs4 import BeautifulSoup
    return BeautifulSoup(html, 'html.parser').get_text(' ', strip=True)


def clean(html, source):
    result, changed = strip_known_boilerplate(html, source)
    again, changed_again = strip_known_boilerplate(result, source)
    assert again == result and not changed_again, 'rules must be idempotent'
    return result, changed


def test_yahoo_rail_and_everything_after_it_is_removed():
    body = ('<html><body><p>文章第一段。</p><img src="https://example.com/a.jpg"><p>文章最後一段。</p>'
            '<h2>\n其他人也在看\n</h2><p>另一篇完全無關嘅新聞。</p>'
            '<img alt="推介" src="https://example.com/rail.jpg"><p>再一篇。</p></body></html>')
    result, changed = clean(body, 'Yahoo 科技')
    assert changed and '文章最後一段' in result and 'a.jpg' in result
    assert '其他人也在看' not in result and '無關' not in result and 'rail.jpg' not in result


def test_yahoo_rule_ignores_the_phrase_inside_a_sentence_and_other_sources():
    body = '<p>讀者可以留意其他人也在看嘅內容。</p>'
    assert clean(body, 'Yahoo 科技') == (body, False)
    rail = '<h2>其他人也在看</h2><p>x</p>'
    assert clean(rail, 'Unwire') == (rail, False)


@pytest.mark.parametrize('stamps', [
    '<p>發佈時間：19:00 2026-12-10 HKT</p>',
    '<p>更新時間：17:16 2026-12-11 HKT<br/>發佈時間：17:16 2026-12-11 HKT</p> <p>發佈時間：17:16 2026-12-11 HKT</p>',
])
def test_stheadline_leading_stamps_are_removed_so_the_hero_comes_first(stamps):
    body = f'<html><body>{stamps}<img src="https://example.com/hero.jpg"/><p>正文。</p></body></html>'
    result, changed = clean(body, '星島頭條')
    assert changed and '時間：' not in result
    assert result.index('hero.jpg') < result.index('正文')


def test_stheadline_keeps_a_stamp_quoted_inside_the_story():
    body = '<p>正文開始。</p><p>發佈時間：19:00 2026-12-10 HKT</p>'
    assert clean(body, '星島頭條') == (body, False)


def test_oncc_credit_and_promos_are_removed_only_at_the_end():
    body = ('<p>新聞內容。</p><p>更多新聞，請瀏覽東方日報網頁： http://orientaldaily.on.cc/</p>'
            '<p>on.cc東網</p>')
    result, changed = clean(body, '東網 本地')
    assert changed and text_of(result) == '新聞內容。'
    middle = '<p>on.cc東網</p><p>新聞內容。</p>'
    assert clean(middle, '東網 國際') == (middle, False)


def test_hk01_end_marker_drops_the_promotions_after_it():
    body = ('<p>正文最後一句。</p><p>（全文完）👉follow 推廣</p><p>更多酒店推薦👇 甲｜乙</p>')
    result, changed = clean(body, 'HK01 深圳')
    assert changed and text_of(result) == '正文最後一句。'


def test_rthk_analytics_beacon_is_removed_but_photos_stay():
    body = ('<p>新聞。</p><img src="https://rthk.hk/photo.jpg">'
            '<img alt="DCSIMG" height="1" id="DCSIMG" src="http://sdc.rthk.hk/x/njs.gif?dcsuri=/nojavascript" width="1"/>')
    result, changed = clean(body, 'RTHK 本地')
    assert changed and 'photo.jpg' in result and 'sdc.rthk.hk' not in result


def test_weekendhk_trailing_faq_is_removed():
    body = ('<html><body><p>活動介紹。</p><figure><img src="https://example.com/p.jpg"/></figure>'
            '<p>\n</p><p>將來還有什麼演唱會值得留意？<i></i></p>'
            '<p>小編整合了<b><a href="https://www.weekendhk.com/entertainment/x/">演唱會一覽</a></b>。</p>'
            '<p>香港有甚麼週末好去處推介？<i></i></p>'
            '<p>一家大細的<b><a href="https://www.weekendhk.com/1217277/?utm_source=faq&amp;utm_medium=organic">'
            '親子好去處</a></b>…..</p></body></html>')
    result, changed = clean(body, 'WeekendHK')
    assert changed and '活動介紹' in result and 'p.jpg' in result
    assert '？' not in text_of(result) and 'utm_source=faq' not in result


def test_gotrip_faq_pairs_go_but_credits_after_them_stay():
    body = ('<p>正文。</p><p>\n<p>還有什麼演唱會消息？<i></i></p>'
            '<p>即睇：<b><a href="https://www.gotrip.hk/x/?utm_source=faq&amp;utm_medium=organic">時間表</a></b></p>'
            '<p>除了演唱會，還有什麼消閒娛樂活動？<i></i></p><p>可以去<a href="https://www.gotrip.hk/y/">室內好去處</a>。</p>'
            '</p><p></p><p><i></i>圖片來源：TVB資料或影片來源：<a href="https://www.weekendhk.com/1">原文刊於新假期</a></p>')
    result, changed = clean(body, 'GoTrip')
    assert changed and '正文' in result and '圖片來源' in result and '原文刊於新假期' in result
    assert '還有什麼' not in result and 'utm_source=faq' not in result


def test_weekendhk_question_inside_the_article_is_kept():
    body = ('<p>你知道點去嗎？<i></i></p><figure><img src="https://example.com/p.jpg"/></figure>'
            '<p>答案喺度。<a href="https://www.weekendhk.com/1/?utm_source=faq">連結</a></p>')
    assert clean(body, 'WeekendHK') == (body, False)


def test_finalize_rebinds_the_hash_after_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    body = '<p>發佈時間：19:00 2026-12-10 HKT</p><p>正文內容足夠長，可以作為測試用嘅一段文字。</p>'
    article = {'id': 'stamp', 'source': '星島頭條', 'url': 'https://www.stheadline.com/x/1/y',
               'title': 't', 'content': body, 'content_hash': hashlib.sha256(body.encode()).hexdigest(),
               'content_quality': {'fallback': 'none'}}
    flags = build._finalize_article_body(article)
    assert flags.get('cleaned') and '發佈時間' not in article['content']
    assert article['content_hash'] == hashlib.sha256(article['content'].encode()).hexdigest()
    assert article['content_quality']['fallback'] == 'none'
    cleaned = article['content']
    build._finalize_article_body(article)
    assert article['content'] == cleaned


def test_future_dated_feed_rows_are_excluded_and_accounted():
    feed = {'name': 'Test', 'url': 'https://example.com/feed'}
    fetch._intake(feed)['items'].clear()
    now = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    rows = [{'url': 'https://example.com/ok', 'date': (now - timedelta(hours=1)).isoformat()},
            {'url': 'https://example.com/soon', 'date': (now + timedelta(minutes=4)).isoformat()},
            {'url': 'https://example.com/future', 'date': '2027-03-10T10:00:44+00:00'}]
    fetch._bounded_rows(rows, feed)
    kept = fetch._exclude_future_rows(rows, feed, now=now)
    assert [r['url'].rsplit('/', 1)[-1] for r in kept] == ['ok', 'soon']
    statuses = {item['status'] for item in fetch._intake(feed)['items']}
    assert statuses == {'accepted', 'excluded'} and len(fetch._intake(feed)['items']) == 3


def test_future_dated_rows_are_not_carried_forward(tmp_path, monkeypatch):
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    future = {'id': 'f', 'source': 'S', 'url': 'https://example.com/f', 'title': 't',
              'date': (datetime.now(timezone.utc) + timedelta(days=80)).isoformat()}
    recent = dict(future, id='r', url='https://example.com/r',
                  date=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat())
    merged = build._merge_missing_sources([], [future, recent], {})
    assert [a['id'] for a in merged] == ['r']


def test_faq_removal_keeps_a_credit_right_after_the_last_answer():
    body = ('<p>正文。</p><p>還有什麼演唱會消息？<i></i></p>'
            '<p>即睇：<a href="https://www.gotrip.hk/x/?utm_source=faq">時間表</a></p>'
            '<p>圖片來源：官方圖片</p>')
    result, changed = clean(body, 'GoTrip')
    assert changed and '圖片來源：官方圖片' in result and 'utm_source=faq' not in result


CNBETA_WIDGETS = ('<h2>最新資訊</h2><h2>編輯精選</h2><p></p><p></p><h3>熱門評論</h3><h3>相關文章</h3>'
                  '<p></p><h3>Top 10</h3><ul><li></li><li>完全無關嘅熱門標題一</li><li>無關標題二</li></ul><p></p>')


def test_cnbeta_sidebar_widgets_captured_instead_of_the_article_are_removed():
    # 8d08372eeacc (2026-12-12): lead paragraph, then the page's sidebar.
    body = f'<html><body><p>比爾·蓋茨批評特朗普推動黃仁勳復職。</p>{CNBETA_WIDGETS}</body></html>'
    result, changed = clean(body, 'cnBeta')
    assert changed and text_of(result) == '比爾·蓋茨批評特朗普推動黃仁勳復職。'
    assert clean(body, 'Unwire') == (body, False)


def test_cnbeta_rule_needs_the_widget_sequence_not_one_heading():
    # An article may have its own 最新資訊 section; only the sidebar pair counts.
    body = '<p>導言。</p><h2>最新資訊</h2><p>文章自己嘅最新資訊段落。</p><h2>結語</h2><p>完。</p>'
    assert clean(body, 'cnBeta') == (body, False)


def test_cnbeta_widgets_are_recognised_before_the_hk_conversion():
    from src.boilerplate import has_cnbeta_widgets
    assert has_cnbeta_widgets('<p>导语。</p><h2>最新资讯</h2><h2>编辑精选</h2><h3>Top 10</h3>')
    assert has_cnbeta_widgets(f'<p>導言。</p>{CNBETA_WIDGETS}')
    assert not has_cnbeta_widgets('<p>导语。</p><h2>最新资讯</h2><p>正文。</p>')
    assert not has_cnbeta_widgets(None)


def _stored_cnbeta(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    body = f'<p>比爾·蓋茨批評特朗普推動黃仁勳復職。</p>{CNBETA_WIDGETS}'
    digest = hashlib.sha256(body.encode()).hexdigest()
    article = {'id': 'cnb', 'source': 'cnBeta', 'url': 'https://www.cnbeta.com.tw/articles/tech/1590418.htm',
               'title': '比爾·蓋茨批評特朗普', 'content': body, 'content_hash': digest, 'body_status': 'available',
               'content_quality': {'fallback': 'none', 'origin': 'article-html', 'completeness': 'extracted'}}
    (tmp_path / 'cnb.json').write_text(json.dumps({'version': 1, 'content': body, 'content_hash': digest,
                                                   'quality': article['content_quality']}), encoding='utf-8')
    return article


def test_cleaned_cnbeta_sidebar_body_is_partial_and_queued_again(tmp_path, monkeypatch):
    # Codex review on #63: the surviving lead must not stay labelled full text.
    article = _stored_cnbeta(tmp_path, monkeypatch)
    build._finalize_article_body(article)
    assert text_of(article['content']) == '比爾·蓋茨批評特朗普推動黃仁勳復職。'
    quality = article['content_quality']
    assert quality['fallback'] == 'rss-page-widgets' and quality['completeness'] == 'unverified'
    assert article['body_status'] == 'partial' and build._needs_body(article)
    assert article['content_hash'] == hashlib.sha256(article['content'].encode()).hexdigest()
    again = dict(article)
    build._finalize_article_body(again)            # idempotent
    assert again['content'] == article['content'] and again['content_quality']['fallback'] == 'rss-page-widgets'


def test_stored_cnbeta_sidebar_body_is_never_restored_as_verified_full_text(tmp_path, monkeypatch):
    article = _stored_cnbeta(tmp_path, monkeypatch)
    previous = dict(article)
    assert build._verified_prior_body(dict(article, content=None), previous) is None


def test_cnbeta_loading_placeholder_between_the_widget_headings_still_matches():
    # The sidebar can render 「加载中...」 under a widget heading before the next one.
    body = '<p>导语。</p><h2>最新资讯</h2><p>加载中...</p><h2>编辑精选</h2><p>加载中...</p><h3>Top 10</h3>'
    result, changed = clean(body, 'cnBeta')
    assert changed and text_of(result) == '导语。'


def test_cnbeta_real_text_between_the_headings_is_kept():
    # Audit 2026-12-13: the match used to skip any paragraphs between the headings.
    body = ('<p>導言。</p><h2>最新資訊</h2><p>呢段係文章自己寫嘅最新資訊內容，明顯超過二十個字嘅正文段落。</p>'
            '<h2>編輯精選</h2><p>文章自己嘅編輯精選段落。</p>')
    assert clean(body, 'cnBeta') == (body, False)


def test_cleaned_cnbeta_body_with_nothing_left_is_failed_like_the_scraper(tmp_path, monkeypatch):
    # Audit 2026-12-13: a minimal (title/link only) result must not be labelled partial.
    import json
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path)
    body = CNBETA_WIDGETS
    digest = hashlib.sha256(body.encode()).hexdigest()
    article = {'id': 'cnb0', 'source': 'cnBeta', 'url': 'https://www.cnbeta.com.tw/articles/tech/1.htm',
               'title': '只有側欄', 'content': body, 'content_hash': digest, 'body_status': 'available',
               'content_quality': {'fallback': 'none', 'origin': 'article-html', 'completeness': 'extracted'}}
    build._finalize_article_body(article)
    assert '最新資訊' not in article['content'] and 'Top 10' not in article['content']
    assert article['content_quality']['fallback'] == 'minimal'
    assert article['body_status'] == 'failed' and build._needs_body(article)
