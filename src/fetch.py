import asyncio
import calendar
import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit
from src.public_http import public_connector, public_get, public_url, read_public_body
from src.article_urls import valid_article_url
from src.publisher_identity import memberships

import aiohttp
import feedparser
from src.rss_html import RSS_HTML_VERSION, first_rss_image, safe_http_url
from src.hk_text import from_simplified, to_hk
from bs4 import BeautifulSoup

from src.feeds import (
    ENGLISH_SOURCES,
    HTTP_HEADERS,
    MAX_ITEMS_PER_FEED,
    RSS_FEEDS,
    SIMPLIFIED_SOURCES,
)
from src.llm_client import LLM_API_KEY, LLM_MODEL, post_messages
from src.title_translation import bind_translation, reuse_translation, published_titles

ARTICLE_MAX_AGE_HOURS = 30

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

# Conditional-request cache: maps feed URL → {"etag": ..., "last_modified": ...}
# Saves bandwidth when the upstream feed has not changed (HTTP 304 path).
_FEED_CACHE_PATH = Path(__file__).parent.parent / "docs" / "data" / "feed_http_cache.json"
_pending_http_cache = None
_COLLECTION_STATE_MAX_BYTES = 8 * 1024 * 1024
_MAX_CONTINUATION_PAGE = 512
_YAHOO_HEADER_FIELD_BYTES = 64 * 1024


def _intake(feed):
    return feed.setdefault('_intake', {'version': 1, 'pages': [], 'items': [],
                                      'coverage': 'unknown', 'truncated': False})


def _item(feed, url, status, reason=''):
    ledger = _intake(feed)
    ledger['items'].append({'key': _make_id(str(url or len(ledger['items']))),
                            'status': status, 'reason': reason})


FUTURE_DATE_TOLERANCE = timedelta(minutes=5)


def _exclude_future_rows(rows, feed, now=None):
    """Drop rows dated in the future: they never age out of the 30h window.

    A 星島頭條 RSS item dated 2027-03-10 (its page said 2026-12-10) stayed in
    the data indefinitely while the site hid it (2026-12-11 review). Only the
    public WordPress fetcher had this bound before.
    """
    latest = (now or datetime.now(timezone.utc)) + FUTURE_DATE_TOLERANCE
    kept = []
    for row in rows:
        try:
            published = _as_utc(datetime.fromisoformat(str(row.get('date') or '').replace('Z', '+00:00')))
        except ValueError:
            kept.append(row)
            continue
        if published <= latest:
            kept.append(row)
            continue
        key = _make_id(str(row.get('url')))
        for item in _intake(feed)['items']:
            if item.get('key') == key and item.get('status') == 'accepted':
                item.update(status='excluded', reason='future-publication-date')
                break
        else:
            _item(feed, row.get('url'), 'excluded', 'future-publication-date')
        print(f"[fetch] {feed['name']}: skipped item dated in the future ({row.get('date')})")
    return kept


def _bounded_rows(rows, feed, discovered=None, *, limit=None):
    """Account for a finite, response-size-bounded index without an article cap.

    ``max_items`` is retained as a legacy paid-enrichment/page-size budget; it
    must not decide whether an otherwise eligible article exists in the feed.
    """
    ledger = _intake(feed)
    ledger['accounting'] = 'provided-response'
    unique, seen = [], set()
    for row in rows:
        key = row.get('id') or row.get('url')
        if key in seen:
            _item(feed, row.get('url'), 'excluded', 'duplicate-publisher-item')
            continue
        seen.add(key)
        unique.append(row)
        _item(feed, row.get('url'), 'accepted')
    if discovered is not None:
        for n in range(max(0, discovered - len(ledger['items']))):
            _item(feed, None, 'excluded', 'outside-window-or-invalid-metadata')
    ledger['truncated'] = False
    ledger['coverage'] = 'provided-index-only'
    return unique


def _load_collection_resume():
    """Reuse published progress only; an interrupted unpublished run advances none."""
    path = _FEED_CACHE_PATH.parent / 'articles.json'
    try:
        if path.stat().st_size > _COLLECTION_STATE_MAX_BYTES:
            return {}
        payload = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            return {}
        sources = payload.get('sources')
        return sources if isinstance(sources, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _resume_state(feed, kind):
    previous = feed.get('_resume')
    if not isinstance(previous, dict) or previous.get('version') != 1 or previous.get('kind') != kind:
        return {}
    try:
        raw_checked = previous.get('checked_at')
        if not isinstance(raw_checked, str):
            return {}
        checked = datetime.fromisoformat(raw_checked.replace('Z', '+00:00'))
        age = datetime.now(timezone.utc) - _as_utc(checked)
        if not timedelta(0) <= age <= timedelta(hours=ARTICLE_MAX_AGE_HOURS):
            return {}
    except (KeyError, TypeError, ValueError):
        return {}
    return previous


def _continuation_pages(feed):
    value = _resume_state(feed, 'page').get('next_page', 2)
    next_page = value if type(value) is int and 2 <= value <= _MAX_CONTINUATION_PAGE else 2
    # Refresh the newest page each cycle, then advance the older backlog.
    return [1, next_page] + ([next_page + 1] if next_page < _MAX_CONTINUATION_PAGE else [])


def _page_progress(feed, next_page, *, complete=False, reason=None):
    ledger = _intake(feed)
    bounded = type(next_page) is int and 2 <= next_page <= _MAX_CONTINUATION_PAGE
    ledger['resume'] = {'version': 1, 'kind': 'page', 'next_page': next_page if bounded and not complete else 2,
                        'checked_at': datetime.now(timezone.utc).isoformat()}
    ledger['continuation_pending'] = not complete
    ledger['pagination_complete'] = complete
    ledger['truncated'] = not complete
    ledger['coverage'] = 'provided-index-only' if complete else 'incomplete'
    ledger['completion_basis'] = reason if complete else None
    if not bounded and not complete:
        ledger['continuation_reset'] = 'page-safety-bound'


def _all_outside_window(values, cutoff, date_value):
    """An entire valid page can establish a boundary; one old/pinned item cannot."""
    if not values:
        return False
    try:
        dates = [date_value(row) for row in values]
        return all(value is not None and value < cutoff for value in dates)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False


def _materialized(feed, previous):
    if previous.get('materialized_empty'):
        return True
    try:
        rows = json.loads((_FEED_CACHE_PATH.parent / 'articles.json').read_text(encoding='utf-8'))['articles']
        rows = [row for row in rows if any(m['source'] == feed['name'] for m in memberships(row))]
        for row in rows:
            record = json.loads((_FEED_CACHE_PATH.parent / 'content' / (row['id'] + '.json')).read_text(encoding='utf-8'))
            if (record.get('version') != 1 or not isinstance(record.get('content'), str) or not record['content'].strip()
                    or record.get('content_hash') != hashlib.sha256(record['content'].encode()).hexdigest()
                    or row.get('content_hash') != record.get('content_hash')):
                return False
        known = {url for row in rows
                 for url in [row.get('url'), *(row.get('url_aliases') or [])]}
        expected = previous.get('materialized_urls')
        return bool(known) and (expected is None or set(expected).issubset(known))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def commit_feed_http_cache(articles, *, data_dir=None):
    """Commit proposed validators only after metadata and bodies materialize."""
    global _pending_http_cache
    if _pending_http_cache is None:
        return
    if data_dir is not None and Path(data_dir).resolve() != _FEED_CACHE_PATH.parent.resolve():
        return
    urls = {url for row in articles for url in [row.get('url'), *(row.get('url_aliases') or [])]}
    committed = {}
    for url, entry in _pending_http_cache.items():
        expected = entry.get('materialized_urls') or []
        if set(expected).issubset(urls):
            committed[url] = entry
    _save_feed_http_cache(committed)
    _pending_http_cache = None


def _parse_title_translations(raw: str, expected: int) -> list[str] | None:
    text = re.sub(r"^\s*```(?:json)?\s*", "", raw.strip())
    text = re.sub(r"\s*```\s*$", "", text)
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except Exception:
        return None
    if not isinstance(data, list) or len(data) != expected:
        return None
    return [to_hk(str(item).strip()) for item in data]


_TITLE_SYSTEM = 'You are a concise news title translator. Output valid JSON only.'
_TITLE_PREFIX = (
    "Translate the following news titles into Hong Kong Traditional Chinese.\n"
    "Use Hong Kong conventions, not Taiwan or mainland ones. For a person, "
    "place or work whose Hong Kong Chinese name you are not confident about, "
    "keep the original English name rather than inventing a transliteration.\n"
    "Return only a JSON array of strings, same order and same length. "
    "Do not add explanations.\n\n"
)
TITLE_TRANSLATION_VERSION = 'title1-' + hashlib.sha256(
    (_TITLE_SYSTEM + _TITLE_PREFIX + LLM_MODEL + 'to_hk-v1').encode('utf-8')).hexdigest()[:16]


async def _translate_titles_llm(
    session: aiohttp.ClientSession,
    titles: list[str],
) -> list[str]:
    if not titles or not LLM_API_KEY:
        return titles

    numbered = "\n".join(f"{i + 1}. {title}" for i, title in enumerate(titles))
    # 人名規則（2026-07-30，加 HuffPost 娛樂之後）：M3 譯西方藝人名大概 7/8
    # 啱香港譯法，但會飄去台灣譯法（Scorsese → 史柯西斯，香港係史高西斯）。
    # 亂譯一個冇人用嘅名比保留英文差——香港娛樂版本身好多時就係直接寫英文。
    # ⚠️ 實測加咗呢兩句之後 M3 **冇**因此保留英文（佢對啲名太有信心，
    # 「唔肯定」條分支根本冇觸發）：同一次測試 Scorsese 好咗、DiCaprio 差咗，
    # 係 noise 唔係 fix。留住係因為「用香港唔用台灣／大陸」本身資訊量多咗，
    # 但唔好當個問題解決咗。「咸 → 鹹」嗰個係另一件事，由 hk_text.to_hk() 修。
    user_text = _TITLE_PREFIX + numbered
    try:
        # Translation is a simple structured-output task — M3 thinking adds
        # latency with no quality benefit. Disabling it brings M3 back to
        # M2.7 speed (~5-10s) so the 30s timeout is safe again.
        raw, err, _status = await post_messages(
            session,
            system=_TITLE_SYSTEM,
            user_text=user_text,
            max_tokens=max(1200, len(titles) * 200),
            timeout=30,
            thinking={"type": "disabled"},
        )
    except Exception as exc:
        print(f"[WARN] AI title translation failed: {exc!r}")
        return titles

    if err:
        print(f"[WARN] AI title translation error: {err!r}")
        return titles
    translated = _parse_title_translations(raw, len(titles)) if raw else None
    if not translated:
        print(f"[WARN] title translation parse failed ({len(titles)} titles); "
              f"raw head: {raw[:120]!r}")
        return titles
    return translated


def _load_feed_http_cache() -> dict:
    if _FEED_CACHE_PATH.exists():
        try:
            return json.loads(_FEED_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_feed_http_cache(cache: dict):
    _FEED_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _FEED_CACHE_PATH.with_suffix(_FEED_CACHE_PATH.suffix + ".tmp")
    tmp.write_text(
        json.dumps(cache, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(tmp, _FEED_CACHE_PATH)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date(entry) -> datetime:
    # Prefer feedparser's already-normalised struct_time — it handles both
    # RFC 2822 (<pubDate>) and ISO 8601 (<updated> in Atom / HKEPC) feeds.
    # parsedate_to_datetime only understands RFC 2822, so feeds like HKEPC
    # that ship ISO dates used to fall through to datetime.min and get
    # filtered out by the cutoff.
    for attr in ("published_parsed", "updated_parsed"):
        val = getattr(entry, attr, None)
        if val:
            try:
                return datetime.fromtimestamp(calendar.timegm(val), tz=timezone.utc)
            except Exception:
                pass
    for attr in ("published", "updated"):
        val = getattr(entry, attr, None)
        if val:
            dt: datetime | None = None
            try:
                dt = parsedate_to_datetime(val)
            except Exception:
                # Some feeds ship ISO-8601 strings in `published`/`updated`.
                # Keep this fallback so we do not drop those entries when
                # feedparser fails to populate *_parsed.
                try:
                    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                except Exception:
                    dt = None
            if dt is None:
                continue
            return _as_utc(dt)
    return datetime.min.replace(tzinfo=timezone.utc)


def _make_id(url: str) -> str:
    return hashlib.md5(url.encode()).hexdigest()[:12]


def _clean_url(url: str) -> str:
    """Trim garbage past the first unsafe char. Some feeds (e.g. 明報 娛樂)
    concatenate `<link>` with `" target="blank"` into the URL, breaking
    every downstream parser. First whitespace/quote/angle-bracket wins."""
    if not url or re.search(r'[\x00-\x1f\x7f]', url):
        return ""
    candidate = re.split(r'[\s"<>]', url, maxsplit=1)[0].strip()
    return candidate if valid_article_url(candidate) else ''


def _map_category_for_url(article_url: str, feed_info: dict) -> str:
    decoded = unquote(article_url or "")
    for pattern, cat in (feed_info.get("url_category") or {}).items():
        if pattern in decoded:
            return cat
    return feed_info["category"]


def _rss_thumbnail(entry, base_url: str = "") -> str | None:
    """Use validated RSS media fields, then images supplied in RSS HTML."""
    base_url = base_url or entry.get("link", "")
    candidates = [m.get("url") for m in (entry.get("media_thumbnail") or [])]
    candidates += [m.get("url") for m in (entry.get("media_content") or [])
                   if m.get("type", "").startswith("image/") or any(ext in str(m.get("url", "")).lower() for ext in (".jpg", ".jpeg", ".png", ".webp", ".gif"))]
    candidates += [m.get("href") or m.get("url") for m in (entry.get("enclosures") or []) if m.get("type", "").startswith("image/")]
    for candidate in candidates:
        url = safe_http_url(candidate, base_url)
        if url:
            return url
    fragments = [c.get("value") for c in (entry.get("content") or [])] + [entry.get("summary")]
    for fragment in fragments:
        image = first_rss_image(fragment or "", base_url)
        if image:
            return image
    return None


def _parse_oncc_datetime(url: str) -> datetime:
    match = re.search(r"/(\d{8})/bkn-(\d{14})", url)
    if not match:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.strptime(match.group(2), "%Y%m%d%H%M%S")
        return dt.replace(tzinfo=timezone(timedelta(hours=8))).astimezone(timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def _parse_am730_date(raw: str) -> datetime:
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        return _as_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def _am730_find_text(node: ET.Element, path: str) -> str:
    found = node.find(path)
    return (found.text or "").strip() if found is not None and found.text else ""


def _parse_am730_sitemap(xml_text: str, feed_info: dict, cutoff: datetime) -> list[dict]:
    try:
        root = ET.fromstring(xml_text or "")
    except ET.ParseError:
        return []

    articles: list[dict] = []
    seen: set[str] = set()

    for url_node in root.findall(".//{*}url"):
        article_url = _clean_url(_am730_find_text(url_node, "{*}loc"))
        if not article_url or article_url in seen:
            continue
        pub_raw = _am730_find_text(url_node, ".//{*}publication_date")
        title = _am730_find_text(url_node, ".//{*}title")
        if not pub_raw or not title:
            continue

        date = _parse_am730_date(pub_raw)
        if date < cutoff:
            continue

        thumbnail = _clean_url(_am730_find_text(url_node, ".//{*}image/{*}loc")) or None
        seen.add(article_url)
        articles.append({
            "id": _make_id(article_url),
            "title": title,
            "url": article_url,
            "date": date.isoformat(),
            "source": feed_info["name"],
            "category": _map_category_for_url(article_url, feed_info),
            "content": None,
            "thumbnail": thumbnail,
            "rss_content": None,
        })
    articles.sort(key=lambda a: a["date"], reverse=True)
    return _bounded_rows(articles, feed_info, len(root.findall('.//{*}url')))


_YAHOO_ARTICLE_RE = re.compile(r"-\d{6,}\.html(?:$|\?)")
_YAHOO_BASE = "https://hk.news.yahoo.com"


def _yahoo_listing_urls(html: str, limit: int | None) -> list[str]:
    """Article links off a Yahoo HK section page, de-duplicated, page order
    preserved (newest first). The listing markup carries no dates, so the
    caller has to open each page to find out how fresh it is."""
    soup = BeautifulSoup(html or "", "html.parser")
    urls: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].split("#", 1)[0]
        if not _YAHOO_ARTICLE_RE.search(href):
            continue
        full = urljoin(_YAHOO_BASE + '/', href)
        if urlsplit(full).hostname not in {'hk.news.yahoo.com', 'hk.finance.yahoo.com'} or not valid_article_url(full):
            continue
        if full in seen:
            continue
        seen.add(full)
        urls.append(full)
        if limit is not None and len(urls) >= limit:
            break
    return urls


def _parse_yahoo_article(html: str, url: str, cutoff: datetime, feed_info: dict) -> dict | None:
    soup = BeautifulSoup(html or "", "html.parser")

    node = soup.select_one("time[datetime]")
    raw = (node.get("datetime") or "").strip() if node else ""
    if not raw:
        return None
    try:
        date = _as_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except Exception:
        return None
    if date < cutoff:
        return None

    h1 = soup.select_one("h1")
    title = h1.get_text(" ", strip=True) if h1 else ""
    if not title:
        og = soup.select_one('meta[property="og:title"]')
        title = (og.get("content") or "").strip() if og else ""
    if not title:
        return None

    og_img = soup.select_one('meta[property="og:image"]')
    thumbnail = (og_img.get("content") or "").strip() if og_img else ""

    return {
        "id":          _make_id(url),
        "title":       title,
        "url":         url,
        "date":        date.isoformat(),
        "source":      feed_info["name"],
        "category":    feed_info["category"],
        "content":     None,
        "thumbnail":   thumbnail or None,
        "rss_content": None,
    }


async def _fetch_yahoo_tech(
    session:   aiohttp.ClientSession,
    feed_info: dict,
    cutoff:    datetime,
) -> tuple[list, str | None, bool]:
    """Yahoo HK section pages are server-rendered but their advertised RSS
    (/rss) ships an empty channel — 767 bytes, zero <item> (probed
    2026-07-25) — so scrape the listing and open each article for its
    <time datetime>. Replaces Engadget 中文, whose domain stopped
    resolving entirely; Yahoo HK absorbed that publisher's Chinese tech
    coverage.
    """
    failed_requests = {}
    denied_hosts = set()
    async def _get(url: str, *, referer: str | None = None) -> str | None:
        if urlsplit(url).hostname in denied_hosts:
            failed_requests[url] = 'source-access-denied'
            return None
        if referer:
            _intake(feed_info)['pages'].append(url)
        try:
            headers = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
            if referer:
                headers["Referer"] = referer
            async with public_get(session,
                url,
                timeout=aiohttp.ClientTimeout(total=20),
                headers=headers,
                # Yahoo Finance currently serves a 21.5KB header field. Keep
                # a finite parser bound; DNS/TLS/redirect/body guards remain.
                **({'max_field_size': _YAHOO_HEADER_FIELD_BYTES}
                   if urlsplit(url).hostname in {'hk.news.yahoo.com', 'hk.finance.yahoo.com'} else {}),
            ) as resp:
                if resp.status >= 400:
                    failed_requests[url] = f'HTTP {resp.status}'
                    if resp.status in {401, 403, 406, 429, 451}:
                        denied_hosts.add(urlsplit(url).hostname)
                    return None
                raw = await read_public_body(resp)
                return raw.decode(resp.charset or "utf-8", errors="replace")
        except Exception as exc:
            failed_requests[url] = type(exc).__name__
            return None

    listing = await _get(feed_info["url"])
    if not listing:
        return [], "listing fetch failed", False

    # This is a request/parse budget, never an eligible-article count. Rotate
    # beyond the newest ten listed URLs so a busy index cannot starve its tail.
    legacy_request_limit = max(1, int(feed_info.get('max_items', MAX_ITEMS_PER_FEED)) * 2)
    request_limit = max(1, min(legacy_request_limit,
                             int(feed_info.get('metadata_request_budget', legacy_request_limit))))
    candidates = _yahoo_listing_urls(listing, None)
    if not candidates:
        return [], "no article links on listing page", False

    articles: list = []
    feed_info['_partial_batch'] = articles
    ledger = _intake(feed_info)
    ledger['accounting'] = 'bounded-listed-candidates'
    ledger['coverage'] = 'incomplete'
    ledger['pages'].append(feed_info['url'])
    ledger['article_request_limit'] = request_limit
    head_count = min(10, request_limit // 2, len(candidates))
    head, tail = candidates[:head_count], candidates[head_count:]
    offset = _resume_state(feed_info, 'listing-offset').get('offset', 0)
    if type(offset) is not int or not 0 <= offset < len(tail):
        offset = 0
    remaining = max(0, request_limit - len(head))
    selected_tail = (tail[offset:] + tail[:offset])[:remaining]
    selected = head + selected_tail
    failures = []
    visited = set()
    try:
        for i in range(0, len(selected), 10):
            batch = selected[i:i + 10]
            pages = await asyncio.gather(*[
                _get(u, referer=feed_info["url"]) for u in batch
            ])
            for url, html in zip(batch, pages):
                visited.add(url)
                if not html:
                    _item(feed_info, url, 'pending', 'article-fetch-failed')
                    failures.append(_make_id(url))
                    continue
                article = _parse_yahoo_article(html, _clean_url(url), cutoff, feed_info)
                if not article:
                    _item(feed_info, url, 'excluded', 'expired-or-invalid-metadata')
                    continue
                articles.append(article)
                _item(feed_info, url, 'accepted')
    finally:
        # The75s outer deadline must retain completed batches and leave the
        # cancelled batch pending rather than silently skipping its URLs.
        for url in candidates:
            if url not in visited:
                _item(feed_info, url, 'pending', 'request-budget')
        consumed_tail = sum(url in visited for url in selected_tail)
        ledger['request_failures'] = [{'key': _make_id(url), 'reason': reason}
                                      for url, reason in failed_requests.items()]
        ledger['resume'] = {'version': 1, 'kind': 'listing-offset',
                            'offset': (offset + consumed_tail) % len(tail) if tail else 0,
                            'checked_at': datetime.now(timezone.utc).isoformat()}
        ledger['continuation_pending'] = len(visited) < len(candidates) or bool(failures)
        ledger['truncated'] = len(visited) < len(candidates)
    # A section listing cannot prove all publisher news was present, even
    # when every listed metadata request completed.
    return articles, f'{len(failures)} article metadata requests failed' if failures else None, False


def _oncc_link_title(anchor) -> str:
    text = anchor.get_text(" ", strip=True)
    if text:
        return text
    img = anchor.find("img")
    if img:
        return (img.get("alt") or img.get("title") or "").strip()
    return ""


def _oncc_link_thumbnail(anchor, base_url: str) -> str | None:
    img = anchor.find("img")
    if not img:
        return None
    src = (
        img.get("src")
        or img.get("data-src")
        or img.get("data-original")
        or img.get("data-lazy-src")
        or ""
    ).strip()
    return urljoin(base_url, src) if src else None


def _parse_oncc_index(html: str, feed_info: dict, cutoff: datetime) -> list[dict]:
    """Extract on.cc BKN links from a channel index page.

    on.cc index pages are not RSS feeds, but article URLs carry a stable
    timestamp (`bkn-YYYYMMDDHHMMSS...`) that is enough for our freshness
    cutoff. Keep this parser deliberately broad because the page markup shifts
    often while the URL shape stays stable.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    base_url = feed_info["url"]
    section = feed_info.get("oncc_section") or ""
    articles: list[dict] = []
    seen: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        article_url = _clean_url(urljoin(base_url, anchor.get("href", "")))
        if "hk.on.cc/hk/bkn/cnt/" not in article_url:
            continue
        if section and f"/cnt/{section}/" not in article_url:
            _item(feed_info, article_url, 'excluded', 'out-of-scope-category')
            continue
        if article_url in seen:
            _item(feed_info, article_url, 'excluded', 'duplicate-publisher-item')
            continue

        date = _parse_oncc_datetime(article_url)
        if date < cutoff:
            _item(feed_info, article_url, 'excluded', 'expired-or-invalid-date')
            continue

        title = _oncc_link_title(anchor)
        if not title:
            _item(feed_info, article_url, 'excluded', 'invalid-title')
            continue

        seen.add(article_url)
        articles.append({
            "id":          _make_id(article_url),
            "title":       title,
            "url":         article_url,
            "date":        date.isoformat(),
            "source":      feed_info["name"],
            "category":    feed_info["category"],
            "content":     None,
            "thumbnail":   _oncc_link_thumbnail(anchor, base_url),
            "rss_content": None,
        })
    return _bounded_rows(articles, feed_info)


async def _read_feed(
    session: aiohttp.ClientSession,
    url: str,
    cond_headers: dict,
    *,
    ssl=True,
    request_timeout=15,
) -> tuple[int, bytes, dict]:
    async with public_get(session,
        url,
        timeout=aiohttp.ClientTimeout(total=request_timeout),
        headers=cond_headers or None,
        ssl=ssl,
    ) as resp:
        raw = await read_public_body(resp)
        return resp.status, raw, dict(resp.headers)


async def _read_feed_with_tls_fallback(
    session: aiohttp.ClientSession,
    url: str,
    cond_headers: dict,
    *, request_timeout=15,
) -> tuple[int, bytes, dict]:
    # Never downgrade certificate validation: caller records the failure and
    # the build retains last-good source articles.
    return await _read_feed(session, url, cond_headers, request_timeout=request_timeout)


async def _fetch_hk01(
    session:   aiohttp.ClientSession,
    feed_info: dict,
    cutoff:    datetime,
) -> tuple[list, str | None, bool]:
    """HK01 has no RSS. Hit the same JSON endpoint the site itself uses
    (`/v2/feed/{category|zone}/{id}`) and adapt the payload to our article
    shape. The API ignores conditional-request headers, so not_modified
    is always False here."""
    articles: list = []
    url = feed_info["url"]
    try:
        async with public_get(session,
            url,
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"Accept": "application/json"},
        ) as resp:
            if resp.status >= 400:
                return articles, f"HTTP {resp.status}", False
            data = json.loads(await read_public_body(resp))
    except Exception as exc:
        print(f"[WARN] fetch {feed_info['name']}: {exc!r}")
        return articles, repr(exc), False

    if not isinstance(data, dict) or not isinstance(data.get('items'), list):
        return [], 'invalid HK01 feed schema', False
    # Sponsored/video cards and malformed records are excluded independently;
    # one malformed item never discards the rest of this finite public index.
    for item in data.get("items") or []:
        try:
            if item.get("type") != 1:
                continue  # skip sponsored cards / videos
            d = item.get("data") or {}
            article_url = _clean_url(d.get("publishUrl") or "")
            if not article_url:
                continue
            ts = d.get("publishTime")
            if not ts:
                continue
            try:
                date = datetime.fromtimestamp(int(ts), timezone.utc)
            except Exception:
                continue
            if date < cutoff:
                continue

            thumbnail = (d.get("mainImage") or {}).get("cdnUrl") \
                or (d.get("originalImage") or {}).get("cdnUrl") \
                or None
            description = (d.get("description") or "").strip() or None

            articles.append({
                "id":          _make_id(article_url),
                "title":       d.get("title", "(no title)"),
                "url":         article_url,
                "date":        date.isoformat(),
                "source":      feed_info["name"],
                "category":    _map_category_for_url(article_url, feed_info),
                "content":     None,
                "thumbnail":   thumbnail,
                "rss_content": description,
            })
        except Exception as exc:
            print(f"[WARN] fetch {feed_info['name']}: skipping malformed item: {exc!r}")
            continue
    return _bounded_rows(articles, feed_info, len(data['items'])), None, False


async def _fetch_am730(
    session: aiohttp.ClientSession,
    feed_info: dict,
    cutoff: datetime,
) -> tuple[list, str | None, bool]:
    """am730 publishes a Google News-style sitemap with title/date/image."""
    try:
        async with public_get(session,
            feed_info["url"],
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"Accept": "application/xml,text/xml,*/*;q=0.8"},
        ) as resp:
            if resp.status >= 400:
                return [], f"HTTP {resp.status}", False
            raw = await read_public_body(resp)
            charset = resp.charset or "utf-8"
    except Exception as exc:
        print(f"[WARN] fetch {feed_info['name']}: {exc!r}")
        return [], repr(exc), False

    xml_text = raw.decode(charset, errors="replace")
    try:
        if ET.fromstring(xml_text).tag.rsplit('}', 1)[-1] != 'urlset':
            raise ValueError('expected urlset')
    except (ET.ParseError, ValueError):
        return [], 'invalid am730 sitemap schema', False
    articles = _parse_am730_sitemap(xml_text, feed_info, cutoff)
    return articles, None, False


def _parse_tvb_sitemap(xml_text: str, feed_info: dict, cutoff: datetime) -> list[dict]:
    try:
        root = ET.fromstring(xml_text or "")
    except ET.ParseError:
        return []

    SM    = "http://www.sitemaps.org/schemas/sitemap/0.9"
    NEWS  = "http://www.google.com/schemas/sitemap-news/0.9"
    IMAGE = "http://www.google.com/schemas/sitemap-image/1.1"

    articles: list[dict] = []
    seen: set[str] = set()

    for url_node in root.findall(f"{{{SM}}}url"):
        article_url = _clean_url((url_node.findtext(f"{{{SM}}}loc") or "").strip())
        if not article_url or article_url in seen:
            continue
        if "/tc/" not in article_url:  # skip English and other locales
            continue

        date_raw = (url_node.findtext(f".//{{{NEWS}}}publication_date") or "").strip()
        if not date_raw:
            continue
        try:
            date = _as_utc(datetime.fromisoformat(date_raw.replace("Z", "+00:00")))
        except Exception:
            continue
        if date < cutoff:
            continue

        title = (url_node.findtext(f".//{{{NEWS}}}title") or "").strip()
        if not title or not _CJK_RE.search(title):
            continue

        thumbnail = _clean_url((url_node.findtext(f".//{{{IMAGE}}}loc") or "").strip()) or None

        seen.add(article_url)
        articles.append({
            "id":          _make_id(article_url),
            "title":       title,
            "url":         article_url,
            "date":        date.isoformat(),
            "source":      feed_info["name"],
            "category":    feed_info["category"],
            "content":     None,
            "thumbnail":   thumbnail,
            "rss_content": None,
        })

    articles.sort(key=lambda a: a["date"], reverse=True)
    return _bounded_rows(articles, feed_info, len(root.findall(f'{{{SM}}}url')))


async def _fetch_tvb(
    session:   aiohttp.ClientSession,
    feed_info: dict,
    cutoff:    datetime,
) -> tuple[list, str | None, bool]:
    """TVB News sitemap (Google News format) with title/date/image per entry."""
    try:
        async with public_get(session,
            feed_info["url"],
            timeout=aiohttp.ClientTimeout(total=25),
            headers={"Accept": "application/xml,text/xml,*/*;q=0.8"},
        ) as resp:
            if resp.status >= 400:
                return [], f"HTTP {resp.status}", False
            raw = await read_public_body(resp)
            charset = resp.charset or "utf-8"
    except Exception as exc:
        print(f"[WARN] fetch {feed_info['name']}: {exc!r}")
        return [], repr(exc), False

    xml_text = raw.decode(charset, errors="replace")
    try:
        root = ET.fromstring(xml_text)
        if root.tag != '{http://www.sitemaps.org/schemas/sitemap/0.9}urlset':
            raise ValueError('expected sitemap urlset')
    except (ET.ParseError, ValueError):
        return [], 'invalid TVB sitemap schema', False
    articles = _parse_tvb_sitemap(xml_text, feed_info, cutoff)
    return articles, None, False


_NOWTV_CATEGORY_SLUG: dict[str, str] = {
    "119": "local",
    "120": "international",  # 唔係 "world" — 個 slug 錯咗令 Now 國際全部 20 篇
                              # 都 scrape 到空頁（HTTP 200 但 0 bytes），已 probe 確認
    "122": "china",
}


def _parse_nowtv_items(items, feed_info, cutoff):
    articles: list[dict] = []

    for item in items:
        try:
            news_id = str(item.get("newsId") or "").strip()
            title   = (item.get("title") or "").strip()
            if not news_id or not title:
                continue
            try:
                date = datetime.fromtimestamp(int(item["publishDate"]) / 1000, timezone.utc)
            except Exception:
                continue
            if date < cutoff:
                continue

            cat_id   = str(item.get("category") or "119")
            slug     = _NOWTV_CATEGORY_SLUG.get(cat_id, "local")
            article_url = f"https://news.now.com/home/{slug}/player?newsId={news_id}"

            image_list = item.get("imageList") or []
            thumbnail  = None
            if image_list:
                first     = image_list[0]
                thumbnail = (first.get("imageUrl") or first.get("image2Url") or "").strip() or None

            articles.append({
                "id":          _make_id(article_url),
                "title":       title,
                "url":         article_url,
                "date":        date.isoformat(),
                "source":      feed_info["name"],
                "category":    feed_info["category"],
                "content":     None,
                "thumbnail":   thumbnail,
                "rss_content": None,
            })
        except Exception as exc:
            # 一個格式怪嘅 item（例如 imageList 入面唔係 dict）之前會令
            # 成個 function 冇 return，連之前已經 append 好嘅 article 都
            # 一齊丟失（2026-07-21 audit finding）——而家淨係 skip 呢個 item。
            print(f"[WARN] fetch {feed_info['name']}: skipping malformed item: {exc!r}")
            continue
    return articles


async def _fetch_nowtv(session, feed_info, cutoff):
    """Refresh the head and resume the index within three requests/75 seconds."""
    articles, seen, discovered = [], set(), 0
    feed_info['_partial_batch'] = articles
    ledger = _intake(feed_info)
    endpoint = public_url(feed_info['url'])
    page_key = 'pageNo' if 'pageNo' in endpoint.query or 'page' not in endpoint.query else 'page'
    pages = _continuation_pages(feed_info)
    next_page = pages[1]
    error = None
    complete, basis = False, None
    for page in pages:
        url = str(endpoint.update_query({page_key: str(page)}))
        ledger['pages'].append(url)
        try:
            async with public_get(session, url, headers={'Accept': 'application/json'},
                                  timeout=aiohttp.ClientTimeout(total=15)) as response:
                if response.status >= 400:
                    error = f'HTTP {response.status} (page {page})'
                    break
                data = json.loads(await read_public_body(response))
            if not isinstance(data, list):
                error = f'invalid Now list schema (page {page})'
                break
        except Exception as exc:
            error = f'{type(exc).__name__} (page {page})'
            break
        discovered += len(data)
        ledger['raw_discovered'] = discovered
        parsed = _parse_nowtv_items(data, feed_info, cutoff)
        added = 0
        for row in parsed:
            if row['id'] not in seen:
                seen.add(row['id'])
                articles.append(row)
                added += 1
            else:
                _item(feed_info, row['url'], 'excluded', 'duplicate-publisher-item')
        if not data:
            complete, basis = True, 'empty-official-page'
            break
        if page > 1 and _all_outside_window(data, cutoff, lambda row: datetime.fromtimestamp(int(row['publishDate']) / 1000, timezone.utc)):
            complete, basis = True, 'whole-page-outside-window'
            break
        if page > 1 and parsed and not added:
            # An ignored page parameter/repeated API page is not progress.
            ledger['continuation_blocked'] = 'repeated-page'
            next_page = page
            break
        if page > 1:
            next_page = page + 1
    result = _bounded_rows(articles, feed_info, discovered)
    _page_progress(feed_info, next_page, complete=complete and not error, reason=basis)
    return result, error, False


# on.cc 部分 section（娛樂）嘅 index 頁係純 client-side render——HTML 得 12KB
# 淨係 nav link，文章列表由佢哋自己嘅 dailyList JSON feed 載入（見
# oncc-common.js 嘅 $FeedLoader：/hk/bkn/js/{date}/{section}_dailyList.js）。
# 呢啲 section 直接讀 JSON feed；news/intnews 嘅 index 頁仍然係 server-rendered，
# 繼續行 _fetch_oncc 嘅 HTML 路徑。
_ONCC_DAILYLIST_URL = "https://hk.on.cc/hk/bkn/js/{date}/{section}_dailyList.js"
_ONCC_ASSET_BASE = "https://hk.on.cc/hk/bkn"


def _parse_oncc_dailylist(data, feed_info: dict, cutoff: datetime) -> list[dict]:
    section = feed_info.get("oncc_section") or "entertainment"
    articles: list[dict] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            _item(feed_info, None, 'excluded', 'invalid-record')
            continue
        article_id = item.get('articleId') if isinstance(item.get('articleId'), str) else ''
        title = item.get('title') if isinstance(item.get('title'), str) else ''
        article_id, title = article_id.strip(), title.strip()
        if not article_id or not title:
            _item(feed_info, article_id, 'excluded', 'invalid-id-or-title')
            continue
        # articleId 內嵌自己嘅日期（bkn-YYYYMMDD…）——文章 URL 用呢個日期做
        # 目錄，唔係 dailyList 檔案嘅日期（凌晨出嘅文會跨檔）。
        m = re.search(r"bkn-(\d{8})", article_id)
        if not m:
            _item(feed_info, article_id, 'excluded', 'invalid-id')
            continue
        article_url = f"{_ONCC_ASSET_BASE}/cnt/{section}/{m.group(1)}/{article_id}.html"
        date = _parse_oncc_datetime(article_url)
        if date < cutoff:
            _item(feed_info, article_url, 'excluded', 'expired-or-invalid-date')
            continue
        thumb = item.get('thumbnail') if isinstance(item.get('thumbnail'), str) else ''
        thumb = thumb.strip()
        thumbnail = _ONCC_ASSET_BASE + thumb if thumb.startswith("/") else (thumb or None)
        articles.append({
            "id":          _make_id(article_url),
            "title":       title,
            "url":         article_url,
            "date":        date.isoformat(),
            "source":      feed_info["name"],
            "category":    feed_info["category"],
            "content":     None,
            "thumbnail":   thumbnail,
            "rss_content": item['content'].strip() or None if isinstance(item.get('content'), str) else None,
        })
    return articles


async def _fetch_oncc_daily(
    session:   aiohttp.ClientSession,
    feed_info: dict,
    cutoff:    datetime,
) -> tuple[list, str | None, bool]:
    section = feed_info.get("oncc_section") or "entertainment"
    now_hkt = datetime.now(timezone(timedelta(hours=8)))
    merged: list[dict] = []
    feed_info['_partial_batch'] = merged
    seen: set[str] = set()
    errors: list[str] = []
    discovered = 0
    # A 30h window can cross THREE HKT calendar dates. Still inside the
    # existing 75s feed budget (at most three 15s requests).
    day_count = min(3, (now_hkt.date() - cutoff.astimezone(now_hkt.tzinfo).date()).days + 1)
    for day_offset in range(max(1, day_count)):
        date_str = (now_hkt - timedelta(days=day_offset)).strftime("%Y%m%d")
        url = _ONCC_DAILYLIST_URL.format(date=date_str, section=section)
        _intake(feed_info)['pages'].append(url)
        try:
            async with public_get(session,
                url,
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"Accept": "application/json,text/javascript,*/*;q=0.8"},
            ) as resp:
                if resp.status >= 400:
                    errors.append(f"HTTP {resp.status} ({date_str})")
                    continue
                raw = await read_public_body(resp)
            # feed 帶 UTF-8 BOM，要用 utf-8-sig 解
            data = json.loads(raw.decode("utf-8-sig", errors="replace"))
            if not isinstance(data, list):
                raise ValueError('expected daily list array')
            discovered += len(data)
            _intake(feed_info)['raw_discovered'] = discovered
        except Exception as exc:
            print(f"[WARN] fetch {feed_info['name']} ({date_str}): {exc!r}")
            errors.append(repr(exc))
            continue
        for a in _parse_oncc_dailylist(data, feed_info, cutoff):
            if a["id"] not in seen:
                seen.add(a["id"])
                merged.append(a)
            else:
                _item(feed_info, a['url'], 'excluded', 'duplicate-publisher-item')
    error = "; ".join(errors) if errors else None
    # Keep every valid row across the bounded calendar requests. The previous
    # display/enrichment quota is not a metadata eligibility cap.
    merged.sort(key=lambda a: a["date"], reverse=True)
    result = _bounded_rows(merged, feed_info, discovered)
    if error:
        _intake(feed_info)['coverage'] = 'incomplete'
    return result, error, False


async def _fetch_oncc(
    session:   aiohttp.ClientSession,
    feed_info: dict,
    cutoff:    datetime,
) -> tuple[list, str | None, bool]:
    """Fetch on.cc channel index pages and adapt article links to our shape.

    The channel pages do not expose useful conditional-request validators in a
    way we rely on, so not_modified is always False here.
    """
    url = feed_info["url"]
    try:
        async with public_get(session,
            url,
            timeout=aiohttp.ClientTimeout(total=15),
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en;q=0.6",
            },
        ) as resp:
            if resp.status >= 400:
                return [], f"HTTP {resp.status}", False
            raw = await read_public_body(resp)
            charset = resp.charset or "utf-8"
    except Exception as exc:
        print(f"[WARN] fetch {feed_info['name']}: {exc!r}")
        return [], repr(exc), False

    html = raw.decode(charset, errors="replace")
    articles = _parse_oncc_index(html, feed_info, cutoff)
    return articles, None, False


def _wordpress_item_limit(feed_info: dict) -> int:
    return max(1, min(int(feed_info.get("max_items", MAX_ITEMS_PER_FEED)), 40))


def _parse_wordpress_posts(posts, feed_info: dict, cutoff: datetime, *, seen_urls=None) -> list[dict]:
    """Public view-context posts, never private/password-protected content.

    WordPress date_gmt is the publication timestamp in GMT, even without an
    explicit suffix. Do not substitute modified time, a day-only date or now.
    """
    if not isinstance(posts, list):
        raise ValueError("public posts response is not a posts list")
    if len(posts) > 40:
        raise ValueError("public posts response exceeds bounded page size")
    host = public_url(feed_info["url"]).host
    allowed_hosts = {host.removeprefix("www."), "www." + host.removeprefix("www.")}
    before_items = len(_intake(feed_info)['items'])
    articles, seen = [], seen_urls if seen_urls is not None else set()
    valid_records = 0
    latest_allowed = datetime.now(timezone.utc) + timedelta(minutes=5)
    for post in posts:
        if not isinstance(post, dict) or post.get("status") != "publish":
            continue
        content = post.get("content")
        excerpt = post.get("excerpt")
        blocks = [value for value in (content, excerpt) if isinstance(value, dict)]
        if any(value.get("protected") is True for value in blocks):
            # Deliberately ignore a protected public record; never request a
            # password, edit context or another route for its body.
            valid_records += 1
            continue
        if not blocks or any(value.get("protected") is not False for value in blocks):
            continue
        raw_date = post.get("date_gmt")
        if not isinstance(raw_date, str) or not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", raw_date):
            continue
        try:
            published = _as_utc(datetime.fromisoformat(raw_date.replace("Z", "+00:00")))
            raw_url = post.get("link")
            if not isinstance(raw_url, str):
                continue
            url = public_url(raw_url)
        except (TypeError, ValueError):
            continue
        # Preserve historical canonical IDs without letting fragment variants
        # create extra articles. WordPress canonical post links have no fragment.
        if "#" in raw_url or url.host not in allowed_hosts or url.path in {"", "/", "/feed/"} or url.path.startswith(("/wp-admin", "/wp-json", "/wp-login")):
            continue
        title_block = post.get("title")
        if not isinstance(title_block, dict) or not isinstance(title_block.get("rendered"), str):
            continue
        title_soup = BeautifulSoup(title_block["rendered"], "html.parser")
        for hidden in title_soup.select("script,style,template,noscript"):
            hidden.decompose()
        title = title_soup.get_text(" ", strip=True)
        if not title:
            continue
        valid_records += 1
        if published < cutoff or published > latest_allowed:
            continue
        if raw_url in seen:
            continue
        seen.add(raw_url)
        # The existing scraper sanitises this publisher-provided fallback and
        # marks partial extraction honestly. Never present an excerpt as full.
        body = next((value["rendered"] for value in blocks
                     if isinstance(value.get("rendered"), str) and value["rendered"].strip()), None)
        thumbnail = None
        embedded = post.get("_embedded")
        media = embedded.get("wp:featuredmedia", []) if isinstance(embedded, dict) else []
        if isinstance(media, list):
            for image in media:
                if isinstance(image, dict) and image.get("media_type") == "image":
                    thumbnail = safe_http_url(image.get("source_url"), raw_url)
                    if thumbnail:
                        break
        thumbnail = thumbnail or first_rss_image(body or "", raw_url)
        articles.append({
            "id": _make_id(raw_url), "title": title, "url": raw_url,
            "date": published.isoformat(), "source": feed_info["name"],
            "category": _map_category_for_url(raw_url, feed_info),
            "content": None, "thumbnail": thumbnail, "rss_content": body,
            "collection_method": "wordpress-public-posts",
            "publisher_article_id": str(post['id']) if type(post.get('id')) is int and post['id'] > 0 else None,
        })
    if posts and not valid_records:
        raise ValueError("public posts index contains no valid published metadata")
    return _bounded_rows(sorted(articles, key=lambda row: row['date'], reverse=True),
                         feed_info, before_items + len(posts))


async def _fetch_wordpress_public(session, feed_info: dict, cutoff: datetime):
    """At most three ordinary public pages within the existing 15s total budget."""
    articles, seen = [], set()
    feed_info['_partial_batch'] = articles
    ledger = _intake(feed_info)
    next_page = _continuation_pages(feed_info)[1]
    complete, basis = False, None
    error = None
    try:
        page_size = _wordpress_item_limit(feed_info)
        endpoint = public_url(feed_info["api_url"])
        if (endpoint.host != public_url(feed_info["url"]).host
                or endpoint.path != "/wp-json/wp/v2/posts"
                or endpoint.query_string or "#" in feed_info["api_url"]):
            raise ValueError("public posts API does not match configured publisher")
        endpoint = endpoint.update_query({
            "per_page": str(page_size), "status": "publish", "context": "view",
            "orderby": "date", "order": "desc", "_embed": "wp:featuredmedia",
            "_fields": "id,link,date_gmt,status,title,content,excerpt,_links,_embedded",
        })
        request_budget = max(1.0, min(float(feed_info.get('request_timeout', 15)), 15.0))
        deadline = time.monotonic() + request_budget
        ledger['page_size'] = page_size
        ledger['page_request_limit'] = 3
        ledger['request_budget_seconds'] = request_budget
        for request_number, page in enumerate(_continuation_pages(feed_info)):
            remaining = request_budget if request_number == 0 else deadline - time.monotonic()
            if remaining <= 0:
                error = 'public posts request budget exhausted'
                break
            url = str(endpoint.update_query({'page': str(page)}))
            ledger['pages'].append(url)
            async with public_get(session, url,
                    headers={**feed_info.get('headers', {}), 'Accept': 'application/json'},
                    timeout=aiohttp.ClientTimeout(total=remaining)) as response:
                if response.status >= 400:
                    error = f'HTTP {response.status} (public posts index, page {page})'
                    break
                raw = await read_public_body(response)
                response_headers = getattr(response, 'headers', {})
            try:
                posts = json.loads(raw)
            except (ValueError, UnicodeError):
                error = 'public posts index returned non-JSON response (challenge or error page)'
                break
            parsed = _parse_wordpress_posts(posts, feed_info, cutoff, seen_urls=seen)
            articles.extend(parsed)
            if not posts:
                complete, basis = True, 'empty-official-page'
                break
            all_old = _all_outside_window(posts, cutoff, lambda row: _as_utc(datetime.fromisoformat(row['date_gmt'].replace('Z', '+00:00'))))
            if page > 1 and all_old:
                complete, basis = True, 'whole-page-outside-window'
                break
            total = response_headers.get('X-WP-TotalPages')
            # A short head can be a sticky/pinned-only slice. Its old dates
            # alone cannot suppress the continuation page with current news.
            if (len(posts) < page_size and not (page == 1 and all_old)) or (str(total).isdigit() and page >= int(total)):
                complete, basis = True, 'official-index-exhausted'
                break
            if page > 1 and not parsed:
                ledger['continuation_blocked'] = 'repeated-or-unusable-page'
                next_page = page
                break
            if page > 1:
                next_page = page + 1
    except Exception as exc:
        # Error class/context only; never dump a publisher body or credentials.
        error = f'public posts index: {type(exc).__name__}: {exc}'
    _page_progress(feed_info, next_page, complete=complete and not error, reason=basis)
    return articles, error, False


async def _fetch_one(
    session:    aiohttp.ClientSession,
    feed_info:  dict,
    cutoff:     datetime,
    http_cache: dict,
) -> tuple[list, str | None, bool]:
    """Return (articles, error_message, not_modified).
    not_modified=True means the upstream returned HTTP 304 and we should
    reuse previously-built articles for this source."""
    if feed_info.get("fetcher") == "wordpress_public":
        return await _fetch_wordpress_public(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "hk01":
        return await _fetch_hk01(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "am730":
        return await _fetch_am730(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "oncc":
        return await _fetch_oncc(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "oncc_daily":
        return await _fetch_oncc_daily(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "yahoo":
        return await _fetch_yahoo_tech(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "tvb":
        return await _fetch_tvb(session, feed_info, cutoff)
    if feed_info.get("fetcher") == "nowtv":
        return await _fetch_nowtv(session, feed_info, cutoff)
    articles = []
    feed_info['_partial_batch'] = articles
    url = feed_info["url"]
    prev = http_cache.get(url) or {}
    cond_headers = dict(feed_info.get("headers") or {})
    # One migration fetch for feeds whose old sidecars flattened RSS media.
    if feed_info.get("rss_media") and prev.get("rss_html_version") != RSS_HTML_VERSION:
        prev = {}
    if prev.get("etag"):
        cond_headers["If-None-Match"] = prev["etag"]
    if prev.get("last_modified"):
        cond_headers["If-Modified-Since"] = prev["last_modified"]
    try:
        status, raw, headers = await _read_feed_with_tls_fallback(
            session, url, cond_headers, request_timeout=feed_info.get("request_timeout", 15)
        )
        if status == 304:
            if _materialized(feed_info, prev):
                _intake(feed_info)['coverage'] = 'unchanged-provided-index'
                return articles, None, True
            http_cache.pop(url, None)
            return [], 'HTTP 304 without a materialized feed snapshot', False
        if status >= 400:
            return articles, f"HTTP {status}", False

        if re.match(br'\s*(?:<\?xml[^>]*>\s*)?(?:<!doctype\s+html|<html\b)', raw, re.I):
            http_cache.pop(url, None)
            return articles, 'non-feed HTML response (publisher challenge or error page)', False
        feed = feedparser.parse(raw)
        if getattr(feed, "bozo", False):
            if not feed.entries:
                http_cache.pop(url, None)
                return articles, f"parse: {feed.bozo_exception!r}", False
            print(f"[WARN] feed {feed_info['name']}: bozo ({feed.bozo_exception!r}) but {len(feed.entries)} entries — proceeding")
        if not feed.entries:
            http_cache.pop(url, None)
            return articles, "empty feed: no entries", False
        # Propose validators; fetch_all does not persist them before save_json.
        new_entry = {"rss_html_version": RSS_HTML_VERSION} if feed_info.get("rss_media") else {}
        if headers.get("ETag"):
            new_entry["etag"] = headers["ETag"]
        if headers.get("Last-Modified"):
            new_entry["last_modified"] = headers["Last-Modified"]
        # The former collection cap remains only a paid title-enrichment
        # budget. All eligible metadata in the bounded RSS response survives.
        title_budget = max(0, int(feed_info.get('max_items', MAX_ITEMS_PER_FEED)))
        pending_title_translations: list[dict] = []
        _intake(feed_info)['accounting'] = 'provided-response'
        valid_entries = 0
        seen_urls = set()
        for entry in feed.entries:
            article_url = _clean_url(entry.get("link", ""))
            if not article_url:
                _item(feed_info, entry.get('link'), 'excluded', 'invalid-url')
                continue

            date = _parse_date(entry)
            if date == datetime.min.replace(tzinfo=timezone.utc):
                _item(feed_info, article_url, 'excluded', 'invalid-date')
                continue
            valid_entries += 1
            if date < cutoff:
                _item(feed_info, article_url, 'excluded', 'expired')
                continue  # skip articles older than ARTICLE_MAX_AGE_HOURS
            if article_url in seen_urls:
                _item(feed_info, article_url, 'excluded', 'duplicate-url')
                continue
            seen_urls.add(article_url)
            # RSS image
            thumbnail = _rss_thumbnail(entry, article_url)

            # RSS full content (fallback for blocked sites)
            rss_content = None
            if getattr(entry, "content", None):
                rss_content = entry.content[0].get("value") or None
            if not rss_content:
                rss_content = getattr(entry, "summary", None) or None

            title = entry.get("title", "(no title)")
            if feed_info["name"] in SIMPLIFIED_SOURCES:
                title = from_simplified(title)

            article = {
                "id":          _make_id(article_url),
                "title":       title,
                "url":         article_url,
                "date":        date.isoformat(),
                "source":      feed_info["name"],
                "category":    _map_category_for_url(article_url, feed_info),
                "content":     None,
                "thumbnail":   thumbnail,
                "rss_content": rss_content,
            }
            modified = _parse_date(feedparser.FeedParserDict({key: entry[key] for key in ('updated', 'updated_parsed') if key in entry}))
            article['source_modified_at'] = modified.isoformat() if modified != datetime.min.replace(tzinfo=timezone.utc) else None
            articles.append(article)
            _item(feed_info, article_url, 'accepted')
            if feed_info["name"] in ENGLISH_SOURCES:
                # Consumed by retranslate_english_titles before publication;
                # prevents the second title pass from spending twice this run.
                article['_title_translation_skip_cycle'] = True
                if reuse_translation(article, feed_info.get('_title_reuse'), TITLE_TRANSLATION_VERSION):
                    continue
                if len(pending_title_translations) < title_budget:
                    pending_title_translations.append(article)
                    article['_title_translation_attempted'] = True
                else:
                    article['title_translation_status'] = 'pending-budget'
        if pending_title_translations:
            titles = [article["title"] for article in pending_title_translations]
            translated = await _translate_titles_llm(session, titles)
            for article, original, title in zip(pending_title_translations, titles, translated):
                bind_translation(article, original, title, TITLE_TRANSLATION_VERSION)
        if not valid_entries:
            http_cache.pop(url, None)
            return articles, 'feed contains no valid URL/date metadata', False
        new_entry['materialized_urls'] = [a['url'] for a in articles]
        new_entry['materialized_empty'] = not articles
        if new_entry:
            http_cache[url] = new_entry
        _intake(feed_info)['coverage'] = 'incomplete' if _intake(feed_info)['truncated'] else 'provided-feed-only'
    except Exception as exc:
        print(f"[WARN] fetch {feed_info['name']}: {exc!r}")
        return articles, repr(exc), False
    return articles, None, False


def _looks_untranslated(title: str) -> bool:
    """English-source titles re-hydrated from a prior build (where the
    translation step may have silently failed) stay in English. Detect by
    absence of CJK characters so we can re-run translation on them."""
    return bool(title) and not _CJK_RE.search(title)


async def retranslate_english_titles(articles: list) -> None:
    """Re-translate ENGLISH_SOURCES titles that are still English in-place.

    Covers two cases the fetch loop can't: (a) articles hydrated from a prior
    build whose translation was silently truncated, and (b) 304-cached feeds
    that never re-entered the translation path this run. Mutates `articles`
    directly."""
    budgets = {f['name']: max(0, int(f.get('max_items', MAX_ITEMS_PER_FEED))) for f in RSS_FEEDS}
    spent, already_handled = {}, set()
    for article in articles:
        if article.pop('_title_translation_attempted', False):
            source = article.get('source')
            spent[source] = spent.get(source, 0) + 1
        if article.pop('_title_translation_skip_cycle', False):
            already_handled.add(article.get('id'))
    if not LLM_API_KEY:
        return
    pending = []
    for article in articles:
        source = article.get('source')
        if source not in ENGLISH_SOURCES or article.get('id') in already_handled or not _looks_untranslated(article.get('title', '')):
            continue
        if spent.get(source, 0) >= budgets.get(source, MAX_ITEMS_PER_FEED):
            article['title_translation_status'] = 'pending-budget'
            continue
        spent[source] = spent.get(source, 0) + 1
        pending.append(article)
    if not pending:
        return
    async with aiohttp.ClientSession(headers=HTTP_HEADERS, connector=public_connector()) as session:
        # Translate in chunks of 10 to keep each response well under the token
        # budget. Chunks run concurrently so one slow straggler does not
        # serialize the whole retrofix pass.
        chunks = [pending[i:i + 10] for i in range(0, len(pending), 10)]
        # Isolate unexpected chunk errors; cancellation still propagates.
        # The provider helper already returns originals on ordinary failures.
        async def translate_chunk(chunk):
            originals = [a['title'] for a in chunk]
            try:
                out = await _translate_titles_llm(session, originals)
            except Exception as exc:
                print(f'[fetch] title translation chunk failed: {exc!r}')
                return 0
            return sum(bind_translation(a, raw, title, TITLE_TRANSLATION_VERSION)
                       for a, raw, title in zip(chunk, originals, out))
        # Apply each completed chunk before another chunk can time out/cancel.
        results = await asyncio.gather(*(translate_chunk(chunk) for chunk in chunks))
    changed = sum(results)
    if changed:
        print(f"[fetch] retranslated {changed}/{len(pending)} stale English titles")


# Per-feed budget. Most feeds finish in 1-5s; the slowest legitimate path is
# now Yahoo 科技, which opens every listed article to read its date (~6s for
# 16 articles, and it scales with max_items). Without this cap, one hung feed
# eats build.py's whole 150s fetch budget and EVERY source falls back to
# stale articles — with it, only the slow feed degrades.
_PER_FEED_TIMEOUT = 75


async def _fetch_one_capped(
    session:    aiohttp.ClientSession,
    feed_info:  dict,
    cutoff:     datetime,
    http_cache: dict,
) -> tuple[list, str | None, bool]:
    _intake(feed_info)['started_at'] = datetime.now(timezone.utc).isoformat()
    try:
        result = await asyncio.wait_for(
            _fetch_one(session, feed_info, cutoff, http_cache),
            timeout=_PER_FEED_TIMEOUT,
        )
        for article in result[0]:
            if article.get('source') in ENGLISH_SOURCES and _looks_untranslated(article.get('title', '')):
                reuse_translation(article, feed_info.get('_title_reuse'), TITLE_TRANSLATION_VERSION)
        return result
    except (asyncio.TimeoutError, TimeoutError):
        print(f"[WARN] fetch {feed_info['name']}: feed timeout after {_PER_FEED_TIMEOUT}s")
        partial = feed_info.get('_partial_batch') or []
        ledger = _intake(feed_info)
        if partial and not any(row['status'] == 'accepted' for row in ledger['items']):
            partial = _bounded_rows(partial, feed_info, ledger.get('raw_discovered'))
        return partial, f"timeout after {_PER_FEED_TIMEOUT}s", False


async def fetch_all() -> tuple[list, dict]:
    global _pending_http_cache
    _pending_http_cache = None
    cutoff     = datetime.now(timezone.utc) - timedelta(hours=ARTICLE_MAX_AGE_HOURS)
    http_cache = _load_feed_http_cache()
    previous_sources = _load_collection_resume()
    title_reuse = published_titles(_FEED_CACHE_PATH.parent / 'articles.json')
    connector  = public_connector(limit=30)
    async with aiohttp.ClientSession(headers=HTTP_HEADERS, connector=connector) as session:
        feeds = [dict(f) for f in RSS_FEEDS]
        for feed in feeds:
            feed['_title_reuse'] = title_reuse
            prior = previous_sources.get(feed['name'])
            if isinstance(prior, dict) and prior.get('feed_url') == feed['url']:
                intake = prior.get('intake')
                if isinstance(intake, dict) and isinstance(intake.get('resume'), dict):
                    # Only validated integers/timestamps are consumed later;
                    # a stored URL can never route a continuation request.
                    feed['_resume'] = intake['resume']
        tasks   = [_fetch_one_capped(session, f, cutoff, http_cache) for f in feeds]
        # return_exceptions=True so a single feed crash (TLS error, parser
        # blow-up) doesn't cancel every other feed in flight.
        results = await asyncio.gather(*tasks, return_exceptions=True)

    source_stats: dict[str, dict] = {}
    articles: list = []
    failed_sources     = 0
    not_modified_count = 0
    for feed_info, result in zip(feeds, results):
        if isinstance(result, BaseException):
            print(f"[fetch] {feed_info['name']} crashed: {result!r}")
            batch, error, not_modified = [], str(result), False
        else:
            batch, error, not_modified = result
        accepted = [row for row in batch if valid_article_url(row.get('url'))]
        if len(accepted) != len(batch):
            error = error or 'publisher supplied invalid article URL'
        batch = _exclude_future_rows(accepted, feed_info)
        source_stats[feed_info["name"]] = {
            "category":     feed_info["category"],
            "count":        len(batch),
            "fresh_count":  len(batch),
            "observed_at": datetime.now(timezone.utc).isoformat() if not error else None,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "feed_url":     feed_info["url"],
            "fetch_status": ("partial" if batch else "failed") if error else ("not_modified" if not_modified else "success"),
            "error":        error,
            "not_modified": not_modified,
        }
        ledger = _intake(feed_info)
        if error:
            ledger['coverage'] = 'incomplete'
            ledger['failure'] = error
        ledger['completed_at'] = datetime.now(timezone.utc).isoformat()
        ledger['collection_url'] = feed_info.get('api_url') or feed_info['url']
        ledger['limit'] = None
        ledger['legacy_ai_limit'] = feed_info.get('max_items', MAX_ITEMS_PER_FEED)
        ledger['eligibility_window_hours'] = ARTICLE_MAX_AGE_HOURS
        ledger['display_window_hours'] = 24
        ledger['window_start'] = cutoff.isoformat()
        ledger.setdefault('request_budget_seconds', _PER_FEED_TIMEOUT)
        ledger['discovered'] = len(ledger['items']) if ledger.get('accounting') else None
        ledger['counts'] = {status: sum(row['status'] == status for row in ledger['items'])
                            for status in ('accepted', 'excluded', 'pending')}
        source_stats[feed_info['name']]['intake'] = ledger
        if feed_info.get("fetcher") == "wordpress_public":
            source_stats[feed_info["name"]].update({
                "collection_method": "wordpress-public-posts",
                "collection_url": feed_info["api_url"],
                "collection_scope": "public-posts-window",
                "collection_limit": None,
                "collection_page_size": _wordpress_item_limit(feed_info),
                "collection_request_limit": 3,
            })
        if error:
            failed_sources += 1
        if not_modified:
            not_modified_count += 1
        for article in batch:
            article["published_at"] = article.get("date")
            article["fetched_at"] = source_stats[feed_info['name']]['checked_at']
        articles.extend(batch)

    # Drop cache entries for feeds no longer in RSS_FEEDS so the file
    # does not grow unbounded as sources get renamed/removed.
    active_urls = {f["url"] for f in RSS_FEEDS}
    http_cache = {u: v for u, v in http_cache.items() if u in active_urls}
    _pending_http_cache = http_cache

    seen, unique = {}, []
    for a in articles:
        if a["id"] not in seen:
            a['memberships'] = memberships(a)
            seen[a['id']] = a
            unique.append(a)
        else:
            seen[a['id']]['memberships'] += memberships(a)

    unique.sort(key=lambda x: x["date"], reverse=True)
    parts = [
        f"[fetch] {len(unique)} articles (last {ARTICLE_MAX_AGE_HOURS}h) from {len(RSS_FEEDS)} feeds",
    ]
    if not_modified_count:
        parts.append(f"{not_modified_count} cached (304)")
    if failed_sources:
        parts.append(f"{failed_sources} failed")
    print(" ".join(parts) if len(parts) == 1 else parts[0] + " (" + ", ".join(parts[1:]) + ")")
    return unique, source_stats
