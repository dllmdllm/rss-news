"""每朝 AI 簡報（2026-12-12 由 owner 要求復活）。

每日（HKT）07:00 之後嘅第一個 build，用 OpenAI 綜合過去 24 小時嘅
top stories，寫一段早報同 4 至 6 條重點：

  - 寫 docs/data/daily_brief.json，首頁「今日早報」卡會喺當日 00:00–12:00 顯示
  - 生成成功後用 ntfy 推一次（重用 breaking_alert 嘅 ntfy 設定）

舊版（MiniMax + Telegram）2026-12-07 隨 Telegram 停用一齊停咗，唔係因為
冇用。生成同通知分開記錄：同一日唔會為咗通知失敗而再俾錢重寫；通知失敗
會喺之後嘅 build 用已存文字重試，過咗中午就唔再推（早報過時）。

成本：正常一日一個 request；壞輸出／API 錯最多再試，一日封頂
MAX_DAILY_REQUESTS 個（Codex review：唔記低嘅話每個 build 都會再俾錢）。
⚠️ daily_brief.json 一定要喺
update.yml 嘅 stage_outputs() 入面，唔係每次 checkout 清零，每個 build
都會重寫兼重推。
"""
import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from src.breaking_alert import NTFY_TOKEN, _send_ntfy
from src.llm_client import LLM_API_KEY, LLM_MODEL, post_messages, should_retry

OUTPUT_PATH = Path(__file__).parent.parent / "docs" / "data" / "daily_brief.json"
SITE_URL = "https://dllmdllm.github.io/rss-news/"

HKT = timezone(timedelta(hours=8))
# 早過呢個鐘數唔生成：等夜晚嘅新聞沉澱，亦唔會喺 ntfy 靜音時段推。
GENERATE_AFTER_HOUR = 7
# 過咗呢個鐘數就唔再生成或者重試推送（前端都係中午收起早報卡）。
DELIVER_BEFORE_HOUR = 12
# 每日最多真正發出嘅 request：壞輸出／API 錯唔會令之後每個 build 都再俾錢。
MAX_DAILY_REQUESTS = 4
TOP_N = 15
MIN_ARTICLES = 5
VERSION = "b2"

SYSTEM_PROMPT = (
    "你係香港新聞編輯，用香港廣東話書面語寫每日早報。"
    "只可以用輸入嘅新聞內容，唔好加外部資料或者估計。"
    "根據輸入嘅新聞列表，輸出一個 JSON object，唔好有任何其他文字或 markdown：\n"
    '{"title":"今日焦點一句總結，唔超過25字",'
    '"text":"早報正文，150至250字，概括今日最重要嘅3至5單新聞同其影響；每單新聞一段（約30至50字），段與段之間用換行符\\n分隔",'
    '"highlights":[{"point":"一句重點，唔超過30字","id":"對應輸入新聞嘅id"}]}\n'
    "highlights 要有 4 至 6 條，揀最重要、唔同範疇嘅新聞；id 必須照抄輸入。"
)


def _load_existing() -> dict:
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(payload: dict) -> None:
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_PATH.with_suffix(OUTPUT_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, OUTPUT_PATH)


def _parse_date(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _has_summary(article: dict) -> bool:
    if article.get("analysis_status") not in (None, "available"):
        return False
    return bool(str(article.get("summary") or "").strip() or article.get("summary_points"))


def select_top_articles(articles: list, now: datetime, top_n: int = TOP_N) -> list:
    """過去 24 小時、有 AI 摘要、每個 cluster 一篇，按 score 再按新鮮度排。

    日期要 parse 做 aware datetime 先比較：article date 係 UTC，now 係 HKT，
    直接比較 ISO 字串唔會理 offset（舊版 2026-07-21 audit 中過）。"""
    cutoff = now - timedelta(hours=24)
    fresh = []
    for article in articles:
        if article.get("duplicate_of") or not _has_summary(article):
            continue
        dt = _parse_date(article.get("date"))
        if dt is None or dt < cutoff or dt > now + timedelta(minutes=5):
            continue
        fresh.append((article, dt))
    fresh.sort(key=lambda pair: (int(pair[0].get("score") or 0), pair[1]), reverse=True)
    picked, clusters = [], set()
    for article, _dt in fresh:
        cluster = article.get("cluster_id")
        if cluster and cluster in clusters:
            continue
        if cluster:
            clusters.add(cluster)
        picked.append(article)
        if len(picked) >= top_n:
            break
    return picked


def _summary_text(article: dict) -> str:
    text = str(article.get("summary") or "").replace("\\n", "\n")
    if not text.strip() and article.get("summary_points"):
        text = "\n".join(str(p.get("point") if isinstance(p, dict) else p) for p in article["summary_points"])
    return re.sub(r"\s+", " ", re.sub(r"(?:^|\n)\s*[・•●]\s*", " ", text)).strip()[:160]


def build_user_text(picked: list) -> str:
    return "\n---\n".join(
        f"id={a['id']} 分類={a.get('category', '')} 來源={a.get('source', '')}\n"
        f"標題：{a.get('title', '')}\n摘要：{_summary_text(a)}"
        for a in picked)


def input_hash(user_text: str) -> str:
    payload = json.dumps({"version": VERSION, "prompt": SYSTEM_PROMPT, "model": LLM_MODEL,
                          "user_text": user_text}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_brief(raw: str, valid_ids: set) -> dict | None:
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", str(raw or "").strip())
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    title = str(data.get("title") or "").strip()[:40]
    body = str(data.get("text") or "").replace("\\n", "\n").strip()[:600]
    highlights = []
    for item in data.get("highlights") or []:
        if not isinstance(item, dict):
            continue
        point = str(item.get("point") or "").strip()[:60]
        aid = str(item.get("id") or "").strip()
        # 冇對應輸入新聞嘅重點唔要：寧願少一條，唔好出一條冇出處嘅。
        if point and aid in valid_ids:
            highlights.append({"point": point, "id": aid})
        if len(highlights) == 6:
            break
    if not body or len(highlights) < 3:
        return None
    return {"title": title, "text": body, "highlights": highlights}


def should_generate(existing: dict, now: datetime) -> bool:
    if not (GENERATE_AFTER_HOUR <= now.hour < DELIVER_BEFORE_HOUR):
        return False
    return not (existing.get("date") == now.strftime("%Y-%m-%d")
                and existing.get("text") and existing.get("highlights"))


def requests_today(existing: dict, now: datetime) -> int:
    if existing.get("attempt_date") != now.strftime("%Y-%m-%d"):
        return 0
    try:
        return max(0, int(existing.get("requests") or 0))
    except (TypeError, ValueError):
        return MAX_DAILY_REQUESTS


def ntfy_text(brief: dict, now: datetime) -> str:
    # 淨係標題 + 重點；成段正文留喺網站早報卡（舊版 Telegram 兩樣一齊出，
    # 手機變一大嚿字，2026-07-13 用戶反映）。
    lines = [f"🌅 今日早報 · {now.month}月{now.day}日"]
    if brief.get("title"):
        lines.append(brief["title"])
    lines.append("")
    lines.extend(f"・{h['point']}" for h in brief["highlights"])
    lines.extend(["", SITE_URL])
    return "\n".join(lines)


async def _deliver(session: aiohttp.ClientSession, payload: dict, now: datetime) -> None:
    if not NTFY_TOKEN or not payload.get("ntfy_delivery_pending") or payload.get("ntfy_delivered_at"):
        return
    if not (GENERATE_AFTER_HOUR <= now.hour < DELIVER_BEFORE_HOUR):
        return
    try:
        status = await _send_ntfy(session, ntfy_text(payload, now), priority=3)
    except Exception as exc:
        print(f"[brief] ntfy failed: {exc!r}; delivery stays pending")
        return
    if 200 <= status < 300:
        payload["ntfy_delivered_at"] = now.isoformat()
        payload["ntfy_delivery_pending"] = False
        _save(payload)
        print("[brief] ntfy delivered")
    else:
        print(f"[brief] ntfy HTTP {status}; delivery stays pending")


async def _generate(session: aiohttp.ClientSession, user_text: str, valid_ids: set,
                    allowed: int) -> tuple[dict | None, int]:
    """Returns (brief, requests actually sent). A circuit-open reply sends nothing."""
    sent = 0
    for attempt in range(min(2, allowed)):
        raw, err, status = await post_messages(
            session, system=SYSTEM_PROMPT, user_text=user_text,
            max_tokens=1200, timeout=60, connect=15,
            metadata={"stage": "daily_brief"})
        if (err or {}).get("type") != "circuit_open":
            sent += 1
        if err:
            print(f"[brief] API error (attempt {attempt + 1}): {status} {err.get('type')}")
            if attempt == 0 and should_retry(err, status) and sent < allowed:
                await asyncio.sleep(5)
                continue
            return None, sent
        brief = parse_brief(raw, valid_ids)
        if brief:
            return brief, sent
        print(f"[brief] unusable output (attempt {attempt + 1})")
    return None, sent


async def generate_daily_brief(articles: list, *, now: datetime | None = None) -> None:
    now = (now or datetime.now(HKT)).astimezone(HKT)
    existing = _load_existing()
    async with aiohttp.ClientSession() as session:
        if not should_generate(existing, now):
            # 今日已經有：只重試未送出嘅通知，唔會為咗通知再俾錢重寫。
            if existing.get("date") == now.strftime("%Y-%m-%d"):
                await _deliver(session, existing, now)
            return
        if not LLM_API_KEY:
            print("[brief] skipped: OPENAI_API_KEY not set")
            return
        picked = select_top_articles(articles, now)
        if len(picked) < MIN_ARTICLES:
            print(f"[brief] skipped: only {len(picked)} summarised articles in the last 24h")
            return
        used = requests_today(existing, now)
        if used >= MAX_DAILY_REQUESTS:
            print(f"[brief] skipped: {used} requests already spent today")
            return
        user_text = build_user_text(picked)
        brief, sent = await _generate(session, user_text, {a["id"] for a in picked},
                                      MAX_DAILY_REQUESTS - used)
        today = now.strftime("%Y-%m-%d")
        if not brief:
            if sent:
                # Persist the spend so later builds cannot keep paying today;
                # the previous brief's own fields stay untouched.
                _save({**existing, "attempt_date": today, "requests": used + sent})
            print("[brief] failed: keeping the previous brief")
            return
        payload = {
            "date": today,
            "attempt_date": today,
            "requests": used + sent,
            "generated_at": now.isoformat(),
            "version": VERSION,
            "model": LLM_MODEL,
            "input_ids": [a["id"] for a in picked],
            "input_hash": input_hash(user_text),
            "ntfy_delivery_pending": True,
            **brief,
        }
        _save(payload)
        print(f"[brief] generated for {payload['date']}: {brief['title'][:30]}")
        await _deliver(session, payload, now)
