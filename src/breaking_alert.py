"""Detect breaking clusters and send ntfy alerts.

A cluster is "breaking" when ≥3 different sources cover the same story
within a 2-hour window.  State is persisted so repeated builds don't
re-alert for the same cluster.
"""
import asyncio
import html
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from src.article_evidence import source_outlet
from src.event_dates import event_identity

NTFY_URL   = os.getenv("NTFY_URL", "https://oracle-vpn.tailed0df.ts.net:8447").rstrip("/")
NTFY_TOKEN = os.getenv("NTFY_TOKEN", "")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "news-rss")
WORKER_URL         = os.getenv("WORKER_URL", "")
NOTIFY_SECRET      = os.getenv("NOTIFY_SECRET", "")
SITE_BASE          = "https://dllmdllm.github.io/rss-news"

SEED_PATH = Path(__file__).parent.parent / "docs" / "data" / "breaking_alerts.json"
STATE_PATH = Path(os.getenv("RSS_NEWS_BREAKING_STATE", str(Path.home() / "rss-news-state" / "breaking_alerts.json"))).expanduser()
BREAKING_WINDOW_HOURS = 2
BREAKING_MIN_SOURCES  = 3
STATE_TTL_HOURS       = 48   # prune alerted entries older than this


def _load_state() -> dict:
    path = STATE_PATH if STATE_PATH.exists() else SEED_PATH
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("alerted"), dict):
                raise ValueError("invalid breaking state")
            return state
        except Exception as exc:
            # Silent failure here re-alerts every already-notified cluster on
            # next build — log so corrupt state is at least visible.
            print("[breaking] ERROR: state unreadable; refusing to reset dedup")
            raise RuntimeError("breaking state unreadable") from None
    return {"alerted": {}}


def _save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def detect_breaking_clusters(articles: list) -> list[dict]:
    """Return list of dicts for breaking clusters."""
    now    = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=BREAKING_WINDOW_HOURS)

    by_cluster: dict[str, list[dict]] = {}
    for a in articles:
        cid = a.get("cluster_id")
        if not cid or a.get("duplicate_of"):
            continue
        by_cluster.setdefault(cid, []).append(a)

    breaking = []
    for cid, members in by_cluster.items():
        recent = []
        for m in members:
            try:
                dt = datetime.fromisoformat(m.get("date", ""))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt >= cutoff:
                    recent.append(m)
            except Exception:
                pass
        # A topic association is not event corroboration. Require an explicit
        # equivalent event title across independent publisher families.
        events = {}
        for row in recent:
            key = event_identity(row.get('title') or '')
            if key:
                events.setdefault(key, []).append(row)
        candidates = [rows for rows in events.values()
                      if len({source_outlet(m['source']) for m in rows if m.get('source')}) >= BREAKING_MIN_SOURCES]
        if not candidates:
            continue
        for recent in candidates:
            sources = {source_outlet(m["source"]) for m in recent if m.get("source")}
            if len(sources) >= BREAKING_MIN_SOURCES:
                # 揀「best」一定要喺 recent（真正觸發 breaking 嘅新鮮 member）
                # 入面揀，唔可以係 members（cluster 全部歷史，可達
                # ARTICLE_MAX_AGE_HOURS ~30h）——否則個 headline/連結有機會
                # 嚟自一篇舊文，同真正令個 cluster 變 breaking 嘅新報導對唔上
                # （2026-07-21 audit finding）。
                best = max(recent, key=lambda m: (m.get("score") or 0, m.get("date") or ""))
                breaking.append({
                    "cid":        cid,
                    "headline":   best.get("title", ""),
                    "sources":    sorted(sources),
                    "score":      best.get("score") or 0,
                    "date":       best.get("date") or "",
                    "article_id": best.get("id", ""),
                    "url":        best.get("url") or "",
                    "thumbnail":  best.get("thumbnail") or "",
                    # breaking alert 跑喺 analyse 之後，best 已有 AI 摘要——
                    # 帶埋落通知度俾 _format_alert_text 出 bullet points。
                    "summary":    best.get("summary") or "",
                })
    return breaking


async def _send_worker_push(session: aiohttp.ClientSession, headline: str, article_id: str) -> None:
    if not WORKER_URL or not NOTIFY_SECRET:
        return
    url = f"{SITE_BASE}/article.html?id={article_id}"
    try:
        async with session.post(
            f"{WORKER_URL}/notify",
            headers={"Authorization": f"Bearer {NOTIFY_SECRET}"},
            json={"title": "🔴 突發新聞", "body": headline[:120], "url": url},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            body = await resp.text()
            print(f"[breaking] Worker push: {resp.status} {body}")
    except Exception as exc:
        print(f"[breaking] Worker push failed: {exc!r}")


_LINK_RE = re.compile(r'<a\s+[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_TAG_RE  = re.compile(r"<[^>]+>")
_URL_RE  = re.compile(r"https?://[^\s)]+")


def _html_to_text(text: str) -> str:
    """Convert the formatters' Telegram-style HTML to ntfy plain text.

    ``<a href="URL">label</a>`` becomes ``label (URL)`` so the link stays
    tappable in the ntfy app; every other tag is stripped and HTML
    entities are unescaped. Centralised here so all four alert modules
    keep producing the same markup they always have.
    """
    text = _LINK_RE.sub(lambda m: f"{m.group(2)} ({m.group(1)})", text)
    text = _TAG_RE.sub("", text)
    return html.unescape(text)


async def _send_ntfy(session: aiohttp.ClientSession, text: str, photo_url: str = "",
                     priority: int = 3) -> int:
    """Publish one message to the ntfy topic as JSON; returns the HTTP status.

    A 2xx response only counts as delivered when ntfy returns the stored
    message object (with an ``id``) — anything else raises, mirroring the
    old Telegram ``ok`` acknowledgement check. ``photo_url`` becomes the
    ntfy ``attach`` field (external URL, previewed inline by the apps),
    and the first URL in the text becomes the notification ``click``
    target. Callers gate on NTFY_TOKEN being configured, same as they
    used to gate on the Telegram token.
    """
    message = _html_to_text(text)
    payload: dict = {"topic": NTFY_TOPIC, "message": message, "priority": priority}
    if photo_url:
        payload["attach"] = photo_url
    url_match = _URL_RE.search(message)
    if url_match:
        payload["click"] = url_match.group(0)
    if not NTFY_TOKEN:
        raise RuntimeError("NTFY_TOKEN missing; notification not delivered")
    for attempt in range(3):
        try:
            async with session.post(
                NTFY_URL,
                headers={"Authorization": f"Bearer {NTFY_TOKEN}",
                         "Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=5, ceil_threshold=10),
            ) as resp:
                status = resp.status
                if 200 <= status < 300:
                    acknowledgement = await resp.json(content_type=None)
                    if not acknowledgement.get("id"):
                        raise RuntimeError("ntfy did not acknowledge delivery")
                    return status
                if status not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                    return status
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == 2:
                raise RuntimeError("ntfy transport failed after 3 attempts") from None
        await asyncio.sleep(5)


def _format_alert_text(b: dict) -> str:
    """🔴 標題 + AI 摘要 bullets + 來源。摘要每點 ≤10 字（analyse prompt 保證），
    最多 5 點。冇摘要（分析超時）就淨返標題＋來源，唔會 block 通知。
    輸出係 Telegram 年代沿用落嚟嘅 HTML markup——_send_ntfy 會喺發送前
    集中轉返純文字，呢度唔使改格式。"""
    # HTML parse_mode 年代嘅 escape 規則：冇 escape 雙引號嘅話，url 入面
    # 一個 literal " 會提早結束 <a href="..."> 個 attribute，拆散成個
    # message（2026-07-21 audit finding）；_html_to_text 靠呢個格式嚟
    # 還原連結，所以保留。
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    lines = [f"🔴 <b>突發</b>：{esc(b['headline'])}"]
    points = [p.strip() for p in re.split(r"[\n・•]+", b.get("summary") or "") if p.strip()]
    lines.extend(f"・{esc(p)}" for p in points[:5])
    lines.append(f"來源：{esc('、'.join(b['sources'][:5]))}")
    url = b.get("url") or ""
    if url:
        lines.append(f'<a href="{esc(url)}">睇原文</a>')
    return "\n".join(lines)


def _alert_key(alert: dict) -> str:
    identity = event_identity(alert.get("headline") or "") or alert.get("url") or alert.get("article_id")
    return str(alert["cid"]) + ":" + hashlib.sha256(str(identity).encode("utf-8")).hexdigest()[:24]


async def send_breaking_alerts(articles: list) -> None:
    """Alert ntfy for newly-detected breaking clusters."""
    state = _load_state()

    if not NTFY_TOKEN:
        print("[breaking] ERROR: NTFY_TOKEN missing")
        raise RuntimeError("NTFY_TOKEN missing; breaking delivery unavailable")

    breaking = detect_breaking_clusters(articles)
    if not breaking:
        _save_state(state)   # ensure the file always exists
        return

    alerted  = state.get("alerted") or {}
    # Migrate old cid-only entries only for events no newer than that record.
    # New developments have independent keys; old cid must not swallow them.
    for alert in breaking:
        previous = alerted.get(alert['cid'])
        if previous and alert.get('date', '') <= previous:
            alerted.setdefault(_alert_key(alert), previous)
    new_ones = [b for b in breaking if _alert_key(b) not in alerted]
    failed = False

    if new_ones:
        async with aiohttp.ClientSession() as session:
            for b in new_ones:
                text = _format_alert_text(b)
                try:
                    status = await _send_ntfy(session, text, photo_url=b.get("thumbnail", ""),
                                               priority=5)
                    if 200 <= status < 300:
                        alerted[_alert_key(b)] = datetime.now(timezone.utc).isoformat()
                        state["alerted"] = alerted
                        _save_state(state)  # persist each ACK before any later cancellation
                        print(f"[breaking] Alerted: {b['headline'][:50]}")
                        await _send_worker_push(session, b["headline"], b["article_id"])
                    else:
                        failed = True
                        print(f"[breaking] ntfy returned {status}")
                except Exception as exc:
                    failed = True
                    print("[breaking] Send failed")

    # Always prune so state doesn't grow unboundedly, even when no new alerts.
    cutoff_str = (datetime.now(timezone.utc) - timedelta(hours=STATE_TTL_HOURS)).isoformat()
    alerted    = {cid: ts for cid, ts in alerted.items() if ts > cutoff_str}
    state["alerted"] = alerted
    _save_state(state)
    print(f"[breaking] {len(new_ones)} new alerts sent, {len(alerted)} tracked")

    if failed:
        raise RuntimeError("breaking notification delivery failed")
