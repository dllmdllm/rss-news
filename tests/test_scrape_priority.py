"""Re-listed articles reuse verified bodies; new articles get the slots first."""
import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone

import pytest

import build
from src import scrape

NOW = datetime.now(timezone.utc)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def row(aid, hours_ago=1, **values):
    data = {'id': aid, 'source': 'Test source', 'title': f'Title {aid}',
            'url': f'https://example.com/{aid}', 'thumbnail': None,
            'date': (NOW - timedelta(hours=hours_ago)).isoformat(),
            'rss_content': f'<p>RSS summary {aid}.</p>'}
    data.update(values)
    return data


@pytest.fixture
def prior(tmp_path, monkeypatch):
    """Previous build with verified full bodies stored in sidecars."""
    monkeypatch.setattr(build, 'DATA_DIR', tmp_path)
    monkeypatch.setattr(build, 'CONTENT_DIR', tmp_path / 'content')
    build.CONTENT_DIR.mkdir()

    def make(aid, hours_ago, **values):
        body = f'<p>Verified complete body for {aid}, with enough words to count as text.</p>'
        quality = build.content_quality(body, source='Test source', fallback='none')
        (build.CONTENT_DIR / f'{aid}.json').write_text(json.dumps(
            {'version': build.CONTENT_SCHEMA_VERSION, 'content': body, 'quality': quality,
             'content_hash': digest(body), 'scraped_at': '2026-12-10T00:00:00+00:00'}), encoding='utf-8')
        return row(aid, hours_ago, content_hash=digest(body), content_quality=quality, **values)
    return make


def network(monkeypatch, fail=()):
    calls = []
    async def fetch(session, url):
        calls.append(url.rsplit('/', 1)[-1])
        if url.rsplit('/', 1)[-1] in fail:
            raise scrape.SourceHTTPError(404)
        return '<article><p>Fresh body.</p></article>'
    monkeypatch.setattr(scrape, '_fetch_html', fetch)
    monkeypatch.setattr(scrape, '_process_html_sync', lambda *a: ('<p>Fresh full body text from the source.</p>', None))
    return calls


def test_relisted_bodies_no_longer_starve_new_articles(prior, monkeypatch):
    # The previous build mislabelled three full bodies 'pending-budget'.
    old = [prior(f'old{i}', hours_ago=5 + i, body_status='pending-budget') for i in range(3)]
    fresh_feed = [row(f'old{i}', 5 + i) for i in range(3)] + [row('new', 0.5)]
    merged = build._merge_missing_sources(fresh_feed, old, {})
    assert build._hydrate_verified_bodies(merged, old) == 3
    monkeypatch.setattr(scrape, 'legacy_source_limit', lambda source: 1)
    calls = network(monkeypatch)
    result = asyncio.run(scrape.scrape_all(merged))
    assert calls == ['new']
    assert {a['id']: a['body_status'] for a in result} == {
        'old0': 'available', 'old1': 'available', 'old2': 'available', 'new': 'available'}
    assert all('_refresh_body' not in a for a in result)


def test_leftover_slots_refresh_newest_retained_bodies(prior, monkeypatch):
    old = [prior('older', 9), prior('newer', 2)]
    merged = build._merge_missing_sources([row('older', 9), row('newer', 2), row('new', 1)], old, {})
    build._hydrate_verified_bodies(merged, old)
    monkeypatch.setattr(scrape, 'legacy_source_limit', lambda source: 2)
    calls = network(monkeypatch)
    asyncio.run(scrape.scrape_all(merged))
    assert calls == ['new', 'newer']


def test_failed_refresh_keeps_verified_body_and_discloses_the_attempt(prior, monkeypatch):
    old = [prior('kept', 3)]
    merged = build._merge_missing_sources([row('kept', 3)], old, {})
    build._hydrate_verified_bodies(merged, old)
    stored = merged[0]['content']
    network(monkeypatch, fail={'kept'})
    result = asyncio.run(scrape.scrape_all(merged))
    build._retain_verified_content(result, old)
    assert result[0]['content'] == stored and result[0]['body_status'] == 'available'
    assert result[0]['content_retention']['latest_error'] == 'HTTP 404'


def test_budget_deferral_never_claims_a_failed_attempt(prior, monkeypatch):
    stale = {'scraped_at': '2026-12-09T00:00:00+00:00', 'latest_fallback': 'rss-budget', 'latest_error': None}
    old = [prior('quiet', 4, content_retention=stale)]
    retained = build._merge_missing_sources([], old, {})
    build._hydrate_verified_bodies(retained, old)
    assert 'content_retention' not in retained[0]
    # A row restored after a budget deferral is not a failure either.
    current = row('quiet', 4, content='<p>RSS</p>', content_quality={'fallback': 'rss-budget'},
                  body_status='pending-budget')
    build._retain_verified_content([current], old)
    assert current['body_status'] == 'available' and 'content_retention' not in current


def test_real_failure_notice_survives_until_the_next_attempt(prior):
    failure = {'scraped_at': '2026-12-09T00:00:00+00:00', 'latest_fallback': 'rss-blocked',
               'latest_error': 'HTTP 403'}
    old = [prior('denied', 4, content_retention=failure)]
    merged = build._merge_missing_sources([row('denied', 4)], old, {})
    build._hydrate_verified_bodies(merged, old)
    assert merged[0]['content_retention'] == failure


def test_cancelled_refresh_stays_available(prior, monkeypatch):
    old = [prior('slow', 2)]
    merged = build._merge_missing_sources([row('slow', 2)], old, {})
    build._hydrate_verified_bodies(merged, old)
    stored = merged[0]['content']
    async def hang(session, url):
        await asyncio.sleep(3600)
    monkeypatch.setattr(scrape, '_fetch_html', hang)
    real_wait_for = asyncio.wait_for
    async def quick(awaitable, timeout):
        return await real_wait_for(awaitable, timeout=0.05)
    monkeypatch.setattr(scrape.asyncio, 'wait_for', quick)
    result = asyncio.run(scrape.scrape_all(merged))
    assert result[0]['body_status'] == 'available' and result[0]['content'] == stored


@pytest.mark.parametrize('fallback,error,wordpress,sticky', [
    ('rss-blocked', 'HTTP 403', False, True),
    ('rss-http-error', 'HTTP 520', True, True),
    ('rss-http-error', 'HTTP 404', False, False),
])
def test_refused_pages_are_not_requested_again_every_build(prior, monkeypatch, fallback, error, wordpress, sticky):
    extra = {'collection_method': 'wordpress-public-posts'} if wordpress else {}
    old = [row('refused', 2, body_status='failed', scrape_error=error,
               content_quality={'fallback': fallback}, **extra)]
    fresh = [row('refused', 2, **extra)]
    merged = build._merge_missing_sources(fresh, old, {})
    assert build._carry_known_denials(merged, old) == (1 if sticky else 0)
    calls = network(monkeypatch)
    result = asyncio.run(scrape.scrape_all(merged))
    if sticky:
        assert calls == []
        assert result[0]['body_status'] == 'failed' and result[0]['scrape_error'] == error
        assert result[0]['content_quality']['fallback'] == fallback
        assert 'RSS summary refused.' in result[0]['content']
        if wordpress:
            assert result[0]['content_quality']['origin'] == 'wordpress-public-posts'
    else:
        assert calls == ['refused'] and result[0]['body_status'] == 'available'
