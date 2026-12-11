import asyncio
import faulthandler
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from src.publisher_identity import identity_key, reconcile
from src.index_projection import project_article
from src.fetch import commit_feed_http_cache
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse
from xml.sax.saxutils import escape as xml_escape

# Force UTF-8 output on Windows. encoding can be None when stdout is a pipe
# without PYTHONIOENCODING set — treat that the same as non-UTF-8.
if (sys.stdout.encoding or "").lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if (sys.stderr.encoding or "").lower() != "utf-8":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# lxml's C extension has been segfaulting the whole interpreter mid-scrape
# (0xC0000005 in etree.cp313-win_amd64.pyd, 11 times between 2026-07-20 and
# 2026-07-30, ~1.5% of builds). A native crash never unwinds through Python,
# so there is no traceback and the block-buffered stdout is lost with the
# process — the Actions log showed a bare "exit code 1" with zero output and
# the only evidence was the Windows Application event log. faulthandler
# installs an OS-level handler that dumps every thread's Python stack to
# stderr before the process dies, which is what pins the crash to a call
# site. stderr is line-buffered so the dump survives the hard kill.
faulthandler.enable()

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
load_dotenv()

from bs4 import BeautifulSoup

from src.fetch   import ARTICLE_MAX_AGE_HOURS, FUTURE_DATE_TOLERANCE, fetch_all, retranslate_english_titles
from src.scrape  import content_quality, scrape_all
from src.analyse import (
    _ensure_analysis_defaults,
    _normalise_entities,
    _normalise_key_sentences,
    _normalise_upcoming_events,
    analyse_all,
    looks_like_prompt_schema_summary,
    analysis_input_hash,
    _same_cached_input,
    ANALYSIS_VERSION,
    _article_text,
)
from src.analysis_statistics import collect_analysis_statistics
from src.event_dates import event_identity, validate_event
from src.article_evidence import bind_current_body_hash, update_provenance, validate_summary_evidence
from src.source_content import classify_content, text_status
from src.translate_content import translate_english_content
from src.panel_digest import generate_panel_digests
from src.embed import compute_embeddings
from src.breaking_alert import send_breaking_alerts
from src.keyword_alert import send_keyword_alerts, sync_watch_keywords_from_vault
from src.source_health import check_source_health
from src.ai_health import check_ai_health, gate as ai_gate, observe as observe_ai_health
from src.llm_client import (LLM_API_KEY, circuit_reason as llm_circuit_reason,
                            open_circuit as open_llm_circuit, provider_fingerprint,
                            response_counts as llm_response_counts)
from src.media_fields import repair_thumbnail, repair_inline_images
from src.boilerplate import strip_known_boilerplate
from src.media_qa import inventory as media_inventory, run_media_qa, notify_media_qa
from src.trends_watch import sync_trending_keywords
from src.entity_digest import canonical_entity, generate_entity_digests

DOCS_DIR    = ROOT / "docs"
DATA_DIR    = DOCS_DIR / "data"
CONTENT_DIR = DATA_DIR / "content"
CONTENT_SCHEMA_VERSION = 1
TRENDING_WINDOW_HOURS = 4
TRENDING_LIMIT = 10
GRAPH_WINDOW_HOURS = 168     # 7-day knowledge graph window
GRAPH_MIN_NODE_COUNT = 2     # drop entities mentioned in only 1 article
GRAPH_MIN_EDGE_WEIGHT = 2    # drop pairs that co-occur in only 1 article
GRAPH_MAX_NODES = 150        # browser ceiling — cytoscape gets sluggish above this
GRAPH_MAX_EDGES = 300
GRAPH_ENTITY_TYPES = ("people", "companies", "places")

# 2026-07-22，用戶決定停用慢速通道（隨 build ~20 分鐘一輪）——同
# fast_watch.py（獨立 ubuntu workflow，5 分鐘一輪）職能重疊，兩條一齊開
# 太密集。keyword_alert.py 本身連 test 保持齊全，淨係唔喺呢度 call，
# 想返都係一行 flip。
SLOW_KEYWORD_ALERTS_ENABLED = False

# ⚠️ Canonical 名要用「唔會過時」嘅主題式命名（伊朗局勢／蘋果動態），
# 唔好用事件式命名（蘋果CEO交接）——事件完咗個標籤仍然日日掛喺話題聚焦度，
# 用戶會以為成個 grid 冇更新過（2026-07-17 實際投訴）。
TOPIC_ALIASES = [
    (("伊朗", "美伊", "霍爾木茲", "以色列", "黎巴嫩"), "伊朗局勢"),
    (("宏福苑", "宏新閣", "火警聽證", "居民上樓"), "宏福苑跟進"),
    (("高市早苗", "靖國", "日本首相"), "日本政局"),
    (("蘋果", "庫克", "特努斯", "Ternus", "Apple"), "蘋果動態"),
    (("機械人", "機器人", "人形機械", "半馬"), "機械人發展"),
    (("港股", "恆指", "新股", "IPO"), "港股市場"),
    (("天氣", "天文台", "雷暴", "驟雨"), "香港天氣"),
]

# Fields not needed by the index view — kept out of articles.json to shrink
# the metadata payload. Full content lives at data/content/{id}.json.
_CONTENT_FIELDS = ("content", "rss_content", "_unit_marker_repair_from")

_UNCERTAINTY_PATTERNS = (
    (re.compile(r"據悉|消息指|消息人士|有傳|傳出|網傳|未證實|暫未證實|據報"), "消息未證實"),
    (re.compile(r"或|可能|料|預計|估計|相信|未知|暫未|變數"), "仍有變數"),
)

def _title_bigrams(title: str) -> set[str]:
    """Character bigrams of normalized title — for Jaccard similarity."""
    norm = "".join(
        ch for ch in str(title or "").lower()
        if ch.isalnum() or "\u4e00" <= ch <= "\u9fff"
    )
    if len(norm) < 2:
        return set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)}


def detect_duplicates(articles: list, *, threshold: float = 0.82) -> list:
    """Mark near-duplicate articles by title similarity.

    Uses Jaccard similarity on character bigrams of the normalized title.
    Pairs above ``threshold`` are grouped (union-find); within each group
    we pick a canonical article (highest score, newest date) and stamp
    the rest with ``duplicate_of``. The canonical gets ``duplicate_count``
    so the front-end can collapse or badge the group.

    Jaccard-on-bigrams is more reliable than SimHash for short strings
    like news headlines — SimHash needs long text to be stable.
    """
    if not articles:
        return articles

    bigrams: list[set[str]] = []
    for a in articles:
        a.pop("duplicate_of", None)
        a.pop("duplicate_count", None)
        bigrams.append(_title_bigrams(a.get("title", "")))

    parent = list(range(len(articles)))
    members = {i: {i} for i in parent}

    def same_identity(i, j):
        a, b = articles[i], articles[j]
        # Explicit programme parts are identities, never fuzzy title noise.
        pattern = r'(?:[（(]([一二三四五六七八九十0-9IVXivx]+)[）)]|第\s*([一二三四五六七八九十0-9]+)\s*[集部期]|\b(?:part|episode)\s*([0-9ivx]+)\b)'
        parts = [re.findall(pattern, row.get('title', ''), re.I) for row in (a, b)]
        if parts[0] != parts[1] and any(parts):
            return False
        if a.get('url') and a.get('url') == b.get('url'):
            return True
        texts = [re.sub(r'\s+', ' ', BeautifulSoup(row.get('content') or '', 'html.parser').get_text('', strip=False)).strip() for row in (a, b)]
        return len(texts[0]) >= 80 and texts[0] == texts[1]

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        # Complete-link identity prevents a fuzzy A~B~C chain hiding A/C.
        if ra != rb and all(same_identity(i, j) for i in members[ra] for j in members[rb]):
            parent[ra] = rb
            members[rb].update(members.pop(ra))

    n = len(articles)
    # Inverted index: bigram -> list of article indices that contain it.
    # Lets us count pair-wise overlap without comparing every (i, j) — only
    # articles sharing at least one bigram show up as candidates.
    postings: dict[str, list[int]] = defaultdict(list)
    for i, bi in enumerate(bigrams):
        for b in bi:
            postings[b].append(i)

    for i in range(n):
        bi = bigrams[i]
        if not bi:
            continue
        size_i = len(bi)
        overlap: dict[int, int] = defaultdict(int)
        for b in bi:
            for j in postings[b]:
                if j > i:
                    overlap[j] += 1
        for j, inter in overlap.items():
            uni = size_i + len(bigrams[j]) - inter
            if uni and inter / uni >= threshold:
                union(i, j)

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        if bigrams[i]:
            groups[find(i)].append(i)

    marked = 0
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(
            key=lambda idx: (
                articles[idx].get("score") or 0,
                articles[idx].get("date") or "",
            ),
            reverse=True,
        )
        canonical = articles[members[0]]
        canonical["duplicate_count"] = len(members)
        for idx in members[1:]:
            articles[idx]["duplicate_of"] = canonical["id"]
            marked += 1

    if marked:
        print(f"[dedup] {marked} near-duplicate articles marked")
    return articles


def cluster_articles(articles: list) -> list:
    """Group articles sharing the same AI-assigned topic into clusters."""
    for a in articles:
        # Restored articles can carry cluster fields from a previous build.
        # Clear them before recalculating so stale clusters cannot leak through.
        a.pop("cluster_id", None)
        a.pop("cluster_size", None)

    topic_groups: dict[str, list[str]] = defaultdict(list)
    for a in articles:
        # Skip near-duplicates so cluster_size reflects distinct reports.
        if a.get("duplicate_of"):
            continue
        topic = normalise_topic(a)
        if topic:
            topic_groups[topic].append(a["id"])

    id_to_cluster: dict[str, tuple[str, int]] = {}
    for topic, ids in topic_groups.items():
        if len(ids) > 1:
            cid = hashlib.md5(topic.encode()).hexdigest()[:8]
            for aid in ids:
                id_to_cluster[aid] = (cid, len(ids))

    for a in articles:
        if a["id"] in id_to_cluster:
            cid, size = id_to_cluster[a["id"]]
            a["cluster_id"]   = cid
            a["cluster_size"] = size

    clusters_found = len({v[0] for v in id_to_cluster.values()})
    print(f"[cluster] {clusters_found} topic clusters found")
    return articles


def annotate_ai_features(articles: list) -> list:
    """Add deterministic AI-assist metadata used by the static frontend.

    These flags deliberately stay heuristic. They should help the reader spot
    risk, not pretend to be a fact-check verdict.
    """
    by_cluster: dict[str, set[str]] = defaultdict(set)
    for article in articles:
        cid = article.get("cluster_id")
        if cid and not article.get("duplicate_of"):
            by_cluster[cid].add(article.get("source", ""))

    for article in articles:
        flags: list[str] = []
        text = " ".join(
            str(article.get(field) or "")
            for field in ("title", "summary", "topic", "event_type")
        )
        for pattern, label in _UNCERTAINTY_PATTERNS:
            if pattern.search(text) and label not in flags:
                flags.append(label)

        quality = article.get("content_quality") or {}
        if quality.get("score") in (0, 1) or quality.get("fallback") == "minimal":
            flags.append("全文不足")

        score = article.get("score") or 0
        cid = article.get("cluster_id")
        source_count = len(by_cluster.get(cid, set())) if cid else 1
        if score >= 7 and source_count < 2:
            flags.append("單一來源")

        if not article.get("summary"):
            flags.append("AI摘要缺失")

        deduped = []
        seen = set()
        for flag in flags:
            if flag and flag not in seen:
                deduped.append(flag)
                seen.add(flag)
            if len(deduped) >= 3:
                break
        if deduped:
            article["uncertainty_flags"] = deduped
        else:
            article.pop("uncertainty_flags", None)
    return articles


def normalise_topic(article: dict) -> str:
    raw = (article.get("topic") or "").strip()
    haystack = " ".join(
        str(article.get(field, ""))
        for field in ("topic", "title", "summary")
        if article.get(field)
    )
    for keywords, canonical in TOPIC_ALIASES:
        if any(keyword in haystack for keyword in keywords):
            return canonical
    return raw


def _parse_article_datetime(value: str):
    """Parse an ISO-8601 date string into an aware UTC datetime, or None."""
    try:
        dt = datetime.fromisoformat(value)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def build_trending_topics(
    articles: list,
    *,
    now: datetime | None = None,
    hours: int = TRENDING_WINDOW_HOURS,
    limit: int = TRENDING_LIMIT,
) -> list:
    """Return hot AI topics with at least two recent articles."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)
    groups: dict[str, list[dict]] = defaultdict(list)

    for article in articles:
        topic = normalise_topic(article)
        if not topic:
            continue
        dt = _parse_article_datetime(article.get("date", ""))
        if not dt or dt < cutoff:
            continue
        groups[topic].append(article)

    trending = []
    for topic, rows in groups.items():
        if len(rows) < 2:
            continue

        sources = sorted({row.get("source", "") for row in rows if row.get("source")})
        scores = [row.get("score") for row in rows if isinstance(row.get("score"), int)]
        dates = [
            dt for dt in (_parse_article_datetime(row.get("date", "")) for row in rows)
            if dt
        ]
        latest_dt = max(dates) if dates else None
        avg_score = round(sum(scores) / len(scores), 1) if scores else 5.0
        age_hours = ((now - latest_dt).total_seconds() / 3600) if latest_dt else hours
        recency = max(0.0, hours - min(max(age_hours, 0), hours))
        heat = round(len(rows) * 8 + len(sources) * 5 + avg_score * 3 + recency * 2, 2)
        sorted_rows = sorted(rows, key=lambda row: row.get("date", ""), reverse=True)

        # TOPIC_ALIASES 嘅 canonical 名係時間凝固嘅（「蘋果CEO交接」永遠係
        # 交接），令話題聚焦 grid 日日顯示同一批標籤、睇落似冇更新。alias
        # 繼續負責分組，但顯示名改用組內文章嘅多數原生 AI topic——有明顯
        # 多數（≥2 篇且過半）先覆蓋，成員topic分散就保留 canonical 名。
        display = topic
        raw_counts = Counter(
            (row.get("topic") or "").strip()
            for row in rows if (row.get("topic") or "").strip()
        )
        if raw_counts:
            top_raw, top_n = raw_counts.most_common(1)[0]
            if top_n >= 2 and top_n * 2 >= len(rows):
                display = top_raw

        trending.append({
            "topic": display,
            "cluster_id": next((row.get("cluster_id") for row in rows if row.get("cluster_id")), None),
            "count": len(rows),
            "sources": sources[:5],
            "source_count": len(sources),
            "avg_score": avg_score,
            "latest_date": latest_dt.isoformat() if latest_dt else "",
            "article_ids": [row["id"] for row in sorted_rows],
            "heat": heat,
        })

    trending.sort(key=lambda item: (item["heat"], item["count"], item["latest_date"]), reverse=True)
    return trending[:limit]


def build_knowledge_graph(
    articles: list,
    *,
    now: datetime | None = None,
    hours: int = GRAPH_WINDOW_HOURS,
) -> dict:
    """Aggregate entity co-occurrence over the past `hours` window.

    Pure aggregation, no LLM cost. Each entity becomes a node keyed by
    `type:label`; each unordered pair of entities sharing an article
    becomes an edge. Pruned by GRAPH_MIN_* thresholds and capped to
    GRAPH_MAX_* so the cytoscape view stays responsive.
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=hours)

    node_counts: dict[str, int] = defaultdict(int)
    node_labels: dict[str, str] = {}
    node_types: dict[str, str] = {}
    node_articles: dict[str, set[str]] = defaultdict(set)
    edge_weights: dict[tuple[str, str], int] = defaultdict(int)
    edge_articles: dict[tuple[str, str], set[str]] = defaultdict(set)

    for article in articles:
        if article.get("duplicate_of"):
            continue
        dt = _parse_article_datetime(article.get("date", ""))
        if not dt or dt < cutoff:
            continue
        aid = article.get("id")
        if not aid:
            continue
        entities = article.get("entities") or {}
        keys: list[str] = []
        for etype in GRAPH_ENTITY_TYPES:
            for raw in entities.get(etype) or []:
                # 同 entity_digest.py 行同一套 canonicalisation。之前呢度用
                # raw name（連簡繁 normalize 都冇），所以「李慧琼」同「李慧瓊」
                # 喺 graph.json 係兩個節點，同 entities.json 對唔上。
                label = canonical_entity(etype, raw)
                if not label or len(label) < 2:
                    continue
                key = f"{etype}:{label}"
                if key in keys:
                    continue
                if key not in node_labels:
                    node_labels[key] = label
                    node_types[key] = etype
                node_counts[key] += 1
                node_articles[key].add(aid)
                keys.append(key)

        # Each unordered pair within this article gets an edge bump.
        unique_keys = list(dict.fromkeys(keys))
        for i in range(len(unique_keys)):
            for j in range(i + 1, len(unique_keys)):
                a, b = sorted((unique_keys[i], unique_keys[j]))
                edge_weights[(a, b)] += 1
                edge_articles[(a, b)].add(aid)

    # Prune low-frequency nodes first; edges referencing pruned nodes drop too.
    kept_nodes = {
        key for key, count in node_counts.items()
        if count >= GRAPH_MIN_NODE_COUNT
    }
    nodes_sorted = sorted(
        kept_nodes,
        key=lambda k: (node_counts[k], node_labels[k]),
        reverse=True,
    )[:GRAPH_MAX_NODES]
    kept_nodes = set(nodes_sorted)

    edges_filtered = [
        (pair, weight) for pair, weight in edge_weights.items()
        if weight >= GRAPH_MIN_EDGE_WEIGHT
        and pair[0] in kept_nodes and pair[1] in kept_nodes
    ]
    edges_filtered.sort(key=lambda x: x[1], reverse=True)
    edges_filtered = edges_filtered[:GRAPH_MAX_EDGES]

    nodes_payload = [
        {
            "id": key,
            "label": node_labels[key],
            "type": node_types[key],
            "count": node_counts[key],
            "articles": sorted(node_articles[key]),
        }
        for key in nodes_sorted
    ]
    edges_payload = [
        {
            "source": a,
            "target": b,
            "weight": w,
            "articles": sorted(edge_articles[(a, b)]),
        }
        for (a, b), w in edges_filtered
    ]

    return {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT"),
        "window_hours": hours,
        "nodes": nodes_payload,
        "edges": edges_payload,
    }


def _write_graph(articles: list) -> None:
    graph = build_knowledge_graph(articles)
    path = DATA_DIR / "graph.json"
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    print(f"[graph] {len(graph['nodes'])} nodes, {len(graph['edges'])} edges")


UPCOMING_LOOKAHEAD_DAYS = 90      # ignore "events" further out than this — usually noise
UPCOMING_MAX_EVENTS     = 80      # cap so the view stays readable


def build_upcoming(articles: list, *, today=None) -> dict:
    """Aggregate `upcoming_events` from per-article analysis into a sorted
    timeline. Events sharing the same (date, normalised-title) are merged
    so multiple outlets covering the same announcement collapse into one
    row with multiple article links."""
    today_hk = today or datetime.now(timezone(timedelta(hours=8))).date()
    horizon = today_hk + timedelta(days=UPCOMING_LOOKAHEAD_DAYS)

    # Identity is conservative; conflicting source dates stay uncertain.
    merged: dict[tuple, dict] = {}
    for article in articles:
        if article.get("duplicate_of"):
            continue
        events = article.get("upcoming_events") or []
        if not isinstance(events, list):
            continue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            verified = validate_event(ev, title=article.get("title", ""),
                                      text=_article_text(article), published=article.get("date"))
            if not verified:
                continue
            date_s, title = verified["date"], verified["title"]
            identity = event_identity(title)
            # Same-title recurring events are separate occurrences. Only an
            # explicit one-time identity can establish that different dates
            # describe the same event. Topic clusters may contain recurrences.
            key = (identity, None if identity == "皇崗口岸啟用" else
                   (date_s or verified["date_expression"]))
            row = merged.setdefault(key, {
                "title": title,
                "dates": set(),
                "expressions": set(),
                "articles": [],
                "_seen": set(),
            })
            row["dates"].add(date_s)
            row["expressions"].add(verified["date_expression"])
            aid = article.get("id")
            if aid and aid not in row["_seen"]:
                row["articles"].append({
                    "id": aid,
                    "title": article.get("title", ""),
                    "source": article.get("source", ""),
                    "url": article.get("url", ""),
                    "evidence": verified["evidence"],
                    "date_expression": verified["date_expression"],
                })
                row["_seen"].add(aid)

    events_out, uncertain = [], []
    for row in merged.values():
        dates = sorted(d for d in row["dates"] if d)
        # Filter after collecting all source dates: a past/outside candidate must
        # not turn an unresolved conflict into an apparently confirmed date.
        if dates and None not in row["dates"] and not any(
                today_hk <= datetime.strptime(day, "%Y-%m-%d").date() <= horizon for day in dates):
            continue
        exact = len(row["dates"]) == 1 and len(dates) == 1
        event = {"date": dates[0] if exact else None, "title": row["title"],
                 "articles": row["articles"][:6], "precision": "day" if exact else "uncertain",
                 "date_label": dates[0] if exact else ("日期有分歧：" + " / ".join(dates) if len(dates) > 1 else " / ".join(sorted(row["expressions"]))),
                 "candidate_dates": dates}
        (events_out if exact else uncertain).append(event)
    events_out = sorted(events_out, key=lambda r: (r["date"], r["title"]))[:UPCOMING_MAX_EVENTS]

    return {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT"),
        "today":   today_hk.isoformat(),
        "lookahead_days": UPCOMING_LOOKAHEAD_DAYS,
        "events":  events_out,
        "uncertain_events": uncertain[:UPCOMING_MAX_EVENTS],
        "timezone": "Asia/Hong_Kong",
    }


def _write_upcoming(articles: list) -> None:
    payload = build_upcoming(articles)
    path = DATA_DIR / "upcoming.json"
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)
    print(f"[upcoming] {len(payload['events'])} events")


def save_json(articles: list, source_stats: dict):
    """Write three artefacts:
      - data/articles.json          metadata only (index page)
      - data/content/{id}.json      full HTML content (article page)
      - data/feed.xml               RSS 2.0 feed (external readers)
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONTENT_DIR.mkdir(parents=True, exist_ok=True)

    # Write sidecars before publishing metadata, so clients never see a fresh
    # articles.json that points at missing data/content/{id}.json files.
    content_stats = _write_content_sidecars(articles)
    _write_rss(articles)
    _write_graph(articles)
    _write_upcoming(articles)

    meta = [
        {k: v for k, v in a.items() if k not in _CONTENT_FIELDS and not k.startswith('_')}
        for a in articles
    ]
    meta_path = DATA_DIR / "articles.json"
    payload = {
        "schema_version": 2,
        "display_window_hours": 24,
        "retention_window_hours": ARTICLE_MAX_AGE_HOURS,
        "updated":  datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT"),
        "sources":  source_stats,
        "trending_topics": build_trending_topics(articles),
        "articles": meta,
    }
    # Atomic write: tmp + rename so a crash mid-write cannot leave the
    # index half-written and break every client that polls it.
    tmp = meta_path.with_suffix(meta_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, meta_path)
    meta_kb = meta_path.stat().st_size // 1024
    print(f"[build] articles.json {meta_kb} KB, {len(articles)} articles")

    # Slim payload for the homepage (docs/js/index.js) — everything the list
    # view / search / AI panel needs, but without the heavy per-article fields
    # (key_sentences 31%, entities 10%, url 10%, content_quality 6% …), which
    # roughly halves the transfer vs articles.json. graph.html / entities.html
    # also read this file and only need id/title/source/date/category, so the
    # extra fields are a superset of their old schema. index.js checks for
    # `summary` + top-level `sources` before trusting it (falls back to
    # articles.json against a stale copy from an older build).
    index_path = DATA_DIR / "articles_index.json"
    index_payload = {
        "schema_version": 2,
        "display_window_hours": payload.get('display_window_hours', 24),
        "retention_window_hours": payload.get('retention_window_hours', 30),
        "updated": payload["updated"],
        "sources": source_stats,
        "trending_topics": payload["trending_topics"],
        "articles": [project_article(a) for a in articles],
    }
    tmp = index_path.with_suffix(index_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(index_payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, index_path)
    print(f"[build] articles_index.json {index_path.stat().st_size // 1024} KB")
    commit_feed_http_cache(articles, data_dir=DATA_DIR)

    dropped = _prune_stale_content(active_ids={a["id"] for a in articles})
    print(
        f"[build] content/ {content_stats['written']} written, "
        f"{content_stats['unchanged']} unchanged, {content_stats['reused']} reused, "
        f"{content_stats['minimal']} minimal, {content_stats['deduped']} deduped, {dropped} pruned"
    )


def _write_build_status(status: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "build_status.json"
    payload = {
        "updated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT"),
        "steps": status,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _write_timeout_build_status(saved: bool) -> None:
    status = dict(_build_status)
    status["build"] = {
        "ok": False,
        "error": "Build timed out after core save" if saved else "Build timed out before core save",
    }
    _write_build_status(status)


def _minimal_content(article: dict) -> str:
    """Last-resort readable content so every active article has a sidecar."""
    title = html_escape(article.get("title") or "未能擷取全文")
    url = html_escape(article.get("url") or "#", quote=True)
    source = html_escape(article.get("source") or "")
    summary = html_escape(article.get("summary") or "").replace("\n", "<br>")
    summary_html = f"<p>{summary}</p>" if summary else ""
    return (
        f"<p><strong>{title}</strong></p>"
        f"{summary_html}"
        f"<p>暫時未能從{source or '來源'}擷取全文。</p>"
        f'<p><a href="{url}" target="_blank" rel="noopener">閱讀原文</a></p>'
    )


def _canonical_image_url(url: str | None) -> str:
    if not url:
        return ""
    absolute = urljoin("https://dllmdllm.github.io/rss-news/", str(url).strip())
    absolute, _ = urldefrag(absolute)
    return absolute


def _images_match(url_a: str | None, url_b: str | None) -> bool:
    if not url_a or not url_b:
        return False
    return _canonical_image_url(url_a) == _canonical_image_url(url_b)


def remove_duplicate_leading_thumbnail(content: str, thumbnail: str | None) -> tuple[str, bool]:
    """Drop the first inline image when it duplicates the article thumbnail."""
    if not content or not thumbnail or "<img" not in content:
        return content, False
    soup = BeautifulSoup(content, "html.parser")
    first_img = soup.find("img")
    if not first_img:
        return content, False
    # Only a genuinely leading image may be represented by the separate hero.
    # Removing the first image after editorial text would move it out of order.
    preceding_text = ''.join(str(node) for node in first_img.previous_elements
                             if getattr(node, 'name', None) is None)
    if preceding_text.strip():
        return content, False
    first_url = first_img.get("src") or first_img.get("data-src") or first_img.get("data-original")
    if not _images_match(first_url, thumbnail):
        return content, False
    figure_parent = first_img.find_parent("figure")
    # Preserve the editorial figure as a unit. The reader hides its separate
    # hero when the first body figure already supplies that image and caption.
    if figure_parent and figure_parent.get_text(strip=True):
        return content, False
    first_img.decompose()
    if figure_parent is not None and not figure_parent.get_text(strip=True) and not figure_parent.find(["img", "video", "audio"]):
        figure_parent.decompose()
    return str(soup), True


def _needs_body(article: dict) -> bool:
    fallback = (article.get("content_quality") or {}).get("fallback", "")
    return not article.get("content") or fallback.startswith("rss-") or fallback == "minimal"


def _verified_prior_body(article: dict, previous: dict | None):
    """The previous build's verified full body for the same identity, or None."""
    if not previous or not article.get("url") or identity_key(previous) != identity_key(article):
        return None
    record = _load_old_content_record(article["id"])
    quality = (record or {}).get("quality") or {}
    # Length alone cannot prove full text. Legacy unknown/reused records
    # and RSS bodies must never acquire verified-full provenance.
    if (not record or not record.get("content") or quality.get("fallback") != "none" or
            text_status(dict(previous, content=record['content'], content_quality=quality)) not in {'available', 'withdrawn'}):
        return None
    actual = hashlib.sha256(record['content'].encode('utf-8')).hexdigest()
    if any(expected and expected != actual for expected in
           (record.get('content_hash'), previous.get('content_hash'))):
        return None
    return record, quality


def _restore_body(article: dict, previous: dict, record: dict, quality: dict) -> None:
    article["content"] = record["content"]
    bind_current_body_hash(article)
    article["content_quality"] = dict(quality)
    article["thumbnail"] = previous.get("thumbnail")
    if record.get('content_capture'):
        article['content_capture'] = record['content_capture']
    article["body_status"] = "available"


def _hydrate_verified_bodies(articles: list, old_articles: list) -> int:
    """Before scraping, reuse the previous build's verified full bodies.

    Feeds re-list articles that were already scraped. Without this every
    re-listed article re-entered the per-source scrape queue still labelled
    'pending-budget', took the slots first and new articles starved (am730:
    351 of 391 rows mislabelled, 2026-12-11 review). Restored rows are only
    refreshed with slots left after missing bodies (scrape.scrape_all).
    """
    old_by_id = {a["id"]: a for a in old_articles}
    restored = 0
    for article in articles:
        # A budget deferral is not a fetch attempt: it must not leave a
        # "latest attempt failed" notice on a stored full body.
        if (article.get("content_retention") or {}).get("latest_fallback") == "rss-budget":
            article.pop("content_retention", None)
        if not _needs_body(article):
            continue
        previous = old_by_id.get(article["id"])
        verified = _verified_prior_body(article, previous)
        if not verified:
            continue
        _restore_body(article, previous, *verified)
        retention = previous.get("content_retention") or {}
        if retention.get("latest_error") and retention.get("latest_fallback") != "rss-budget":
            # The latest real attempt is still the failed one.
            article["content_retention"] = dict(retention)
        article["_refresh_body"] = True
        restored += 1
    return restored


_STICKY_DENIALS = {"rss-blocked", "rss-tls-error", "rss-unsafe-url"}


def _carry_known_denials(articles: list, old_articles: list) -> int:
    """Remember a refused article page across builds.

    Feed rows are rebuilt every cycle, so a denial recorded on last build's
    row never reached scrape's cache check and the same refused page was
    requested again every 20 minutes. For the public WordPress API sources
    an origin error counts too: 法庭線 answered HTTP 520 to ~1,150 requests a
    day while its API already supplies the body (2026-12-11 review).
    """
    old_by_id = {a["id"]: a for a in old_articles}
    carried = 0
    for article in articles:
        if not _needs_body(article) or article.get("body_status") == "available":
            continue
        previous = old_by_id.get(article["id"])
        if (not previous or previous.get("body_status") != "failed" or not previous.get("scrape_error")
                or identity_key(previous) != identity_key(article)):
            continue
        fallback = (previous.get("content_quality") or {}).get("fallback", "")
        wordpress = article.get("collection_method") == "wordpress-public-posts"
        if fallback in _STICKY_DENIALS or (wordpress and fallback == "rss-http-error"):
            article["_known_denial"] = (fallback, previous["scrape_error"])
            carried += 1
    return carried


def _retain_verified_content(articles: list, old_articles: list) -> None:
    """Select same-URL verified bodies before translation/analysis and saving."""
    old_by_id = {a["id"]: a for a in old_articles}
    for article in articles:
        if not _needs_body(article):
            continue
        fallback = (article.get("content_quality") or {}).get("fallback", "")
        previous = old_by_id.get(article["id"])
        verified = _verified_prior_body(article, previous)
        if not verified:
            continue
        record = verified[0]
        _restore_body(article, previous, *verified)
        if fallback == "rss-budget":
            # Not attempted this cycle: nothing failed, nothing to disclose.
            article.pop("content_retention", None)
            continue
        article["content_retention"] = {
            "scraped_at": (record.get('content_capture') or {}).get('observed_at') or record.get("scraped_at"),
            "latest_fallback": fallback or "unavailable",
            "latest_error": article.get("scrape_error"),
        }


def _prepare_article_media(article):
    omitted = repair_inline_images(article)
    if omitted:
        soup = BeautifulSoup(article.get('content') or '', 'html.parser')
        if not soup.get_text(strip=True) and not soup.find('img'):
            previous = article.get('content_quality') or {}
            article['content'] = _minimal_content(article)
            article['content_quality'] = content_quality(article['content'], source=article.get('source', ''), fallback='minimal')
            for key in ('origin', 'completeness', 'omitted_invalid_images'):
                if key in previous:
                    article['content_quality'][key] = previous[key]
            if article.get('content_hash'):
                article['content_hash'] = hashlib.sha256(article['content'].encode('utf-8')).hexdigest()
    repair_thumbnail(article)


def _finalize_article_body(a):
    """Use the same idempotent reader body before AI and before serialization."""
    original = a.get('content')
    expected = a.get('content_hash')
    if original and expected and hashlib.sha256(original.encode('utf-8')).hexdigest() != expected:
        raise ValueError('body hash mismatch before preparation: ' + a['id'])
    evidence, keys = a.get('summary_evidence'), a.get('key_sentences')
    _prepare_article_media(a)
    flags = a.setdefault('_content_write_flags', {})
    content = a.get('content')
    old_record = _load_old_content_record(a['id'])
    # 正常 scrape 成功嘅文章，content_quality 已由 scrape.py 寫低咗真正嘅
    # fallback 標籤（多數係 "none"）——之前呢度寫死 "unknown"，一經
    # remove_duplicate_leading_thumbnail 重算 quality 就會覆蓋走原標籤，
    # 令大半 source 喺數據入面睇落好似「不明 fallback」，審計時全部誤鳴。
    fallback = (a.get('content_quality') or {}).get('fallback') or 'unknown'
    if not content:
        content = old_record.get('content') if old_record else None
        if content and any(digest and digest != hashlib.sha256(content.encode('utf-8')).hexdigest()
                           for digest in (expected, old_record.get('content_hash'))):
            raise ValueError('retained body hash mismatch before preparation: ' + a['id'])
        if not content:
            content = _minimal_content(a)
            flags['minimal'] = True
            fallback = 'minimal'
        else:
            flags['reused'] = True
            fallback = 'reused'
        a['content'] = content
        a['content_quality'] = content_quality(content, source=a.get('source', ''), fallback=fallback)
    # Exact source-verified boilerplate (src/boilerplate.py), before the
    # hero dedupe so a removed stamp can no longer hide a leading duplicate.
    content, was_cleaned = strip_known_boilerplate(content, a.get('source', ''))
    if was_cleaned:
        flags['cleaned'] = True
    content, was_deduped = remove_duplicate_leading_thumbnail(content, a.get('thumbnail'))
    if was_deduped:
        flags['deduped'] = True
    if was_deduped or was_cleaned:
        # An RSS fallback can contain only the hero image. Removing that
        # duplicate must not publish an empty sidecar.
        remainder = BeautifulSoup(content, "html.parser")
        if not remainder.get_text(strip=True) and not remainder.find(["img", "video", "audio"]):
            content = _minimal_content(a)
            flags['minimal'] = True
            fallback = "minimal"
        a["content"] = content
        previous_quality = a.get('content_quality') or {}
        a["content_quality"] = content_quality(
            content,
            source=a.get("source", ""),
            fallback=fallback,
        )
        for key in ('origin', 'completeness', 'omitted_invalid_images'):
            if key in previous_quality:
                a['content_quality'][key] = previous_quality[key]
    if a['content'] != original or not a.get('content_hash'):
        # Rebind only an intentional transform of the checked original bytes.
        # Keep literal support only when it still verifies against this body;
        # never relabel an unchanged corrupt cache as a successful extraction.
        verified = validate_summary_evidence(a, evidence)
        verified_keys = _normalise_key_sentences(keys, a)
        bind_current_body_hash(a)
        a['summary_evidence'] = verified
        a['summary_evidence_status'] = 'available' if verified else 'unavailable'
        a['key_sentences'] = verified_keys
        a['key_sentences_content_hash'] = a['content_hash']
    classify_content(a)
    return flags


def _write_content_sidecars(articles: list) -> dict[str, int]:
    _retain_verified_content(articles, _load_old_articles())
    written = unchanged = reused = minimal = deduped = 0
    for a in articles:
        flags = _finalize_article_body(a)
        reused += 'reused' in flags
        minimal += 'minimal' in flags
        deduped += 'deduped' in flags
        content = a['content']
        old_record = _load_old_content_record(a['id'])
        fallback = (a.get('content_quality') or {}).get('fallback') or 'unknown'
        if (a.get('summary_format') in (1, 2) and
                analysis_input_hash(a, version=a.get('analysis_version')) != a.get('analysis_input_hash')):
            raise ValueError('analysis input changed before publication: ' + a['id'])
        cpath = CONTENT_DIR / f"{a['id']}.json"
        quality = a.get("content_quality") or {}
        if not quality and old_record:
            quality = old_record.get("quality") or {}
        if not quality:
            quality = content_quality(
                content,
                source=a.get("source", ""),
                fallback=fallback,
            )
        a["content_quality"] = quality
        provenance = update_provenance(a, old_record, now=datetime.now(timezone.utc).isoformat())
        a['key_sentences'] = _normalise_key_sentences(a.get('key_sentences'), a)
        a['key_sentences_content_hash'] = a.get('content_hash')
        a["summary_evidence"] = validate_summary_evidence(a, a.get("summary_evidence"))
        a["summary_evidence_status"] = "available" if a["summary_evidence"] else "unavailable"
        # Skip rewriting identical files to keep git diffs minimal and
        # avoid pointless disk churn on every build.
        if cpath.exists():
            try:
                old = json.loads(cpath.read_text(encoding="utf-8"))
            except Exception:
                old = None
            if (
                isinstance(old, dict)
                and old.get("version") == CONTENT_SCHEMA_VERSION
                and old.get("content") == content
                and old.get("quality", {}) == quality
                and (all(old.get(key) == value for key, value in provenance.items())
                     or (not old.get("content_hash") and not a.get("fetched_at")))
                and old.get("scrape_error") == a.get("scrape_error")
            ):
                unchanged += 1
                continue
        new_bytes = json.dumps(
            {
                "version": CONTENT_SCHEMA_VERSION,
                "content": content,
                "scraped_at": ((a.get("content_retention") or {}).get("scraped_at")
                               if a.get("content_retention") else
                               old_record.get("scraped_at") if old_record and old_record.get("content") == content
                               else datetime.now(timezone.utc).isoformat()),
                "quality": quality,
                **provenance,
                "scrape_error": a.get("scrape_error"),
                "content_retention": a.get("content_retention"),
                "content_capture": a.get("content_capture"),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        tmp = cpath.with_suffix(cpath.suffix + ".tmp")
        tmp.write_bytes(new_bytes)
        os.replace(tmp, cpath)
        written += 1

    return {
        "written": written,
        "unchanged": unchanged,
        "reused": reused,
        "minimal": minimal,
        "deduped": deduped,
    }


def _prune_stale_content(*, active_ids: set[str]) -> int:
    dropped = 0
    for old_file in CONTENT_DIR.glob("*.json"):
        if old_file.stem not in active_ids:
            old_file.unlink()
            dropped += 1
    return dropped


def _write_rss(articles: list):
    """Emit data/feed.xml — RSS 2.0 of latest articles."""
    top = articles[:50]  # keep feed small
    now_rfc822 = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    items = []
    for a in top:
        try:
            dt = datetime.fromisoformat(a["date"])
            pub = dt.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        except Exception:
            pub = now_rfc822
        summary = (a.get("summary") or "").replace("\n", " ").strip()
        desc = xml_escape(f"[{a.get('source','')}] {summary}".strip())
        items.append(
            f"<item>"
            f"<title>{xml_escape(a.get('title',''))}</title>"
            f"<link>{xml_escape(a.get('url',''))}</link>"
            f"<guid isPermaLink=\"false\">{a['id']}</guid>"
            f"<category>{xml_escape(a.get('category',''))}</category>"
            f"<pubDate>{pub}</pubDate>"
            f"<description>{desc}</description>"
            f"</item>"
        )
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        '<title>News Pulse</title>'
        '<link>https://github.com/</link>'
        '<description>Aggregated Hong Kong news</description>'
        f'<lastBuildDate>{now_rfc822}</lastBuildDate>'
        + "".join(items)
        + '</channel></rss>'
    )
    feed_path = DATA_DIR / "feed.xml"
    tmp = feed_path.with_suffix(feed_path.suffix + ".tmp")
    tmp.write_text(rss, encoding="utf-8")
    os.replace(tmp, feed_path)


def _load_old_articles() -> list:
    """Load previous articles.json as a full list fallback."""
    path = DATA_DIR / "articles.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("articles", [])
    except Exception:
        return []


def _load_old_content_record(article_id: str) -> dict | None:
    """Read previously saved content/{id}.json as a dict if still on disk."""
    path = CONTENT_DIR / f"{article_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def _apply_fallback_summaries(articles: list, old_articles: list) -> list:
    """For articles that failed AI analysis this run, restore from previous build."""
    old = {
        a["id"]: a
        for a in old_articles
        if (a.get("summary") or a.get('summary_format') in (1, 2) and a.get('summary_status') == 'limited')
        and not looks_like_prompt_schema_summary(a.get("summary", ""))
    }
    restored = 0
    structured_normalisers = {
        "entities":        _normalise_entities,
        "key_sentences":   _normalise_key_sentences,
        "upcoming_events": _normalise_upcoming_events,
    }
    for a in articles:
        if not a.get("summary") and a["id"] in old and not (a.get("summary_format") in (1, 2) and a.get("summary_status") == "limited"):
            src = old[a["id"]]
            if not _same_cached_input(src, a):
                continue
            a["analysis_input_hash"] = src["analysis_input_hash"]
            a["analysis_version"] = src["analysis_version"]
            for field in ("summary", "score", "tags", "sentiment", "topic", "event_type"):
                if src.get(field) is not None:
                    a[field] = src[field]
            for field, normaliser in structured_normalisers.items():
                if src.get(field) is not None:
                    a[field] = normaliser(src[field], a) if field == 'key_sentences' else normaliser(src[field])
            a["summary_evidence"] = validate_summary_evidence(a, src.get("summary_evidence"))
            if src.get("summary_format") not in (1, 2):
                a["summary_status"] = "legacy"
            for field in ('summary_points', 'summary_format', 'summary_status'):
                if field in src:
                    a[field] = src[field]
            restored += 1
    if restored:
        print(f"[build] Restored {restored} summaries from previous articles.json")
    return articles


def _merge_missing_sources(articles: list, old_articles: list, source_stats: dict) -> list:
    """Merge every still-active record; a bounded batch is not a deletion list."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=ARTICLE_MAX_AGE_HOURS)
    articles = reconcile(articles, old_articles)
    previous_by_id = {a['id']: a for a in old_articles}
    for article in articles:
        previous = previous_by_id.get(article['id']) or {}
        if previous.get('body_status') == 'pending-budget':
            article['body_status'] = 'pending-budget'
    existing_keys = {identity_key(a) for a in articles}
    old_by_source: dict[str, list] = defaultdict(list)
    for a in old_articles:
        old_by_source[a["source"]].append(a)

    existing_ids = {a["id"] for a in articles}
    added_by_source: dict[str, int] = defaultdict(int)
    for source, old_arts in old_by_source.items():
        for a in old_arts:
            if a["id"] in existing_ids or identity_key(a) in existing_keys:
                continue
            date_str = a.get("date")
            if not date_str:
                continue
            try:
                dt = datetime.fromisoformat(date_str)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            # A future date never ages out of the window (see
            # fetch._exclude_future_rows); do not carry such a row forward.
            if dt <= cutoff or dt > datetime.now(timezone.utc) + FUTURE_DATE_TOLERANCE:
                continue
            # Hydrate content from previous build so scrape_all can skip it.
            # articles.json no longer stores `content` inline (split into
            # docs/data/content/*.json), so the key is usually absent here —
            # ensure it's explicitly present (None) even if hydration misses,
            # so downstream code that does `a["content"]` doesn't KeyError.
            a = dict(a)
            if not a.get("content"):
                record = _load_old_content_record(a["id"])
                if record and record.get("content"):
                    a["content"] = record["content"]
                else:
                    a["content"] = None
            # A feed 304 is a source observation, not a fresh observation of
            # every retained article (some are already absent from that feed).
            articles.append(a)
            existing_ids.add(a["id"])
            existing_keys.add(identity_key(a))
            added_by_source[source] += 1

    if added_by_source:
        total = sum(added_by_source.values())
        print(f"[build] Retained {total} in-window articles from {len(added_by_source)} sources")
        for src, n in added_by_source.items():
            # source_stats can be {} entirely (fetch_all's outer 150s
            # timeout fires before any per-feed bookkeeping runs) — gating
            # on `if src in source_stats` used to silently drop every
            # restored source's stats in that case, leaving
            # articles_index.json's "sources" object empty even though the
            # article grid was fully repopulated from old_articles
            # (2026-07-21 audit finding). setdefault() so an entry always
            # gets created.
            entry = source_stats.setdefault(src, {
                "category": (old_by_source[src][0].get("category") if old_by_source[src] else ""),
                "count": 0,
                "error": "restored from previous build (source missing this run)",
                "not_modified": False,
            })
            entry["restored"] = n
            entry["effective_count"] = entry.get("count", 0) + n
    for src, stats in source_stats.items():
        stats.setdefault("effective_count", stats.get("count", 0) + stats.get("restored", 0))
    return articles


_core_saved = False   # sentinel: True once save_json() completes
_build_status = {}
_TLOG = ROOT / "build_timing.log"


def _tlog(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).strftime('%H:%M:%S')} {msg}"
    print(line)
    try:
        with _TLOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


CORE_BUDGET_SECONDS = 740  # Reserve 110s inside the global 850s cap for core save.


async def main():
    global _core_saved, _build_status
    _tlog("=== build start ===")
    t0 = time.monotonic()
    _build_status = {}
    build_status = _build_status
    # _build_status is reset every call above; _core_saved wasn't — it only
    # ever went False→True and stayed True forever after the first
    # successful save. Harmless under the one-process-per-cron-invocation
    # model this repo actually runs under, but a real re-entrancy bug for
    # any future caller (a test, a retry wrapper) that invokes main() more
    # than once in the same process (2026-07-21 audit finding).
    _core_saved = False

    def mark_step(name: str, ok: bool = True, error: str = "", seconds: float | None = None, **details) -> None:
        row = {"ok": ok}
        row.update(details)
        if error:
            row["error"] = error
        if seconds is not None:
            row["seconds"] = round(seconds, 1)
        build_status[name] = row

    old_articles = _load_old_articles()
    articles = None
    source_stats = {}
    analysis_counts = {"answered": 0, "applied": 0}
    # Before the first AI call (title translation runs inside fetch): after a
    # quota/auth/region refusal, skip AI until the hourly probe is due.
    ai_provider = provider_fingerprint()
    ai_skipped = ai_gate(now=datetime.now(timezone.utc), provider=ai_provider) if LLM_API_KEY else ""
    if ai_skipped:
        open_llm_circuit(ai_skipped)
        _tlog(f"AI skipped until the hourly probe: {ai_skipped}")

    async def core_step(factory, limit):
        remaining = CORE_BUDGET_SECONDS - (time.monotonic() - t0)
        if remaining <= 0:
            raise TimeoutError("core enrichment budget exhausted")
        return await asyncio.wait_for(factory(), timeout=min(limit, remaining))

    def save_core():
        global _core_saved
        nonlocal articles
        articles = _apply_fallback_summaries(articles, old_articles)
        _ensure_analysis_defaults(articles)
        articles = annotate_ai_features(cluster_articles(detect_duplicates(articles)))
        articles.sort(key=lambda x: x.get("date", ""), reverse=True)
        save_json(articles, source_stats)
        _core_saved = True


    try:
        try:
            sync_watch_keywords_from_vault()
        except Exception as exc:
            _tlog(f"watch_keywords vault sync: {exc!r}")

        # Google Trends（香港）熱門字，跟呢個 build 一齊 sync（~20 分鐘一次，
        # 2026-07-21，用戶要求自動加入 keyword 監控；實測 Google 個 feed 本身
        # 10-30 分鐘就轉一次，所以跟主 pipeline 頻率、冇再淨係每日一次）。
        # 20s cap——fetch 失敗/逾時就用返舊 config，唔會阻住之後嘅 fetch/scrape
        # 步驟。
        try:
            await core_step(sync_trending_keywords, 20)
        except (asyncio.TimeoutError, TimeoutError):
            _tlog("trends sync timed out — keeping existing config")
        except Exception as exc:
            _tlog(f"trends sync: {exc!r}")

        # --- fetch (hard cap 150s) ---
        t = time.monotonic()
        _tlog("fetch start")
        try:
            articles, source_stats = await core_step(fetch_all, 150)
            mark_step("fetch", seconds=time.monotonic() - t)
        except (asyncio.TimeoutError, TimeoutError):
            _tlog("fetch timed out — falling back to old articles")
            articles, source_stats = [], {}
            mark_step("fetch", ok=False, error="timeout", seconds=time.monotonic() - t)
        _tlog(f"fetch done {time.monotonic()-t:.1f}s ({len(articles)} articles)")

        articles = _merge_missing_sources(articles, old_articles, source_stats)
        restored = _hydrate_verified_bodies(articles, old_articles)
        denied = _carry_known_denials(articles, old_articles)
        if restored or denied:
            _tlog(f"before scrape: reused {restored} verified bodies, {denied} known denials")

        # --- retranslate (hard cap 45s) ---
        t = time.monotonic()
        _tlog(f"retranslate start ({len(articles)} articles after merge)")
        try:
            await core_step(lambda: retranslate_english_titles(articles), 45)
            mark_step("retranslate", seconds=time.monotonic() - t)
        except (asyncio.TimeoutError, TimeoutError):
            _tlog("retranslate timed out — skipping")
            mark_step("retranslate", ok=False, error="timeout", seconds=time.monotonic() - t)
        except Exception as exc:
            _tlog(f"retranslate error: {exc!r}")
            mark_step("retranslate", ok=False, error=repr(exc), seconds=time.monotonic() - t)
        _tlog("retranslate done")

        # --- scrape (internal 240s cap; outer cap 255s) ---
        t = time.monotonic()
        _tlog("scrape start")
        try:
            articles = await core_step(lambda: scrape_all(articles), 255)
            mark_step("scrape", seconds=time.monotonic() - t)
        except (asyncio.TimeoutError, TimeoutError):
            _tlog("scrape outer timeout — using partial")
            mark_step("scrape", ok=False, error="timeout", seconds=time.monotonic() - t)
        _tlog(f"scrape done {time.monotonic()-t:.1f}s")

        _retain_verified_content(articles, old_articles)

        for article in articles:
            _finalize_article_body(article)
            if (article.get('content_quality') or {}).get('fallback') == 'minimal':
                article['_paid_enrichment_deferred'] = True
        # Pure boundaries before any paid enrichment. Existing strict snapshot
        # validation still checks final metadata/sidecars before publication.
        media_inventory(articles)

        # --- translate English source bodies (hard cap 90s) ---
        # Must run before analyse: analyse's key_sentences are quoted verbatim
        # from article["content"], and the frontend highlights those quotes by
        # substring match against the displayed body — translating content after
        # analyse would leave English key_sentences that can never match a
        # now-Chinese body. Only ~7-14 articles/build come from ENGLISH_SOURCES,
        # cached by article id so an article scraped many builds in a row (its
        # 30h RSS window) is translated once, not re-billed every 20 minutes.
        t = time.monotonic()
        _tlog("translate start")
        try:
            result = await core_step(lambda: translate_english_content(articles), 90)
            if isinstance(result, dict):
                mark_step('translate', ok=bool(result.get('ok')), error='' if result.get('ok') else 'translation incomplete; original content retained',
                          seconds=time.monotonic() - t, **{k:v for k,v in result.items() if k != 'ok'})
            else:
                mark_step("translate", seconds=time.monotonic() - t)
        except (asyncio.TimeoutError, TimeoutError):
            _tlog("translate timed out — using partial (untranslated) content")
            mark_step("translate", ok=False, error="timeout 90s", seconds=time.monotonic() - t)
        except Exception as exc:
            _tlog(f"translate: {exc!r}")
            mark_step("translate", ok=False, error=repr(exc), seconds=time.monotonic() - t)
        _tlog(f"translate done {time.monotonic()-t:.1f}s")

        # --- analyse (up to 280s, bounded by the shared 740s core budget) ---
        # Preserve completed analyses and save before optional enrichments.
        # Restore exact-input prior output before admission, so a torn cache
        # does not turn already-published results into new paid work.
        backlog = {a['id'] for a in old_articles if not a.get('summary')}
        for article in articles:
            article['_analysis_backlog'] = article['id'] in backlog
        _apply_fallback_summaries(articles, old_articles)
        t = time.monotonic()
        _tlog("analyse start")
        with collect_analysis_statistics() as stats:
            try:
                articles = await core_step(lambda: analyse_all(articles), 280)
                mark_step("analyse", seconds=time.monotonic() - t, statistics=stats.snapshot())
            except (asyncio.TimeoutError, TimeoutError):
                _tlog("analyse timed out — using partial")
                _ensure_analysis_defaults(articles)
                mark_step("analyse", ok=False, error="timeout", seconds=time.monotonic() - t, statistics=stats.snapshot())
            snapshot = stats.snapshot()
            analysis_counts = {"answered": snapshot.get("http_status", {}).get("200", 0),
                               "applied": snapshot["results"]["applied"]}
            print('[analyse-statistics] ' + json.dumps(snapshot, sort_keys=True))
        _tlog(f"analyse done {time.monotonic()-t:.1f}s")

        _tlog("save_json start")
        save_core()
        _tlog(f"save_json done — total-core {time.monotonic()-t0:.1f}s")

    except asyncio.CancelledError:
        # wait_for cancels main before raising TimeoutError. Persist only a
        # fetched/merged batch; if fetch never completed, keep existing files.
        if articles is not None and not _core_saved:
            save_core()
        raise

    t = time.monotonic()
    _tlog("panel_digest start")
    try:
        await run_media_qa(articles)
        mark_step("media_qa", seconds=time.monotonic() - t)
        await asyncio.wait_for(notify_media_qa(), timeout=30)
    except Exception as exc:
        _tlog(f"media_qa: {exc!r}")
        mark_step("media_qa", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    t = time.monotonic()
    try:
        paid_cohort = [a for a in articles if not a.get('_paid_enrichment_deferred')]
        await asyncio.wait_for(generate_panel_digests(paid_cohort), timeout=200)
        mark_step("panel_digest", seconds=time.monotonic() - t)
    except Exception as exc:
        _tlog(f"panel_digest: {exc!r}")
        mark_step("panel_digest", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _tlog(f"panel_digest done {time.monotonic()-t:.1f}s")

    t = time.monotonic()
    _tlog("embed start")
    try:
        # compute_embeddings is now a native coroutine that runs the actual
        # model load + encode in a subprocess (src/embed_worker.py) and
        # kills it on its own internal timeout — no run_in_executor needed
        # here anymore. This outer wait_for is just a backstop for anything
        # unexpected before that internal kill logic engages (2026-07-21
        # audit finding: cancelling a run_in_executor future used to NOT
        # stop the underlying thread, and asyncio.run()'s own cleanup phase
        # blocks on it anyway — a subprocess can be genuinely killed).
        await asyncio.wait_for(
            compute_embeddings(articles, data_dir=DATA_DIR),
            timeout=180,
        )
        mark_step("embed", seconds=time.monotonic() - t)
    except (asyncio.TimeoutError, TimeoutError):
        _tlog("embed timed out — keeping previous embeddings")
        mark_step("embed", ok=False, error="timeout 180s", seconds=time.monotonic() - t)
    except Exception as exc:
        _tlog(f"embed: {exc!r}")
        mark_step("embed", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _tlog(f"embed done {time.monotonic()-t:.1f}s")

    t = time.monotonic()
    try:
        await asyncio.wait_for(send_breaking_alerts(articles), timeout=60)
        mark_step("breaking_alert", seconds=time.monotonic() - t)
    except Exception as exc:
        _tlog(f"breaking_alert: {exc!r}")
        mark_step("breaking_alert", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _tlog(f"breaking done {time.monotonic()-t:.1f}s")

    if SLOW_KEYWORD_ALERTS_ENABLED:
        t = time.monotonic()
        try:
            await asyncio.wait_for(send_keyword_alerts(articles), timeout=30)
            mark_step("keyword_alert", seconds=time.monotonic() - t)
        except Exception as exc:
            _tlog(f"keyword_alert: {exc!r}")
            mark_step("keyword_alert", ok=False, error=repr(exc), seconds=time.monotonic() - t)
        _tlog(f"keyword done {time.monotonic()-t:.1f}s")

    t = time.monotonic()
    try:
        await asyncio.wait_for(check_source_health(source_stats), timeout=30)
        mark_step("source_health", seconds=time.monotonic() - t)
    except Exception as exc:
        _tlog(f"source_health: {exc!r}")
        mark_step("source_health", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _tlog(f"source_health done {time.monotonic()-t:.1f}s")

    t = time.monotonic()
    _tlog("entity_digest start")
    try:
        await asyncio.wait_for(generate_entity_digests(paid_cohort), timeout=120)
        mark_step("entity_digest", seconds=time.monotonic() - t)
    except Exception as exc:
        _tlog(f"entity_digest: {exc!r}")
        mark_step("entity_digest", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _tlog(f"entity_digest done {time.monotonic()-t:.1f}s — total {time.monotonic()-t0:.1f}s")

    # AI provider health runs after the last AI stage, so a quota/auth failure
    # in any of them (the client's circuit is process-wide) is reported. The
    # reason is a short machine code, never provider text.
    t = time.monotonic()
    succeeded, failed = llm_response_counts()
    observation = observe_ai_health(configured=bool(LLM_API_KEY), circuit_reason=llm_circuit_reason(),
                                    succeeded=succeeded, failed=failed, probed=not ai_skipped,
                                    provider=ai_provider, **analysis_counts)
    try:
        await asyncio.wait_for(check_ai_health(observation), timeout=30)
        mark_step("ai_health", ok=observation["ok"] is not False, seconds=time.monotonic() - t,
                  responses={"ok": succeeded, "failed": failed},
                  **({"reason": observation["reason"]} if observation["reason"] else {}),
                  **({"unobserved": True} if observation.get("unobserved") else {}))
    except Exception as exc:
        _tlog(f"ai_health: {exc!r}")
        mark_step("ai_health", ok=False, error=repr(exc), seconds=time.monotonic() - t)
    _write_build_status(build_status)


if __name__ == "__main__":
    try:
        asyncio.run(asyncio.wait_for(main(), timeout=850))  # ~14-min hard cap
    except (asyncio.TimeoutError, TimeoutError):
        saved = "after" if _core_saved else "BEFORE"
        print(f"[WARN] Build timed out {saved} core save")
        if _core_saved:
            _write_timeout_build_status(saved=True)
        sys.exit(0 if _core_saved else 1)
