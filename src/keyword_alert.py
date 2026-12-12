"""Shared watch-keyword list for fast_watch.py.

The slow keyword channel that used to alert from build.py was disabled on
2026-07-22 and removed on 2026-12-12; fast_watch.py (GitHub-hosted, every
5 minutes) is the only keyword alert channel. This module now only parses
the list and syncs it from the owner's Obsidian vault note.

WATCH_KEYWORDS is user-editable via the vault note (VAULT_PATH), not by
touching this file. sync_watch_keywords_from_vault(), called once near the
top of build.py's main() on the self-hosted runner (the only place with
filesystem access to the vault), copies the vault's plain-text list into
the repo-tracked CONFIG_PATH, which fast_watch.py (running on a separate,
vault-blind GitHub-hosted runner) reads at import time. Off that one
machine (tests, CI) VAULT_PATH simply doesn't exist and the sync is a
silent no-op — CONFIG_PATH (or, failing that, _DEFAULT_KEYWORDS) is still
the source of truth everywhere else.
"""
from pathlib import Path

CONFIG_PATH = Path(__file__).parent.parent / "config" / "watch_keywords.txt"
VAULT_PATH  = Path(r"C:\Users\Nary\Documents\LifeOS_Workspace\10_Projects\Active\RSS_News\RSS News - Watch Keywords.md")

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
