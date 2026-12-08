"""Keyword watch — push an ntfy alert the moment a freshly-scraped
article matches a user-defined keyword.

Runs every build cycle (~20 min), same as breaking_alert.py — this is a
static site with no always-on listener, so "即刻" means "within one
build cycle of publication" (up to ~20 min), not true webhook-speed
real-time. A genuine push-the-moment-it's-published webhook would need a
separate always-on service watching the RSS feeds directly; this module
deliberately doesn't attempt that.

Purely rule-based (no MiniMax call) — keyword matching against
title/summary/tags, zero extra AI cost.

WATCH_KEYWORDS is user-editable via an Obsidian vault note (VAULT_PATH),
not by touching this file. sync_watch_keywords_from_vault(), called once
near the top of build.py's main() on the self-hosted runner (the only
place with filesystem access to the vault), copies the vault's plain-text
list into the repo-tracked CONFIG_PATH, which both this module and
fast_watch.py (running on a separate, vault-blind GitHub-hosted runner)
read at import time. Off that one machine (tests, CI) VAULT_PATH simply
doesn't exist and the sync is a silent no-op — CONFIG_PATH (or, failing
that, _DEFAULT_KEYWORDS) is still the source of truth everywhere else.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from src.breaking_alert import NTFY_TOKEN, _send_ntfy
from src.trends_watch import load_trending_keywords

STATE_PATH  = Path(__file__).parent.parent / "docs" / "data" / "keyword_alerts.json"
CONFIG_PATH = Path(__file__).parent.parent / "config" / "watch_keywords.txt"
VAULT_PATH = Path(os.getenv("RSS_NEWS_VAULT_KEYWORDS", str(
    Path.home() / "LifeOS_Workspace/10_Projects/Active/RSS_News/RSS News - Watch Keywords.md"
))).expanduser()

# 純粹係 CONFIG_PATH 都讀唔到（未 sync 過／檔案損毀）時嘅安全網，
# 唔係日常改嘅位——日常改請用 VAULT_PATH 嗰個 vault 檔案。
_DEFAULT_KEYWORDS: list[str] = [
    "OpenAI", "ChatGPT", "GPT-", "Sam Altman", "奧特曼",
    "Anthropic", "Claude AI",
    "Google", "Gemini AI", "DeepMind",
    "Meta AI", "Llama",
    "Apple", "庫克", "Tim Cook",
    "Microsoft", "微軟", "Satya Nadella",
    "Nvidia", "輝達", "黃仁勳",
]

FRESHNESS_HOURS      = 2    # 只揀呢個窗口內先出嘅文，避免每次 build 重新掃全部舊文
MAX_ALERTS_PER_BUILD = 5    # 防止太闊嘅關鍵字（例如「香港」）一次過洗版
STATE_TTL_HOURS      = 48   # prune 舊 alerted record

# 2026-07-21，用戶反映「六合彩」「陳嘉信」呢類 keyword 持續事件跨越幾個
# cluster 都會分別觸發 alert，太密集——cluster dedup 唔夠，加返同
# fast_watch.py 同一套 keyword-level cooldown。Trending 字（Google 熱搜）
# 冇 curated WATCH_KEYWORDS 咁「特登揀嘅」，成日對應緊持續幾個鐘嘅日常
# 熱話（六合彩攪珠、八卦人物），用長啲 cooldown + 獨立細 quota，避免
# 佢哋洗晒成個 MAX_ALERTS_PER_BUILD、擠走真正人手揀嘅 keyword。
KEYWORD_COOLDOWN_MINUTES      = 30
TRENDING_COOLDOWN_MINUTES     = 90
MAX_TRENDING_ALERTS_PER_BUILD = 2

HKT = timezone(timedelta(hours=8))
QUIET_HOURS_HKT = range(0, 7)   # 00:00–07:00 HKT，跟 fast_watch.py 一致，唔想瞓緊覺俾嘢吵醒


def _in_quiet_hours(now: datetime) -> bool:
    return now.astimezone(HKT).hour in QUIET_HOURS_HKT


_KEYWORD_SECTION_MARKERS = ("## 關鍵字清單", "## keywords")


def _skip_frontmatter(lines: list[str]) -> int:
    i = 0
    if lines and lines[0].strip() == "---":
        i = 1
        while i < len(lines) and lines[i].strip() != "---":
            i += 1
        i += 1
    return i


def _find_marker_index(lines: list[str], start: int) -> int | None:
    for idx in range(start, len(lines)):
        if lines[idx].strip().lower() in _KEYWORD_SECTION_MARKERS:
            return idx + 1
    return None


def _extract_keyword_lines(lines: list[str], start: int) -> list[str]:
    out = []
    for line in lines[start:]:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.lstrip("-*").strip()
        if line:
            out.append(line)
    return out


def _parse_keyword_lines(text: str) -> list[str]:
    """畀 config/watch_keywords.txt 嗰種冇說明文字嘅純清單用：跳過 YAML
    frontmatter，若見到 "## 關鍵字清單" 標題就淨處理佢之後嘅內容，搵唔到
    就當全個 body 都係關鍵字（一行一個，`#` 開頭當 comment）。呢個 return
    嘅係 RAW line（可能包含 `context:` directive），未經 _parse_keyword_rules
    處理。"""
    lines = text.splitlines()
    start = _skip_frontmatter(lines)
    marker = _find_marker_index(lines, start)
    return _extract_keyword_lines(lines, marker if marker is not None else start)


def _parse_vault_keyword_lines(text: str) -> list[str] | None:
    """畀 vault note 用——一定要搵到 "## 關鍵字清單" 標題先算有效輸入，
    搵唔到就 return None（唔會將標題之前自由寫嘅說明文字當成關鍵字），
    等 sync_watch_keywords_from_vault() 可以安全咁拒絕同步、保留舊 config，
    而唔係將成段中文說明寫咗落去（試過一次：標題漏咗，dry-run test 冧咗
    真 config file）。呢個都係 return RAW line，未經 _parse_keyword_rules。"""
    lines = text.splitlines()
    start = _skip_frontmatter(lines)
    marker = _find_marker_index(lines, start)
    if marker is None:
        return None
    return _extract_keyword_lines(lines, marker)


_CONTEXT_DIRECTIVE_PREFIX = "context:"


def _parse_keyword_rules(raw_lines: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """將 raw keyword line（可能夾雜 `context:` directive）轉做
    (WATCH_KEYWORDS, KEYWORD_CONTEXT)。`context: 港人, 本港, 本地, 香港`
    呢種 line 會將「呢個 context 要求」套用落之後每一行關鍵字，直到下一個
    `context:` line（一個淨係 `context:` 冇內容嘅 line 會清空要求）—— 有
    context 要求嘅關鍵字，除咗自己個 substring 要 match 到，仲要 haystack
    入面都出現至少一個 context word 先算真.match（2026-07-21，用戶要求
    「死亡/自殺/交通意外」呢類太闊嘅字要同「港人/本港/本地/香港」等
    HK 脈絡掛鈎，減低海外新聞/歷史人物嗰類 false positive）。"""
    keywords: list[str] = []
    context_map: dict[str, list[str]] = {}
    active_context: list[str] = []
    for line in raw_lines:
        if line.lower().startswith(_CONTEXT_DIRECTIVE_PREFIX):
            rest = line[len(_CONTEXT_DIRECTIVE_PREFIX):].strip()
            active_context = [c.strip() for c in rest.split(",") if c.strip()]
            continue
        keywords.append(line)
        if active_context:
            context_map[line] = list(active_context)
    return keywords, context_map


def _load_keywords_from_config() -> tuple[list[str], dict[str, list[str]]]:
    try:
        raw = _parse_keyword_lines(CONFIG_PATH.read_text(encoding="utf-8"))
        return _parse_keyword_rules(raw)
    except Exception as exc:
        print(f"[keyword] config load failed: {exc!r}")
        return list(_DEFAULT_KEYWORDS), {}


def sync_watch_keywords_from_vault() -> None:
    """喺 self-hosted runner 讀 Obsidian vault 嘅關鍵字清單，同步落
    CONFIG_PATH（下次 build 同 fast-watch checkout 都會用到）。VAULT_PATH
    淨係存在自己部機，喺其他環境見唔到就靜靜 skip，唔會累個 build 死。"""
    if not VAULT_PATH.exists():
        print(f"[keyword] WARNING: vault keywords missing: {VAULT_PATH}")
        return
    try:
        text = VAULT_PATH.read_text(encoding="utf-8")
    except Exception as exc:
        print(f"[keyword] vault read failed: {exc!r}")
        return

    raw_lines = _parse_vault_keyword_lines(text)
    if raw_lines is None:
        print(f"[keyword] vault missing '## 關鍵字清單' marker — skipping sync, check {VAULT_PATH.name} wasn't edited wrong")
        return
    if not raw_lines:
        print("[keyword] vault keyword section empty — keeping existing config")
        return

    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
    global WATCH_KEYWORDS, KEYWORD_CONTEXT
    WATCH_KEYWORDS, KEYWORD_CONTEXT = _parse_keyword_rules(raw_lines)
    print(f"[keyword] synced {len(WATCH_KEYWORDS)} keywords ({len(KEYWORD_CONTEXT)} context-scoped) from vault")


WATCH_KEYWORDS: list[str]
KEYWORD_CONTEXT: dict[str, list[str]]
WATCH_KEYWORDS, KEYWORD_CONTEXT = _load_keywords_from_config()


def _load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[keyword] state load failed: {exc!r}")
    return {"alerted": {}}


def _save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _haystack(article: dict) -> str:
    tags = " ".join(article.get("tags") or [])
    return f"{article.get('title', '')} {article.get('summary', '')} {tags}".lower()


def _keyword_in_cooldown(keyword: str, cooldown: dict, now: datetime, minutes: int) -> bool:
    ts = cooldown.get(keyword)
    if not ts:
        return False
    try:
        last = datetime.fromisoformat(ts)
    except Exception:
        return False
    return (now - last).total_seconds() < minutes * 60


def _first_qualifying_keyword(hay: str, keywords: list[tuple[str, str]]) -> str | None:
    """揀第一個真.match嘅keyword：substring match到之餘，如果呢個keyword
    喺 KEYWORD_CONTEXT 有登記context要求，仲要hay入面出現至少一個context
    word先算數（例如「死亡」要求同「港人/本港/本地/香港」其中一個一齊
    出現，減低海外新聞/歷史人物嗰類false positive）。"""
    for kw, kw_lower in keywords:
        if kw_lower not in hay:
            continue
        required = KEYWORD_CONTEXT.get(kw)
        if required and not any(c.lower() in hay for c in required):
            continue
        return kw
    return None


def detect_keyword_matches(
    articles: list,
    alerted_ids: set,
    alerted_cluster_ids: set | None = None,
    *,
    now: datetime | None = None,
    cooldown: dict | None = None,
) -> list[dict]:
    """Return up to MAX_ALERTS_PER_BUILD fresh articles matching a watched
    keyword, newest first. Each result carries which keyword hit it.

    嘅監控字包括 WATCH_KEYWORDS（vault 人手維護）＋ Google Trends 香港熱門
    字（load_trending_keywords()，2026-07-21，用戶要求自動加入監控）。
    Trending 字冇喺 KEYWORD_CONTEXT 登記，_first_qualifying_keyword() 對
    佢哋自然當冇 context 要求（不受限）。"""
    trending = load_trending_keywords()
    if not WATCH_KEYWORDS and not trending:
        return []
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=FRESHNESS_HOURS)
    alerted_cluster_ids = alerted_cluster_ids or set()
    cooldown = cooldown or {}
    trending_only = set(trending) - set(WATCH_KEYWORDS)
    keywords = [(kw, kw.lower()) for kw in dict.fromkeys(WATCH_KEYWORDS + trending) if kw and kw.strip()]

    matches = []
    for a in articles:
        if not a.get("id") or a["id"] in alerted_ids or a.get("duplicate_of"):
            continue
        cid = a.get("cluster_id")
        if cid and cid in alerted_cluster_ids:
            continue
        try:
            dt = datetime.fromisoformat(a.get("date", ""))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if dt < cutoff:
            continue
        hay = _haystack(a)
        hit = _first_qualifying_keyword(hay, keywords)
        if hit:
            matches.append({**a, "_matched_keyword": hit, "_trending_keyword": hit in trending_only})

    matches.sort(key=lambda a: a.get("date", ""), reverse=True)

    # 同一單新聞成日有好多 source 一齊報，之前每篇都獨立 alert 一次——
    # 一個廣泛嘅 keyword（例如「交通意外」）撞正一單多 source report 嘅
    # 意外，會連環彈幾次。呢度用 build.py 已經計好嘅 AI topic clustering
    # （cluster_id，breaking_alert.py 都係靠佢判斷「同一單」）做 dedup：
    # 同一個 cluster 淨係揀最新嗰篇做代表，alert 一次（2026-07-21，用戶
    # 反映呢個問題）。冇 cluster_id（singleton/未分組）嘅文章唔受影響，
    # 照舊獨立 alert。
    seen_clusters: set = set()
    deduped = []
    for a in matches:
        cid = a.get("cluster_id")
        if cid:
            if cid in seen_clusters:
                continue
            seen_clusters.add(cid)
        deduped.append(a)
    matches = deduped

    # keyword-level cooldown（2026-07-21）：cluster dedup 淨係擋到「同一
    # cluster」，擋唔到「六合彩」「陳嘉信」呢類持續事件跨越幾個唔同 cluster
    # 分別觸發。Trending 字用更長 cooldown（見常數）。
    before_cooldown = len(matches)
    matches = [
        a for a in matches
        if not _keyword_in_cooldown(
            a["_matched_keyword"], cooldown, now,
            TRENDING_COOLDOWN_MINUTES if a["_trending_keyword"] else KEYWORD_COOLDOWN_MINUTES,
        )
    ]
    dropped_cooldown = before_cooldown - len(matches)
    if dropped_cooldown:
        print(f"[keyword] {dropped_cooldown} match(es) skipped — keyword still in cooldown")

    # Trending 字獨立、更細嘅 quota——避免 Google Trends 嘅日常熱話（例如
    # 六合彩攪珠）洗晒成個 MAX_ALERTS_PER_BUILD，擠走真正人手揀嘅 keyword。
    trending_matches = [a for a in matches if a["_trending_keyword"]]
    if len(trending_matches) > MAX_TRENDING_ALERTS_PER_BUILD:
        dropped = len(trending_matches) - MAX_TRENDING_ALERTS_PER_BUILD
        print(f"[keyword] {dropped} trending match(es) dropped by MAX_TRENDING_ALERTS_PER_BUILD cap")
        keep_ids = {a["id"] for a in trending_matches[:MAX_TRENDING_ALERTS_PER_BUILD]}
        matches = [a for a in matches if not a["_trending_keyword"] or a["id"] in keep_ids]

    if len(matches) > MAX_ALERTS_PER_BUILD:
        # 之前完全靜默 drop——冇任何 log 分辨「因為 cap 被截走」定係「本身
        # 冇咁多 match」，持續高於 5/build 嘅關鍵字（例如加咗突發事件字眼
        # 之後）舊 match 會連續幾輪輸俾新 match，最終過咗 FRESHNESS_HOURS
        # 靜靜哋消失，用戶完全唔知（2026-07-21 audit finding）。
        dropped = len(matches) - MAX_ALERTS_PER_BUILD
        print(f"[keyword] {dropped} match(es) dropped by MAX_ALERTS_PER_BUILD cap this cycle")
    return matches[:MAX_ALERTS_PER_BUILD]


def _format_hkt_time(article: dict) -> str:
    """文章發布時間（HKT，HH:MM）。Parse 唔到就靜靜返空字串，唔阻住send。"""
    try:
        dt = datetime.fromisoformat(article.get("date", ""))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(HKT).strftime("%H:%M")
    except Exception:
        return ""


def _format_alert_text(article: dict) -> str:
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    keyword_label = esc(article["_matched_keyword"]) + (
        " (From Google Trend)" if article.get("_trending_keyword") else ""
    )
    lines = [
        f"🔔 <b>關鍵字提醒</b>：{keyword_label}",
        esc(article.get("title", "")),
    ]
    summary = str(article.get("summary") or "").strip()
    if summary:
        points = [p.strip() for p in summary.replace("\\n", "\n").split("\n") if p.strip()]
        lines.extend(f"・{esc(p.lstrip('・'))}" for p in points[:3])
    meta = " · ".join(filter(None, [
        article.get("category", ""),
        article.get("source", ""),
        _format_hkt_time(article),
    ]))
    if meta:
        lines.append(esc(meta))
    url = article.get("url") or ""
    if url:
        lines.append(f'<a href="{esc(url)}">睇原文</a>')
    return "\n".join(lines)


async def send_keyword_alerts(articles: list, *, now: datetime | None = None) -> None:
    """Alert ntfy for articles matching WATCH_KEYWORDS."""
    state = _load_state()
    now = now or datetime.now(timezone.utc)

    if not NTFY_TOKEN or (not WATCH_KEYWORDS and not load_trending_keywords()):
        _save_state(state)   # ensure the file always exists
        return

    if _in_quiet_hours(now):
        # 靜靜 skip、唔 mark alerted——如果嗰篇文喺 quiet hours 完咗之後
        # 仲喺 FRESHNESS_HOURS 窗口內，下個 build 會照樣揀返嚟推送。
        print("[keyword] quiet hours (00:00-07:00 HKT) — skip send")
        _save_state(state)
        return

    alerted = state.get("alerted") or {}
    alerted_clusters = state.get("alerted_clusters") or {}
    cooldown = state.get("cooldown") or {}
    matches = detect_keyword_matches(
        articles, set(alerted.keys()), set(alerted_clusters.keys()), now=now, cooldown=cooldown,
    )

    if matches:
        async with aiohttp.ClientSession() as session:
            for a in matches:
                keyword = a["_matched_keyword"]
                minutes = TRENDING_COOLDOWN_MINUTES if a["_trending_keyword"] else KEYWORD_COOLDOWN_MINUTES
                if _keyword_in_cooldown(keyword, cooldown, now, minutes):
                    # detect_keyword_matches() 攞緊 build 開始嗰陣嘅 cooldown
                    # snapshot 篩過一次，但呢個 batch 入面之前一篇（同一個
                    # keyword）啱啱先送咗都要即時擋住——唔可以淨係喺 loop
                    # 之前一次過計 eligible list（同 fast_watch.py 2026-07-21
                    # 嗰個 bug 同一類）。
                    continue
                text = _format_alert_text(a)
                try:
                    status = await _send_ntfy(session, text, photo_url=a.get("thumbnail") or "",
                                               priority=4)
                    if 200 <= status < 300:
                        alerted[a["id"]] = a.get("date", "")
                        cid = a.get("cluster_id")
                        if cid:
                            alerted_clusters[cid] = a.get("date", "")
                        cooldown[keyword] = now.isoformat()
                        print(f"[keyword] Alerted ({keyword}): {a.get('title', '')[:50]}")
                    else:
                        print(f"[keyword] ntfy returned {status}")
                except Exception as exc:
                    print(f"[keyword] Send failed: {exc!r}")

    cutoff_str = (datetime.now(timezone.utc) - timedelta(hours=STATE_TTL_HOURS)).isoformat()
    alerted = {aid: ts for aid, ts in alerted.items() if ts > cutoff_str}
    alerted_clusters = {cid: ts for cid, ts in alerted_clusters.items() if ts > cutoff_str}
    # cooldown 用最長嘅 TRENDING_COOLDOWN_MINUTES 做 prune 門檻（呢度分唔到
    # 邊個 keyword 屬於邊類，寧願留耐啲都唔好未夠鐘就被 prune 走）。
    cooldown_cutoff = (now - timedelta(minutes=TRENDING_COOLDOWN_MINUTES)).isoformat()
    cooldown = {kw: ts for kw, ts in cooldown.items() if ts > cooldown_cutoff}
    state["alerted"] = alerted
    state["alerted_clusters"] = alerted_clusters
    state["cooldown"] = cooldown
    _save_state(state)
    print(f"[keyword] {len(matches)} new alerts sent, {len(alerted)} tracked, {len(alerted_clusters)} clusters tracked")
