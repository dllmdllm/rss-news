<!-- ⚠️ 呢個檔案由 CLAUDE.md 自動生成，唔好直接改呢邊。
     改 CLAUDE.md，然後行：python tools/sync_agents_md.py
     tests/test_docs_sync.py 會 catch 兩邊唔一致。
     （2026-07-25 之前係人手同步，靜靜哋分岔咗六個星期。） -->

# rss-news — Project Guide

## 專案目標

純靜態 RSS 新聞聚合器，部署於 GitHub Pages。
抓取各新聞源的**完整文章內容（全文＋圖片，保留原始順序）**，生成靜態 HTML 頁面。

---

## 架構

```
rss-news/
├── src/
│   ├── fetch.py          # 並發抓取 RSS feeds（asyncio + aiohttp）；標題翻譯
│   ├── scrape.py         # 全文抓取：trafilatura + 各站自訂解析器
│   ├── analyse.py        # AI 分析：摘要 / 評分 / 標籤 / 情緒 / 話題（OpenAI）
│   ├── panel_digest.py   # 話題聚焦：共識 / 各媒體角度 / 張力（OpenAI）
│   ├── embed.py          # 語義向量：計算 embeddings → similar.json
│   ├── breaking_alert.py # 突發通知：ntfy 推送（server 喺 Oracle VPS）
│   ├── keyword_alert.py  # 共用關鍵字清單：parse + 由 vault sync → config/watch_keywords.txt（慢速通道 2026-12-12 已刪）
│   ├── fast_watch.py     # 快速關鍵字通道：獨立 ubuntu workflow（5 分鐘），淨查 3 個最快 source 標題，唔碰 docs/data
│   ├── trends_watch.py   # Google Trends（香港）熱門字：隨 build（30 分鐘／夜晚 1 小時）sync → trending_keywords.txt，自動並入關鍵字監控
│   ├── entity_digest.py  # 今日焦點：每類頭 2 個人物 / 機構 / 地點 + AI 近況摘要 → entities.json
│   ├── daily_brief.py    # 每朝 AI 簡報：07:00 HKT 後第一個 build 寫 daily_brief.json + ntfy 推一次
│   ├── llm_client.py     # OpenAI Chat Completions thin wrapper（共用 HTTP shape、錯誤分類、circuit）
│   ├── ai_health.py      # AI 斷線偵測：ntfy 告警 + 每小時試一次 → ai_health.json
│   ├── boilerplate.py    # 已核實來源樣板清理（Yahoo 推介欄、星島時間戳等）
│   └── feeds.py          # RSS 來源定義及常數
├── config/
│   ├── watch_keywords.txt     # keyword_alert.py / fast_watch.py 共用嘅關鍵字清單，由 vault sync 寫，唔好手改
│   └── trending_keywords.txt  # Google Trends 香港熱門字，由 trends_watch.py 隨 build sync 寫，唔好手改
├── build.py              # 主程式：fetch → scrape → analyse → cluster → 輸出 JSON
├── docs/                 # GitHub Pages 根目錄
│   ├── index.html        # 文章列表頁（含 AI tab）
│   ├── article.html      # 文章閱讀頁
│   ├── js/
│   │   ├── index.js      # 列表頁邏輯（搜尋 / tab / AI 功能）
│   │   ├── for-you.js    # 為你推介：喺裝置度按閱讀紀錄 + similar.json 揀文（唔上傳）
│   │   ├── article.js    # 文章閱讀邏輯（進度/swipe nav/next article）；正文關鍵句 highlight 喺 article-reading.js（朗讀 2026-12-12 已刪）
│   │   └── common.js     # 共用工具
│   ├── css/
│   │   └── categories.css  # 分類色彩（--cat-rgb / --cat-active-bg）
│   ├── sw.js             # Service Worker（network-first + stale-while-revalidate）
│   └── data/
│       ├── articles.json       # 所有文章（single source of truth）
│       ├── articles_index.json # 精簡索引（列表頁用）
│       ├── analyses.json       # AI 分析 cache（keyed by article id）
│       ├── panel_digests.json  # 話題聚焦 cache
│       ├── entities.json       # 實體摘要
│       ├── similar.json        # 相似文章對應表
│       ├── upcoming.json       # AI 預測事件
│       ├── embeddings.bin      # 向量數據（binary）
│       ├── embeddings_meta.json
│       ├── breaking_alerts.json
│       ├── daily_brief.json    # 每朝 AI 簡報 + ntfy 送出狀態（daily_brief.py；要 stage）；前端只喺當日 00:00–12:00 顯示
│       ├── ai_health.json      # AI 健康狀態（ai_health.py；要 stage）
│       ├── feed_http_cache.json  # HTTP 304 cache
│       └── content/            # 各文章完整 HTML（{id}.json）
├── CLAUDE.md             # 本文件（source of truth）
├── AGENTS.md             # CLAUDE.md 嘅鏡像，由 tools/sync_agents_md.py 生成
├── DESIGN-HISTORY.md     # 各條規則嘅案發經過（唔自動載入，要時先讀）
├── requirements.txt
└── .github/
    └── workflows/
        ├── update.yml     # GitHub Actions：每 30 分鐘（HKT 00:00–06:00 每小時）執行 build.py（job timeout 25 min，Mac mini self-hosted）
        ├── guardian.yml   # 斷更偵測 + wedge run 清理（ubuntu，每 30 分鐘）
        └── fast-watch.yml # 快速關鍵字通道（ubuntu，5 分鐘一次，00:00-07:00 HKT 除外）
```

---

## 數據流

```
RSS Feed
  └─→ fetch.py        抓標題 / URL / 日期 / 來源 / thumbnail；英文標題翻譯
        └─→ scrape.py     並發抓全文（trafilatura + 各站解析器）
              └─→ analyse.py    AI 分析（摘要 / score / tags / sentiment / topic）
                    └─→ build.py
                          ├─ detect_duplicates() → cluster_articles()
                          ├─ panel_digest.py  話題聚焦
                          ├─ embed.py         語義向量 + 相似文章
                          ├─ breaking_alert.py  ntfy 突發通知
                          ├─ keyword_alert.py   sync vault → config/watch_keywords.txt
                          │                      （+ trends_watch.py 隨 build sync → config/trending_keywords.txt）
                          ├─ entity_digest.py   今日焦點（每類 2 個實體 + AI 摘要）
                          ├─ daily_brief.py     每朝 AI 簡報（07:00 後一日一次）+ ntfy
                          └─ save_json()  → docs/data/

fast_watch.py（獨立 ubuntu workflow，5 分鐘一次，唔行上面條 pipeline）
  └─→ 淨查星島頭條 / am730 / TVB新聞標題 → 比對 config/watch_keywords.txt → ntfy
```

---

## 技術選型

| 用途 | 工具 | 原因 |
|---|---|---|
| RSS 解析 | `feedparser` | 穩定，格式相容性好 |
| 並發抓取 | `asyncio` + `aiohttp` | 同時抓多篇，速度快 |
| 全文解析 | `trafilatura` | 自動識別正文、保留圖片順序、抗噪聲強 |
| HTML 解析 | `beautifulsoup4` | 自定義元素展開、圖片修復 |
| 繁簡轉換 | `zhconv` | 簡體 → 香港繁體 |
| 標題翻譯 | OpenAI（預設 `gpt-6-luna`） | 英文 RSS 標題批量翻譯 |
| 反爬蟲繞過 | `cloudscraper` | 繞過 Cloudflare 驗證 |
| 環境變數 | `python-dotenv` | 讀取 .env（API Key）|
| 前端 | 純 HTML + Vanilla JS | 快，無框架開銷 |
| AI 分析 | OpenAI（預設 `gpt-6-luna`） | 摘要 / 評分 / 標籤 / 情緒 / 話題 |
| 語義搜尋 | `sentence-transformers` | 文章向量化，計算相似度 |
| 執行環境 | Python 3.13 | 最新穩定版 |

---

## RSS 來源

定義在 `src/feeds.py`（或 `src/fetch.py`）的 `RSS_FEEDS` 列表，格式：

```python
{"name": "來源名稱", "url": "RSS URL", "category": "分類"}
```

2026-12-11 嘅 37 個 feed（以 `src/feeds.py` 為準，呢度只係索引）：

| 分類 | 來源 |
|---|---|
| 新聞 | RTHK 本地、明報 本地、am730、東網 本地、星島頭條、HK01 突發／社會、TVB 新聞、Now 新聞 |
| 國際 | RTHK 國際／大中華、明報 國際／中國、東網 國際、HK01 國際／中國、Now 國際 |
| 娛樂 | 明報 娛樂、東網 娛樂、HK01 娛樂 |
| 消閒 | 明報 消閒、WeekendHK、GoTrip、HK01 熱話、HK01 深圳 |
| 科技 | cnBeta、HKEPC、Unwire、Yahoo 科技（`fetcher: yahoo`，2026-07-25 頂替 Engadget 中文）、9to5Mac、New MobileLife |
| 網媒 | 法庭線、The Collective HK（兩個 `wordpress_public`）、The Witness |
| 外媒 | HuffPost 新聞／娛樂／生活 |

- 明報：全文若被封，保留 RSS／minimal fallback，不繞過限制
- HK01：非 RSS，爬蟲 + `__NEXT_DATA__` 解析；東網：自訂 DOM 解析器

### 網媒（WordPress API）
法庭線 / The Collective HK 使用官方首頁宣告嘅 public WordPress posts API
（`fetcher: wordpress_public`）：只讀 `context=view` / `status=publish`，要求
`protected:false`，單次最多 40 篇、15 秒。保留原 RSS URL 作來源記錄，另寫
`collection_method` / `collection_url` / `collection_scope` / `collection_limit`
標明實際收集途徑。拒絕／challenge／TLS error 仍係失敗，唔換身份或路徑重試；
只採用確切 `date_gmt` 同 canonical post link，保留既有 ID、去重及部分內容標示。

### 外媒（2026-07-30 新增）
HuffPost 新聞 / 娛樂 / 生活（`us-news` / `entertainment` / `life` section feed）。

同「國際」**特登分開**：國際係港媒寫嘅國際新聞，外媒係外國媒體自己嘅報道。
三個都喺 `ENGLISH_SOURCES`，標題同全文都會譯做香港繁體。純 trafilatura
抽到全文，唔使 custom parser。

⚠️ HuffPost 有啲 section feed 係 **HTTP 200 但 0 個 `<item>`**
（`front-page`、`style`，2026-07-30 實測）——揀 section 一定要真係數
`len(feedparser.parse(body).entries)`，見到 200 就當得就會種一個「靜默 0 篇」。

### 已移除來源（2026-07-25）
兩個都靜靜哋 0 篇超過一個月先發現（成因見「靜默 0 篇」一節）：

- **Engadget 中文** → 網站停運（DNS 都解析唔到），由 `Yahoo 科技` 頂上
- **SkyPost 要聞** → 晴報唔再出港聞，唔係 parser 壞。相關 code（約 370 行）
  已全部刪走，翻查睇 git history

⚠️ Yahoo 個 `/rss` 係空殼（0 個 `<item>`），一定要行 HTML fetcher；listing 頁
亦冇日期，要逐篇開文攞 `<time datetime>`（N+1 pattern，所以佢係現時最慢嘅 feed）。

→ 點解係「移除」而唔係「修」：[DESIGN-HISTORY.md](DESIGN-HISTORY.md#removed-sources)
---

## 開發階段

- **Phase 1（完成）** — 全文抓取 + 靜態頁面（列表頁 + 文章閱讀頁）
- **Phase 2（完成）** — AI 分析：摘要、重要性評分、標籤、情緒、話題 clustering
- **Phase 3（完成）** — Client-side 搜尋（Fuse.js，模糊匹配）
- **Phase 4（完成）** — AI tab：話題聚焦、各報講法有出入、事件時間軸、未來事件、熱門標籤、今日重點
- **Phase 5（完成）** — 實體摘要（今日焦點）、語義向量、突發通知
- **2026-12-12 執走（owner 確認冇用）** — 今日輿情、文章朗讀、桌面關鍵句播放器、知識圖譜頁、全部實體頁、Web push worker、慢速關鍵字通道

---

## 本地執行

```bash
pip install -r requirements.txt
cp .env.example .env        # 填入 OPENAI_API_KEY
python build.py
# 輸出：docs/data/ 下所有 JSON 文件
```

---

## 自動化

GitHub Actions（`.github/workflows/update.yml`）定時執行 `build.py`：
- **排程（2026-12-11 owner 指定）**：HKT 07:00–23:30 每 30 分鐘、HKT 00:00–06:00
  每小時（cron 係 UTC：`*/30 0-15,23` 同 `0 16-22`）；一日 41 次。guardian 夜間
  （HKT 00:00–07:59）stale 門檻用 `STALE_MIN_NIGHT` 150 分鐘，日間 75 分鐘。
  改排程要同時改 guardian 門檻同 `test_publication_loop` 嘅 cron assertion
- **job timeout：25 分鐘**（防止卡住無限等待；要預留網絡差嗰日 checkout 可以食 10 分鐘——2026-06-10 實測，16 分鐘上限令成朝零 push）
- 若 `docs/data/` 有變更則自動 commit & push（最多 retry 3 次 fetch/resync/push）
- **publication gates 喺 push 之前跑**（2026-10-12 用戶要求更新）：先跑 offline
  code regression，再 build；generated JSON/sidecar/schema/來源引文驗證＋data tests
  必須過先可以 commit/push。失敗保留上一版，唔再發布壞輸出；先前 freeze 案例
  仍見 DESIGN-HISTORY，但唔可以用佢作理由繞過新 gate。
- `tools/site_snapshot.py` 只 archive tracked `docs`，記錄 SHA/checksums/validation；
  前一版 artifact 保留 3 日。未驗證舊版會明示，唔冒稱 last-good。
- 推送後 `tools/verify_publication.py` 用實際 commit SHA 比對公開 Pages bytes：
  index 先吻合，再檢查核心 reader assets、metadata 及最多 5 個正文樣本。
  最多 12 次 / 90 秒 polling（Git 讀取共享40秒、每指令最多20秒）；HTTP denial / TLS /
  私有 redirect 即停，未吻合報 unverified。verification 唔重跑 paid build、
  dispatch 或 rollback；每 run report 保留 3 日。驗證 2026-11-09 起係 warn-only
  （CDN 慢唔當 build 失敗），未吻合都照發 heartbeat／每日報告——heartbeat 唔係「已驗證」嘅證據。
  完整例行 loop 同恢復界線見 [OPERATIONS-LOOP.md](OPERATIONS-LOOP.md)。
- 發布核對只對自家 `data/articles.json`／`data/articles_index.json` 容許每檔32MiB，
  整批選定檔案64MiB。Git先查大小，HTTP按該commit預期長度逐段SHA256；gzip／deflate
  的傳輸及解壓大小都受限，唔緩衝整份HTTP正文。其他asset／sidecar及所有來源仍8MiB，
  DNS／TLS／redirect、8秒請求、6連線及原有重試界線保留；唔可skip超限檔或當成功。
- 每日第一個成功 run（UTC 日，即 HKT ~08:00）發 ntfy **每日報告**（`tools/daily_report.py`：
  24 小時文章數、AI 摘要（要有實際摘要文字，空嘅 limited 唔計）同全文覆蓋率、冇新文
  嘅來源（按該來源最新文章時間，唔係 fetch 結果：304／重複舊文都唔算有新文）、抓取失敗、
  AI 狀態；有問題放頂兼 priority 4，門檻 `SUMMARY_MIN` 60%／`FULL_TEXT_MIN` 80%／
  24 小時冇新文／`fetch_status: failed`）。整唔到報告就照發舊式
  heartbeat。原因：成日「build 綠燈、內容壞咗」冇人知（MiniMax 37 日、Engadget 一個月）。
  失敗 run 發 ntfy 通知（**只喺由綠轉紅嗰下發一次**，連炒唔會洗版；持續斷更嘅提醒由
  guardian 負責）。⚠️ 呢個 step **唔可以用 Python**：job 可以喺「Pin Python interpreter」
  之前死（checkout 慢、venv 壞），launchd 個 PATH 冇 `python`，之前通知本身會靜靜哋死。
  JSON 用 printf 砌，`test_failure_alert_goes_out_without_python` 喺 python 會即死嘅 PATH 跑真 script
- Workflow 入面每個 `curl` 都要有 `--max-time`（`test_every_workflow_curl_has_a_time_limit`）

### Guardian（`.github/workflows/guardian.yml`）

跑喺 **GitHub-hosted ubuntu**（本機死咗都照行），每 30 分鐘（cron `7,37`）：
1. **Cancel 卡死 run**：update.yml 有 run `in_progress` 超過 40 分鐘即 cancel
   （job timeout 25 分鐘係 runner worker 自己執行，worker hang 咗冇人執法——
   2026-06-08 一個 run 卡 6h41m，後面 58 個 run 喺 queue 互相取代 14 小時）
2. **斷更偵測**：最新 data commit（`docs/data/articles.json`）超過 75 分鐘
   → 自動補 dispatch update.yml（兼治 GitHub cron 漏拍同 wedge 善後）。
   ⚠️ 讀唔到 commit 時間（空、`null`、格式唔啱）即 `::error::` 紅，唔郁 state、
   唔 dispatch、唔發斷更：GNU `date -d ""` 係今日零晨，API 一出事就變假斷更
3. **告警去重**：由新鮮轉 stale 嗰下 ntfy 嗌一次（持續 stale 每 6 小時提一次），
   恢復時發 🟢。State 經 Actions cache（`guardian-state-*` key）傳遞

Secrets：`OPENAI_API_KEY`（可選 `OPENAI_MODEL`）、`NTFY_TOKEN`。ntfy server 喺 Oracle VPS
（`oracle-vpn.tailed0df.ts.net`）：Mac mini 用 `:8447`，GitHub-hosted workflow
（guardian／fast-watch）用 `:10000`——改 port 之前先確認 hosted runner 連唔連到。

### Self-hosted runner（Mac mini，2026-11-09 起）

`update.yml` 同 `source-response-probe.yml` 跑喺 `[self-hosted, macOS]`（Mac mini，
guardian 訊息叫佢 `mac-mini-rss`）；guardian、fast-watch、CI 跑 GitHub-hosted
Ubuntu。「網站冇 update」十居其九係 runner 層出事，唔係 build.py 本身：

- **Runner**：launchd service，以 user `nary` 身份跑。launchd 繼承嘅 PATH 好窄
  （冇 Homebrew），所以 workflow 用 `/opt/homebrew/bin/python3.13` 喺 checkout 外面
  建 venv（`$HOME/rss-news-venv`，site-packages 跨 run 保留），再將 venv 同
  Homebrew 加入 `GITHUB_PATH`——唔好改返用 `python` 隨 PATH 解析。
- 卡死 run 由 guardian 負責 cancel；斷更超過 75 分鐘 guardian 會補 dispatch。
- 診斷：`gh api repos/dllmdllm/rss-news/actions/runners`（offline?）→ 喺 Mac mini
  查 runner service 同 `_diag` log。Runner 長時間 offline 後 queue 入面嘅 run
  可能 wedge：cancel 晒 stuck runs 再 `gh workflow run update.yml`。
- Windows 時代（`windows-home`、LocalSystem service、Task Scheduler dispatch、
  PowerShell 引號規則）已退役；git history 有舊記錄。

---

## Claude Code 設定

`.claude/`（gitignored，不入 repo）：

- **Hook：`hooks/block-env-edit.py`**（PreToolUse）— 擋 `Edit/Write/MultiEdit` on (1) `.env`（保護 `OPENAI_API_KEY` / `NTFY_TOKEN`），(2) 任何 `docs/data/` 之下嘅 generated artifact（`articles.json` / `analyses.json` / `embeddings.bin` etc. — 改源頭，唔好手改 output）
- **Hook：`hooks/pycompile-check.py`**（PostToolUse）— 改完 `.py` 即時跑 `python -m py_compile`，秒級 catch syntax / indent error，特別針對 `scrape.py` 嘅自訂 parser
- **Hook：`hooks/bump-sw-cache.py`**（PostToolUse）— 改完 `docs/index.html` / `docs/article.html` / `docs/js/**` / `docs/css/**` / `docs/vendor/**` / `docs/manifest.json` 後自動 bump `docs/sw.js` 嘅 `CACHE` version，迫 iOS Safari / SW 重抓新 asset（避免黑屏 / stale UI bug）
- **Hook：`hooks/run-related-test.py`**（PostToolUse）— 改完 source / frontend 即時跑對應 pytest（`src/<x>.py` → `tests/test_<x>.py`；`docs/js/*` / `docs/sw.js` / `docs/*.html` → `tests/test_frontend.py`；`build.py` → `tests/test_build.py`），90s timeout，失敗 surface 返畀 Claude 即時 fix
- **Skill：`skills/project-conventions/SKILL.md`** — 指返落面「設計決定」一節（唔再複製內容，見下面 ✅ 註）
- **Skill：`skills/add-feed-source/SKILL.md`**（user-invocable `/add-feed-source`）— 加新 RSS / 新聞源嘅 workflow：分類、parser 選型、feeds.py entry、smoke test、CLAUDE.md 同步
- **Skill：`skills/diagnose-feed/SKILL.md`**（user-invocable `/diagnose-feed`）— 單一 feed triage：跑 `diagnose.py <name-pattern>`，stage 化打印 fetch → scrape → preview（可選 `--analyse`）。⚠️ `diagnose.py` **唔喺 repo**（git history 都冇，2026-12-14 審計），呢個 skill 要先補返個 script 先用得
- **Skill：`skills/release-frontend/SKILL.md`**（user-invocable `/release-frontend`）— 前端 release checklist：verify SW cache bump → `pytest tests/test_frontend.py` → vendor `?v=` token → conventional commit → push（注意 `update.yml` push event path filter 唔包 `docs/**`，前端 push 唔會自動 trigger workflow，要等下一個排程（30 分鐘／夜晚 1 小時）或手動 dispatch）
- **Subagent：`agents/async-timeout-reviewer.md`** — review 任何 timeout 改動（`asyncio.wait_for` / cloudscraper fallback / GH Actions `timeout-minutes`），確保三層 nested timeout 唔會錯位
- **Subagent：`agents/feed-parser-reviewer.md`** — review `src/scrape.py` 嘅 per-site parser 改動（`_build_hk01_content` / `_build_tvb_content` / `_NOWSNEWS_JUNK_RE` / `_add_featured_image` / cloudscraper fallback），catch silent regression（parser 返空 → fallback trafilatura → SEO preview only）
- **Global Skill：`andrej-karpathy-skills:karpathy-guidelines`**（user-scope plugin，唔喺本 repo 入面）— 寫 / review / refactor code 時應該套用，避免 overcomplication、做 surgical change、surface assumptions、define verifiable success criteria
- **MCP server：`context7`** — Library doc lookup（fetch 即時 React / aiohttp / trafilatura / feedparser docs，避免 hallucinate API）
- **MCP server：`github`** — GitHub repo / Actions / PR 操作（list workflow run、download log、re-dispatch、status check）
- **`settings.local.json`** — 個人 permission allowlist + hook 設定（PreToolUse + PostToolUse）

✅ 2026-07-25：`project-conventions` skill 由「設計決定」嘅逐字副本（276 行、
16 個章節全部重複）改成幾行指路。**本文件係唯一來源，冇同步負擔。**
原因：CLAUDE.md 每個 session 都自動載入，個 skill 一觸發就會喺已經有嗰份之上
再疊多一份，即係 Anthropic 講嘅 over-constraining（[context engineering
rules](https://claude.com/blog/the-new-rules-of-context-engineering-for-claude-5-generation-models)）。
**加新設計決定寫喺下面就得，唔好再開副本。**

📄 **文檔分工**（同上面同一個道理——只放每次都要嘅嘢喺自動載入嗰份）：

| 檔案 | 幾時入 context | 放乜 |
|---|---|---|
| `CLAUDE.md` | **每個 session** | 規則、invariant、⚠️ 陷阱 |
| `DESIGN-HISTORY.md` | 手動 Read | 案發經過、實測數字、試過唔得嘅方向 |
| `AGENTS.md` | Codex 等讀 | CLAUDE.md 嘅完整鏡像 |

- 寫新嘢之前問一句：**「下次改 code 嗰陣要唔要知？」**要 → CLAUDE.md；
  「係咪真係要咁做」先要 → `DESIGN-HISTORY.md`，喺 CLAUDE.md 留條連結
- **AGENTS.md 唔好手改**：`python tools/sync_agents_md.py` 生成
  （`--check` 淨係驗唔寫）。`tests/test_docs_sync.py` 會 catch 兩邊唔一致、
  同 CLAUDE.md 指去 `DESIGN-HISTORY.md` 但 anchor 唔存在。
  之前人手同步，靜靜哋分岔咗六個星期先發現

---

## 設計決定（勿輕易修改）

以下係經過 debug 確認的非顯而易見決定，修改前請先了解原因。

### AI provider：OpenAI（`src/llm_client.py`，2026-12-11 起）

MiniMax plan 冇續：2026-11-04 起每個 request 都 HTTP 429，`analyses.json` 由
11-09 起係空，每個 build 白燒 ~370 秒 retry，37 日冇人知。全部 AI 模組
（analyse / 標題同全文翻譯 / panel / entity / 每朝簡報）共用 `post_messages()`：

```
POST https://api.openai.com/v1/chat/completions   （OPENAI_BASE_URL 可改）
Authorization: Bearer <OPENAI_API_KEY>
model: OPENAI_MODEL，預設 gpt-6-luna；max_completion_tokens；reasoning_effort: none
```

- **reasoning 一定要關**：reasoning tokens 計入 `max_completion_tokens`，開咗 JSON 答案
  會被截斷。`OPENAI_REASONING_EFFORT` 設做空字串先會唔送呢個參數（俾唔接受佢嘅
  兼容 provider 用）；model 回 400 指明 `reasoning_effort` 就自動去走再試一次。
- **唔好 retry 嘅錯**：OpenAI 用 429 同時代表 rate limit 同冇額度。`insufficient_quota`、
  billing、`invalid_api_key`、`model_not_found`、401／403、
  `unsupported_country_region_territory` 都係 fatal：開 per-process circuit，之後嘅
  call 即刻返 `{"type": "circuit_open"}`，唔再發 request。普通 429／5xx 先 retry。
- ⚠️ **OpenAI 唔支援香港**（官方支援地區清單冇香港，2026-12-11 核實），清單寫明喺
  唔支援地區用可能會封 account。Mac mini 用香港網絡出街就會收 403。唔好用 VPN／
  轉發去避；要喺香港用就揀支援香港、兼容 OpenAI 格式嘅 provider（設 repo secret
  `OPENAI_BASE_URL`／`OPENAI_MODEL`／`OPENAI_API_KEY`，唔使改 code；`update.yml`
  會傳落 build，pre-flight TCP 檢查亦跟 `OPENAI_BASE_URL` 嘅 host）。
- **斷線告警**（`src/ai_health.py`）：fatal 錯即刻、其他全失敗（≥3 個失敗、0 個成功；
  連線／TLS／timeout 都計失敗，我哋自己 budget 嘅 cancel 唔計）或者分析回覆全部
  唔合格持續 60 分鐘先 ntfy 一次，之後每 24 小時提一次，
  恢復發 🟢。⚠️ **只有真正收到 HTTP 200 先算恢復**：一個 build 冇發 request（全部
  cached、budget 用晒）係「冇觀察」，保留原狀態同 backoff，唔可以當恢復。fatal 之後下個 build 起停晒 AI，每 60 分鐘
  先試一次（endpoint／model 改咗就即刻試），免得冇錢／被封嘅 account 每個 build
  都俾人打。State 喺 `docs/data/ai_health.json`，**一定要喺 `stage_outputs()`**；
  只存機器碼同 endpoint+model 嘅短 hash，永遠唔存 key 或 provider 原文。
- 換 model／provider 會令 `ANALYSIS_VERSION` 等版本 hash 改變：舊分析唔會綁落新輸入，
  照正常配額重做。

### scrape 超時架構

`scrape_all()` 設有 **4 分鐘總超時**（`asyncio.wait_for(..., timeout=240)`）：

```python
results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=240)
```

原因：`cloudscraper` 在 thread pool executor 執行，即使設 HTTP timeout，底層 TLS/CAPTCHA
邏輯仍可能無限掛起。`asyncio.wait_for` 不能殺線程，但能讓 event loop 繼續，避免整個
build 卡死。超時後用舊有 content 繼續後續步驟。

`cloudscraper` 呼叫額外包一層 `asyncio.wait_for`（`_FALLBACK_TIMEOUT + 5`）。

### build.py 全局超時

核心 enrichment 共用 `CORE_BUDGET_SECONDS = 740`，每步取自身上限與剩餘 budget
較細者；保留 110 秒俾 fallback、聚類及同步保存。外層取消 main 時，如果已取得
文章批次，會保存部分成果再拋出 CancelledError；fetch 未完成就保持原檔。
⚠️ 850 秒係 cooperative timeout，唔會中斷同步 code 或殺死 executor thread；
workflow timeout／guardian 仍然需要保留。

```python
asyncio.run(asyncio.wait_for(main(), timeout=850))  # ~14 分鐘
```

配合 workflow `timeout-minutes: 25`，確保 job 不會無限運行（25 嘅原因見 update.yml 註釋：慢網日 checkout 可食 10 分鐘）。

`compute_embeddings`（`src/embed.py`）2026-07-21 起改做 async，內部用
`asyncio.create_subprocess_exec` 起 `python -m src.embed_worker` 跑真正
嘅 sentence-transformers 計算（`_compute_embeddings_sync`），逾時
`proc.kill()`。之前用 `loop.run_in_executor` + `wait_for` 有個死角：
cancel 個 wait_for 淨係停止等待，唔會真正殺咗個 thread（Python 冇 API
殺 thread），而且 `asyncio.run()` 自己收尾嗰陣（`shutdown_default_executor`）
會等呢條背景 thread 行完先返，一 hang 就算全局 `wait_for(850)` 都救唔到，
成個 `python build.py` process 卡住。Subprocess 可以真.SIGKILL，冇呢個
問題。

### lxml 會 segfault 成個 process（`faulthandler` + 快失敗 retry）

`build.py` 開頭一定要保留 `faulthandler.enable()`。lxml 個 C extension
（`etree.cp313-win_amd64.pyd`）會喺 scrape 中途 access violation
（`0xC0000005`）殺死成個 interpreter——2026-07-20→30 中咗 11 次，約 1.5% build。

⚠️ **呢種死法喺 Actions log 係完全隱形**：native crash 唔會 unwind 上 Python
（冇 traceback），而 stdout 喺 pipe 底下 block-buffered，process 被 OS 殺嗰下
buffer 一齊冇——log 得返一句 `exit code 1`，零 output。見到呢個 pattern
（~12 秒、冇 output、exit 1）**唔好去 debug build.py 邏輯**，去查 runner 機嘅
native crash 記錄（Windows 時代係 Application event log；macOS 喺
`~/Library/Logs/DiagnosticReports`）。`faulthandler` 就係為咗令下次唔使再咁查。

`update.yml` 個 build step 快失敗 retry 一次。⚠️ **判斷條件係 elapsed time
（<420s）而唔係 exit code**——build.py 自己 850s 逾時嗰陣一樣係 exit 1，
retry 嗰個會爆 `timeout-minutes: 25`。

→ 案發經過、點解未改 scrape parsing 路徑：[DESIGN-HISTORY.md](DESIGN-HISTORY.md#lxml-crash)

### fetch per-feed 超時

`fetch_all()` 每個 feed 包一層 `asyncio.wait_for(75s)`。冇呢層嘅話，
單一 feed 卡死（而家最慢係 Yahoo 科技，要逐篇開文攞日期）會食晒 build.py 嘅 150s fetch
budget，**全部來源**都 fallback 去舊文章；有咗就只係嗰個 feed 降級。

### HK01 全文抓取（`_build_hk01_content`）

HK01 係 Next.js app，article body 全靠 client-side hydration，trafilatura 只能見到
SEO 預渲染的少量文字。從 `__NEXT_DATA__` 抽出完整內容：

- 路徑：`props.initialProps.pageProps.article`
- **第一段在 `article.description`**，不在 `blocks` 內（blocks 從第二段開始）
- blocks 結構：`summary`（字串陣列）、`text`（`htmlTokens` 列表之列表）、`image`、`gallery`

```python
# 必須先 prepend description
parts.append(f"<p>{_html_escape(description)}</p>")
# 然後才處理 blocks
```

### TVB News 全文抓取（`_build_tvb_content`）

TVB News 係 Next.js app，內容在 `__NEXT_DATA__`：

- 路徑：`props.pageProps.newsItems`（直接是文章 dict，不是 nested）
- 文章正文：`newsItems.desc`（純文字，`\n` 分段）
- 圖片：`newsItems.media.image`（list，`default: true` 的為主圖，用 `big` URL）

trafilatura 在 TVB 只能抽出「繁简 無相關新聞內容」，必須用自訂解析器。

### Yahoo 科技全文抓取（`_build_yahoo_content`）

Yahoo 嘅「其他人也在看」欄**嵌住成篇完整推薦文章**（唔止連結），所以 trafilatura
會將完全無關嘅新聞掃埋入正文，再餵落 `analyse.py` 污染摘要／標籤／topic。

鎖死最窄嘅純內文容器：

```python
_YAHOO_BODY_SELECTOR = "section.module-article-body div.atoms"
```

`div.atoms` 以外全部係 chrome（麵包屑、重複標題、byline、出版商 logo）。
入面仲有「廣告」spacer 段落，用 `_YAHOO_AD_MARKER_RE` 濾走。
⚠️ 「其他人也在看」推介欄其實喺 `div.atoms` **入面**（2026-12-11 實測 62/118 篇
中招，佔佢哋正文中位數 77%）：由 `src/boilerplate.py` 喺個標題度截斷，見下面
「已核實來源樣板清理」。

⚠️ **驗 parser 要讀返抽到嘅文字，唔可以淨係量長度**——垃圾正正係撐大字數嗰樣嘢，
所以污染咗嘅版本反而「睇落健康」。乾淨版每篇得 500-1,800 字（多數係短快訊）。

→ DOM 調查數據同當時個判斷失誤：[DESIGN-HISTORY.md](DESIGN-HISTORY.md#yahoo-body)

### NowsNews 瀏覽器兼容提示

Now News 頁面含瀏覽器兼容提示，trafilatura 會抽出：

```
抱歉，我們並不支援你正使用的瀏覽器。為達至最佳瀏覽效果...
```

在 `_process_html_sync` 後用 `_NOWSNEWS_JUNK_RE` regex 過濾。

### `_add_featured_image` 插入位置

縮圖必須插入 `<body>` **內部**，而不是字串最前：

```python
# 正確
content.replace('<body>', f'<body>{img}', 1)
# 錯誤（img 被 innerHTML 忽略）
img + content
```

原因：`BeautifulSoup` 會將 HTML fragment 包成完整 `<html><head></head><body>…</body></html>`
結構，`<img>` 若在 `<html>` 之前，瀏覽器 `innerHTML` 賦值時會忽略。

### scrape 前重用已核實正文、記住被拒（2026-12-11）

Feed 每個 cycle 都由零砌 row，舊文冇正文。之前每篇重新列出嘅文都入 scrape
queue，仲掛住舊 `pending-budget` label 排頭位，新文永遠輪唔到（am730 391 篇有
351 篇錯 label，最新嗰批冇全文）。而家 build 喺 scrape 前：

- `_hydrate_verified_bodies()`：同 identity 嘅上一版已核實全文（同 post-scrape
  retention 一樣嘅驗證：sidecar `fallback == "none"`、hash 吻合）即刻還原，標
  `available`。Scrape queue 先俾冇全文嘅（之前 defer 嘅先、同組最新先），**用剩
  嘅 slot 先 refresh 已有全文**（最新先），per-source budget 唔變。Refresh 未完成
  就保留原正文 `available`；refresh 失敗照舊披露「最新嘗試未取得全文」。
- **Budget defer 唔係失敗**：`rss-budget` 唔可以產生 `content_retention` 通知
  （之前 756 篇假通知）。真失敗嘅通知會一直留到下次真正嘗試。
- `_carry_known_denials()`：上一版 `failed` 兼 `rss-blocked`／`rss-tls-error`／
  `rss-unsafe-url`（WordPress API 來源連 `rss-http-error`）嘅文，唔再每 build 去
  撞同一頁（法庭線一日 ~1,150 次 HTTP 520），直接用今次 RSS／API 文字。

### 已核實來源樣板清理（`src/boilerplate.py`）

喺 `_finalize_article_body()` 入面跑（先核對舊 hash、改完重綁 hash、失效舊引文），
所以新抓同已儲存嘅正文都喺 AI 分析之前清走。每條規則都要寫明來源同精確特徵
（2026-12-11 喺已儲存正文點過數）：Yahoo「其他人也在看」標題及之後全部；
星島開頭「發佈時間／更新時間」戳；東網結尾「on.cc東網」同兩句東方日報推廣；
WeekendHK／GoTrip 帶 `utm_source=faq` 嘅 FAQ 問答對（之後嘅圖片來源 credit 保留）；
HK01「（全文完）」及之後推廣；RTHK `sdc.rthk.hk` 1x1 追蹤圖。
cnBeta：trafilatura 漏咗正文嗰陣會執成個側欄（「最新資訊」→「編輯精選」→熱門評論→
相關文章→Top 10，2026-12-12 實測 1/78，原文五段只剩導言）；「最新資訊」下一個標題係
「編輯精選」、而兩個中間最多得載入字（≤ 20 字，例如「加载中...」）先刪。
新 scrape 撞到就唔當全文：用 RSS 導言（cnBeta RSS 只有一段）標 `rss-page-widgets`
（partial，閱讀頁顯示「正文未完整」），下個 build 照常再試。已儲存嘅中招正文清完都係
標 `rss-page-widgets`，`_verified_prior_body()` 亦唔會當佢係已核實全文還原（Codex #63）。
清完乜都唔剩就係 minimal，`body_status` 標 `failed`，同 scrape 一致（審計 2026-12-13）。

- 規則只刪唔加、idempotent，冇改動就原 byte 返回（唔好重新 serialize）
- ⚠️ **唔好憑一頁估 pattern**；加規則要先喺已儲存正文點數，test 要包括「正文入面
  出現同一句」唔誤刪
- 清理會令舊文 `content_updated_at` 變一次（正文 bytes 真係改咗）

### 未來日期

Feed row 日期遲過而家 +5 分鐘就排除（`fetch._exclude_future_rows`，intake ledger
記 `future-publication-date`），retention 亦唔帶落去：未來日期永遠唔會過 30 小時
窗口，前端又會收起，結果一直留喺數據（星島一篇 RSS 寫 2027-03-10，原文係
2026-12-10）。

### GitHub Actions push 策略

Generated data push follows `update.yml`: fetch current main, compare the
source/assets with the tested SHA, then restack only the explicit generated
paths using a checked mixed reset. Source changes abort and require a new
normally tested build. A Git error aborts; retries are bounded and never forced.
Never use `rebase -X ours` as a generic repair: it can choose the wrong source
revision. Recovery archives and reviewer evidence are retained before publication.

Trust is limited to the resolved RSS checkout per Git command. No wildcard,
permanent trust, ownership, credential or branch-protection change is authorized
by routine publication. See `GIT-RUNBOOK.md` for operator checks and rollback.

### `site` branch：data 搬離 main（2026-12-11 起分步進行）

Repo 已經 6.1 GB，因為每個 build 都將 generated data commit 入 main。計劃：
1. ✅（試行中）`update.yml` 嘅 `Publish site branch`：發布之後將同一個 revision 嘅
   `docs/` + `config/` 砌成**一個冇 parent 嘅 commit**，`push --force` 去 `site`，
   每個 build 蓋過，history 唔會累積。Pages 仲係由 main 出，呢步失敗只 warn。
2. ⬜ Owner 喺 GitHub Settings → Pages 將 source 改做 `site` branch（`/docs`）
3. ⬜ 確認公開網站同 `site` 一致之後，先停止 commit data 入 main，guardian／
   fast-watch／verify 改讀 `site`
4. ⬜ 清走舊 history 要改寫 history，另外決定

⚠️ `site` 嘅 force push 只限呢個 branch；main 嘅發布規則（唔 force、mixed reset
restack）唔變。

### 圖片 hotlink 保護

`docs/article.html` 所有 `<img>` 設有：

```javascript
img.referrerPolicy = "no-referrer";
```

明報、RTHK 等驗證 Referer header，`no-referrer` 可繞過。
`<meta name="referrer" content="no-referrer">` 亦在 `<head>` 作雙重保障。

### analyses.json cache 結構

```json
{
  "article_id_12char": {
    "summary": "・重點1\n・重點2",
    "score": 8,
    "tags": ["標籤A", "標籤B"],
    "sentiment": "negative",
    "topic": "標準化話題名稱",
    "key_sentences": ["句子1", "句子2"]
  }
}
```

- `score: null` → migrate 過來的舊 entry，下次 build 重新分析
- `topic` 用於 `cluster_articles()`：相同 topic 歸為一組
- **短摘要（2026-10-24 22:14 用戶批准）**：新生成回到 PR34 前嘅精簡風格，目標
  5至8點、每點約10字；唔再要求五點兩句，亦唔會因點數不足丟棄可用內容。
  新短摘要用 `summary_format=1`／`summary_status=short`，來源不足可少寫或留空並
  明示 limited。只用來源事實，唔加外部資料、重複或湊數；可選逐點引文只喺逐字
  核對成功先標可核對，未附／無效引文保留「未核實」，唔假稱已驗證。
  發布同樣核對短摘要嘅實際輸入／版本、metadata/body hash同所有提供嘅引文。
  現有長摘要、partial同limited原樣相容保留；格式2仍按原點／句／引文規則驗證，
  唔將舊長摘要強行壓短、重標完整或清空快取。UI唔再承諾例行升級五點兩句。
- **既有格式2部分摘要（2026-10-24 用戶批准）**：唔因未達舊五點兩句而丟棄可用內容。
  生成回覆逐句保留句子及原位逐字引文齊備嘅內容，再核對實際輸入／正文；
  同一點嘅壞句唔拖累好句，壞點唔拖累其他點，唔補句或重新配對缺失引文。
  未達標用 `summary_status=partial`
  同可見「摘要未完整」，唔假稱來源不足；只有明示來源不足先用 limited。
  無任何可核對內容嘅回覆唔可覆蓋有效舊摘要或寫成成功快取。持久化／發布仍嚴格核對
  點、句、引文、字串及 hash 一致；有效 partial 重用同一輸入，唔為湊數重做付費分析。
  回歸要包括四點完整內容、一個壞點、缺引文／無依據、舊摘要保留、取消寫 cache，
  同手機／桌面卡片、搜尋及閱讀頁嘅 partial／complete／limited 顯示。
- Prompt hash 仍決定新分析版本。現有有效摘要按各自原版本核對實際輸入後直接重用，
  唔因回復短摘要而排隊付費升級、清 cache或重綁舊 hash；更正輸入唔可以還原舊分析。
  limited 結果可快取，唔為湊點重試；無手動付費 backfill 或增加 token/call 上限。
- **第一階段免費修復（2026-10-24）**：`tools/plan_summary_recovery.py` 只產生離線
  review plan，唔會修改 snapshot、cache 或發布資料。歷史完整版重用要逐筆重驗同一
  publisher/文章 ID、歷史及當前 sidecar hash、原版本實際輸入 hash、每句原位引文及
  當前正文支持；標題或輸入更改就拒絕。套用前須再驗整筆 fingerprint，保留手動修改、
  正文、媒體及其他分析欄位；實際資料還原另需發布批准。
  五點兩句嘅 `partial` 亦要通過上述核對先可改成 complete；只改標記唔算補回摘要，
  明示 limited 唔可以只憑點數清除。回歸包括錯 ID、變更輸入、壞 sidecar、錯引文、
  手動修改、cache/index/正文一致性同取消後既有結果保留。
  `content_quality.text_status` 區分 available、image-only、title-only、boilerplate、
  withdrawn、unavailable；後五者唔送付費分析。來源不足顯示實際原因，唔承諾摘要稍後
  補上。圖片／placeholder 唔當成功全文 cache；撤稿唔復活舊新聞，boilerplate
  只用已核實來源嘅精確特徵。任何重新取文仍受原來源配額、請求／時限及拒絕停止規則。
- 分析被 build 時限取消時，亦要把已完成結果原子寫入 cache，唔可以只靠每20篇
  checkpoint。付費分析前先按原輸入 hash 還原已發布結果（包括明示 limited 空結果），
  修復缺失 cache；更正過嘅正文／標題仍須重新核對。相同來源配額內先處理缺摘要，
  再升級仍有可用舊摘要嘅格式，唔增加並發、重試、token 或時限。
- **標題翻譯重用（2026-10-24）**：英文來源嘅 fresh RSS 回應唔代表每篇標題改咗。
  `title_translation` 綁定 publisher 身分、來源名稱、原標題／SHA256、翻譯版本同譯文
  SHA256；全部吻合先可重用已發布譯題，狀態用 cached。缺歷史綁定、譯文被修改或
  原標題／身分／翻譯版本改變均當 miss，沿既有來源配額處理，唔重綁舊分析 hash。
  原標題保留供核對；機械欄位唔需要增加 UI。分析仍按實際標題、正文同來源資料
  嚴格驗證；title cache 命中唔會豁免正文／引文驗證。測試要包括連續兩次 fresh 200
  同一原標題保持五點、數字／否定詞等真改動、304、缺綁定、壞 hash、失敗／取消，
  同已完成 chunk 喺其他 chunk 取消時仍保留。發布後觀察既有週期嘅逐篇 title cached
  狀態及分析輸入／整筆快取；aggregate cached 數字唔係該篇重用證據。
- `key_sentences`：文章閱讀頁 2026-05-23 redesign 之前有做過 substring
  highlight；而家已喺 article-reading.js 恢復，關鍵句清單亦保留。
  translate_content.py 一定要行喺 analyse.py 之前，保持 key_sentences
  同顯示正文用字一致，否則逐字標示會配對唔中。

### Mobile view class 命名（`docs/index.html`）

Body 嘅 view state class 係 `mobile-${view}`（`mobile-home` / `mobile-ai` / `mobile-search` /
`mobile-settings`），所以**設定面板嘅 class 一定要係 `.mobile-settings-panel`，唔可以係
`.mobile-settings`**——settings view 時 body 都有 `mobile-settings` token，一條 bare
`.mobile-settings { display: none }` 會連 body 一齊藏，成頁黑屏兼經 localStorage persist
（2026-07-12 修復；之前一直誤當 SW stale cache 醫）。Inline script 亦只會喺
`max-width: 800px` 先加 mobile class，desktop 唔受舊 localStorage 影響。

### 手機版 ≤800px；801–1180px 用兩欄（平板／摺疊機打橫）

iPhone Duo 內屏打橫係 951 CSS px 闊、得 ~600px 高（iPad 打橫 1024 都喺呢個範圍）。
桌面三欄喺度會擠爆：文章頁「大」字體下左 280 + 右 400，正文得 ~270px、閱讀時間
一字一行；首頁 topbar 個 300px 模式掣壓住搜尋（2026-12-12 owner：完全不可接受）。

- 文章頁：正文 + 右欄（AI → 同來源新聞），返回掣搬入工具列；收埋 AI 就正文全闊
- 首頁：分類變正文頂一行打橫碌嘅 chip（展開嘅來源跟喺後面），AI 工作台留右欄
- **手機版界線係 800 唔係 900**：Safari 開垂直分頁食 ~85px，內屏打橫得 ~866px，
  用 900 會跌返手機版（底部 tab bar 喺 ~585px 高嘅打橫畫面，owner 截圖 2026-12-12）。
  CSS、inline script、`index.js` 同 `reader-loop.css` 全部用 `max-width: 800px` /
  `min-width: 801px`，`test_mobile_breakpoint_is_the_same_in_every_file` 守住漏改
- 801–900px 收起「優先／最新／綜合」嘅 emoji（`.mode-icon`），等搜尋格唔會縮到
  得 60px；topbar 係 sticky，打橫唔好拆兩行
- 首頁頭條圖 `.lead-media` 一定要 `width: 100%`：`aspect-ratio` 加 `max-height`
  會將高度上限換算成闊度上限，卡闊過 427／480px 就變「圖喺左、右邊一片空白」
- `tests/test_foldable_layout_browser.py` 守住五種姿勢：外屏 382、內屏打直 669、
  打直＋垂直分頁 584 維持手機版；打橫＋垂直分頁 866、打橫 951 用兩欄（正文闊度、
  冇重疊、topbar 一行）；1280px 以上三欄。改 breakpoint 要五種姿勢重新截圖睇過

### articles_index.json 係 homepage payload

`docs/js/index.js` 讀 `articles_index.json`（slim：冇 key_sentences / entities / url），
schema 唔齊（舊 build）會 fallback `articles.json`。改 build.py 嗰段 index_payload 時
記住 index.js 嘅 `payloadIsComplete()` 檢查 `summary` + `sources` + `trending_topics`。
兩頁 fetch 都改咗用 `cache: "no-cache"`（ETag 304），唔好加返 `?${Date.now()}`。

欄位由 `src/index_projection.py` 嘅 `INDEX_FIELDS` 決定（writer 同 validator 共用）：
**只放頁面真係讀嘅欄位**。2026-12-11 拎走冇頁讀嘅 provenance（`canonical_url`、
`url_aliases`、publisher ids、`fetched_at`、`source_modified_at`、
`translation_reason`、`title_translation_status`、`summary_evidence_status`），
佢哋留喺 `articles.json`；index 由 4.85 MB／gzip 766 KB 降到 ~3 MB／~530 KB。
`test_homepage_projection_only_carries_fields_a_page_reads` 守住：加欄位之前先有頁讀。
⚠️ `tools/daily_report.py` 都讀呢份 index（`analysis_status`、`summary_points`、
`body_status` 等），個 test 將佢計做讀者——拎走欄位前要睇埋佢，唔係每朝報告會
變 0%。2026-12-12 隨今日輿情拎走 `sentiment`。
`duplicate_count` 係特登保留嘅重複組 provenance。文章頁讀成份 `articles.json`，
timeout 20 秒（慢速流動網絡）。

### 測試唔可以寫真 docs/data/

`src/panel_digest.py` / `src/entity_digest.py` / `src/breaking_alert.py` / `src/keyword_alert.py`
（`VAULT_PATH`／`CONFIG_PATH`）/ `src/source_health.py` / `src/ai_health.py` / `src/daily_brief.py`
各自有 module-level 絕對輸出路徑（唔跟 `build.DATA_DIR`）。任何跑 `build.main()` 嘅 test
必須 monkeypatch 晒呢啲路徑，否則 dry run 會改寫真數據（試過 wipe `panel_digests.json`；
2026-07-20 `keyword_alert.VAULT_PATH`/`CONFIG_PATH` 都中過一次，見下）。

### 關鍵字監控：快速通道 + vault sync（`src/fast_watch.py` / `src/keyword_alert.py`）

得一條 ntfy 通道：`fast_watch.py`，獨立 `fast-watch.yml`（ubuntu，5 分鐘，
00:00-07:00 HKT 除外），淨查星島頭條/am730/TVB新聞嘅標題，唔 scrape 唔叫 AI。
**刻意唔碰 `docs/data`、唔 git push**（避免同主 build 撞）。
**壞咗要紅**（2026-12-14 審計）：三個 source 全部抓唔到、ntfy 送唔到、逾時、冇
`NTFY_TOKEN` 都 exit 1，但一定 save 完 state 先 exit（未送嘅 alert 留返下輪再試）。
5 分鐘一次，所以節流：由好轉壞嗰下紅一次，之後每 `FAILURE_REMIND_HOURS`（6h）
先再紅，中間只出 `::warning::`；狀態喺 state file 嘅 `health`。
隨 build 跑嘅慢速通道 2026-07-22 停用、2026-12-12 刪走；`keyword_alert.py` 而家
淨係 parse 清單同做 vault sync。

**清單來源**：vault（`RSS News - Watch Keywords.md`）→
`sync_watch_keywords_from_vault()` → `config/watch_keywords.txt`。
⚠️ 呢個 config **同 `trending_keywords.txt` 都要喺 `update.yml` 嘅
`stage_outputs()` 入面**（快速通道喺 ubuntu 見唔到 vault，靠 checkout 攞）。
⚠️ Vault note **一定要有 `## 關鍵字清單` 標題**，搵唔到就整個拒絕同步（fail-closed，
避免將說明文字當關鍵字寫入）。
⚠️ `VAULT_PATH` 仲係 Windows 時代嘅 `C:\Users\Nary\...` 路徑；搬去 Mac mini 之後
呢個 sync 係靜靜哋 no-op（2026-12-12 發現），config 停咗喺 Windows 時代最後一次
sync 嘅內容。改返之前要問 owner vault 喺 Mac mini 邊度。

**Match 規則**：字面 substring、唔分大小寫、OR——"OpenAI" 唔會 match "ChatGPT"，
中英對照/品牌/人名要列晒。

**`context:` directive**：關鍵字前面一行 `context: 港人, 本港, 本地, 香港`，令之後
每個字都要連同其中一個 context word 一齊出現先算 match；單獨一行 `context:` 解除。
Parse 喺 `_parse_keyword_rules()` → `WATCH_KEYWORDS` + `KEYWORD_CONTEXT`，
`fast_watch.py` 嘅 match function 食呢個 dict。現套用喺交通意外組／死亡組／自殺組／暴雨組。

**去重**：冇 clustering，淨用 keyword cooldown（`KEYWORD_COOLDOWN_MINUTES=30`）。
⚠️ **Cooldown 一定要逐篇 check + send 完即時更新**，唔可以喺 loop 之前一次過計
eligible list（試過一個 run 內 3 篇同 keyword 齊齊送晒）。

⚠️ **快速通道嘅 `seen` 唔可以淨靠 article id**（2026-07-25）：id 係 `md5(url)`，
而好多 source 個 url 帶住分類同標題 slug（am730 個樣係
`/財經/1043642/黃仁勳開x帳號談ai-...`）。網站改分類、執下標題就換咗 md5，
成篇文喺 `seen` 眼中「復活」再 alert 一次——實際中過（同一篇 am730 文 12:02
同 13:02 各推一次；查過 cache 鏈完整、`seen` 由 1918 升到 1934，唔關 state
遺失事）。`_seen_keys()` 而家同時記 `id` 同 `source|標題`。**兩個都要記**，
唔係 deploy 嗰下舊 state 只有 md5 id，窗口內全部文會一次過當新文洗版。
Now 新聞 換 `newsId` 重發同一篇都係同一個病（實測 articles.json 有 5 組）。

⚠️ **「5 分鐘」係輪詢間隔，唔係端到端延遲**：實測一篇 am730 文標示 11:15
出街，但 11:17–11:57 每 5 分鐘一次嘅 run 全部見唔到，12:02 先 match 到——
即係篇文到 ~12:00 先入到 am730 個 sitemap。源頭幾時放出嚟控制唔到，
workflow 再密都冇用。

**Google Trends**（`src/trends_watch.py`）：`sync_trending_keywords()` 跟 build 同
頻率 fetch，**每次完全覆寫**（唔累積）。`MIN_KEYWORD_LEN=2` 濾走單字；標題經
`zhconv` 轉香港繁體（唔轉就永遠 match 唔中繁體內文）。快速通道合併
`WATCH_KEYWORDS` + trending 先 match；trending 字冇喺 `KEYWORD_CONTEXT` 登記，
所以自動當冇 context 限制。

**Trending 獨立節流**：`TRENDING_COOLDOWN_MINUTES=90`（curated 用 30）+ 細 quota
（`MAX_TRENDING_ALERTS_PER_RUN=1`），免得日常熱話擠走人手揀嘅字。
判斷「係咪 trending」：喺 trending 清單但唔喺 `WATCH_KEYWORDS`（兩邊都有當 curated）。
訊息會加 ` (From Google Trend)` 標籤。

⚠️ **Test isolation**：任何用到關鍵字嘅 test 都要 monkeypatch
`TRENDING_KEYWORDS`（`fast_watch`，module-level）同 `KEYWORD_CONTEXT`，否則會撞中
真實 synced config。`tests/test_fast_watch.py` 已有 autouse fixture。

→ 點解會演變成咁（五次改動嘅來龍去脈、試過唔得嘅方向）：
[DESIGN-HISTORY.md](DESIGN-HISTORY.md#keyword-watch)

### 每朝 AI 簡報（`src/daily_brief.py`，2026-12-12 復活）

07:00 HKT 之後第一個 build 用 OpenAI 綜合過去 24 小時 top stories（有 AI 摘要、
每 cluster 一篇、按 score 排、最多 15 篇）寫一段早報同 3 至 6 條重點，存
`daily_brief.json`，用 ntfy 推一次。成本：正常一日一個 request。

- **每日封頂 `MAX_DAILY_REQUESTS`（4）個真正發出嘅 request**，用量記喺
  `attempt_date`／`requests`：壞輸出或 API 錯唔會令之後每個 build 都再俾錢
  （Codex review 2026-12-12）。circuit open 冇發 request，唔計。12:00 之後唔生成。

- **同一日唔會為咗通知重新生成**：ntfy 失敗留 `ntfy_delivery_pending`，之後嘅
  build 用已存文字重試，過咗 12:00 唔再推（前端都係中午收起早報卡）。
- 重點一定要對應輸入新聞 id，對唔到就丟（寧願少一條，唔出冇出處嘅）；少過 3 條
  或者冇正文就當失敗，保留上一份。記低 `input_ids`、`input_hash`、`model`。
- ⚠️ `daily_brief.json` **一定要喺 `stage_outputs()`**，唔係每個 build 都會當未寫過，
  重新俾錢兼重推（`test_brief_file_is_staged_by_the_publisher` 守住）。
- 舊版（MiniMax + Telegram）2026-12-07 隨 Telegram 停用，唔係因為冇用。

### 靜默 0 篇：來源斷更偵測（`src/source_health.py`）

Fetcher 攞到 0 篇但返 `error=None` → build 全綠、冇人知個 source 死咗。
**已中三次**（東網娛樂、SkyPost、Engadget，後兩個死咗一個月先發現）。

`check_source_health()` 每次 build 尾段跑，將各 source 嘅 `effective_count`
摺入 `docs/data/source_health.json`：

- 連續 `ZERO_ALERT_AFTER_HOURS`（24h）都係 0 先當斷更（單次 0 篇太常見：
  上游斷線／深夜冇新聞／HTTP 304）
- 告警跟 `guardian.yml` 形狀：轉態嗌一次 🟠、恢復 🟢、持續死每
  `REMIND_EVERY_HOURS` 先提一次
- `evaluate_sources()` 係純函數（收 `now`/`state`，冇 I/O），test 可餵假時鐘

⚠️ `source_health.json` **一定要入 `update.yml` 嘅 `stage_outputs()`**——唔 stage
就每次 checkout 清零，24h 門檻永遠夠唔到，機制等於冇（同 `daily_brief.json` /
`translated_content.json` 中過嘅伏一樣）。Test 要 monkeypatch `STATE_PATH` +
`NTFY_TOKEN`，見「測試唔可以寫真 docs/data/」。`ai_health.json` 同理。

→ 三次案例同點解門檻要 24h：[DESIGN-HISTORY.md](DESIGN-HISTORY.md#silent-zero)

### GitHub cron 唔可靠：要有 dispatch 補位

GitHub 對高頻 cron throttle 得好犀利——`fast-watch.yml` 寫住 `*/5`，實測真身係
1.5–8 小時一次。Windows 時代由本機 Task Scheduler（`rss-news-dispatch` 20 分鐘、
`rss-news-fast-dispatch` 5 分鐘）用 `gh workflow run` 補位，script 有 race guard：
見到有 run `queued`/`in_progress` 就唔 dispatch（第二個 dispatch 會 cancel 緊行緊
嗰個）。⚠️ 搬去 Mac mini 之後本機補位點做未有記錄——`update.yml` 至少有 guardian
（斷更 75 分鐘自動補 dispatch）兜底；改排程之前先喺 Mac mini 確認。

`fast_watch.py` 本身會檢查 00:00–07:00 HKT 靜音時段，啟動同每次發送前都檢查，
覆蓋手動 dispatch、排隊延遲同抓取期間跨午夜。被擋住嘅命中文章唔會標記已送。

→ 實測數字：[DESIGN-HISTORY.md](DESIGN-HISTORY.md#github-cron)

### AI tab：唔好淨係堆「排序過嘅新聞清單」

2026-07-25 用戶反映 AI tab「好似唔係太 AI」。review 揾到根因：佔最大面積嘅
兩格（🔥 優先排行、今日 AI 摘要）本質上係**同一批文章換個次序再列一次**，
無論背後個 score 幾聰明，睇落都係普通新聞清單。真正 AI-native 嘅輸出當時
generate 咗但冇出街：

| 欄位 | 當時狀況 |
|---|---|
| `tension`（分歧／缺口） | 7/7 topic 都有，前端 **0 次讀** |
| `timeline`（事件時間軸） | 5/7 topic 都有，前端 **0 次讀** |
| `sentiment` | 每篇都有，首頁 **0 次讀**（只喺文章頁打一行純文字） |
| `similar.json` | 每 build 燒 13.7s 計，**全站冇人讀** |

已加返 📈 事件時間軸，並將 `tension` 併入「⚡ 各報講法有出入」——原本嗰格
淨靠 `contradictions`（得 3/7 topic 有）成日空白，加咗 tension 之後長期有嘢睇。
當時加嘅 🧭 今日輿情（情緒分佈條）2026-12-12 因為 owner 冇用而刪走；
`sentiment` 只留喺文章頁個 chip，首頁 index 唔再帶。
✅ `similar.json` 2026-07-25 起接返落文章頁「相關新聞」：`relatedArticles()`
優先食 similar map（cosine top-5），揀唔夠先用返舊嘅 tag/topic heuristic 補位。
實測同一單新聞嘅多媒體報道，語義版 4/4 全中，heuristic 有一條係靠「同 source
同分類」撈返嚟嘅無關文。fetch 失敗就靜靜降級用 heuristic，唔可以變空白。

**教訓**：加新 AI 功能之前先問「呢個喺 UI 邊度出現？」——呢個 project
一度有 4 個欄位係 generate 咗、燒咗 token／CPU，但從來冇人見過。

🏷️ 今日焦點（`entities.json`）喺 rail：每類最多 2 個，撳落去用 `article_ids`
篩文——唔好夾實體名，AI 抽到嘅名唔一定逐字出現喺標題/摘要。
⚠️ **話題同今日焦點一次只可以揀一個**：撳話題清走焦點、撳焦點清走話題，揀分類／
來源、手機轉 view 都會清走兩個。兩個 AND 埋會變 0 篇，標題又顯示焦點、掣顯示
「清除話題」（2026-12-12 owner 截圖）。`tests/test_focus_filters_browser.py` 守住。
知識圖譜頁（`graph.html`）同全部實體頁（`entities.html`）2026-12-12 刪走：圖譜
資訊量低（最強連線多數係「人物↔佢個地方」）、手機撳唔到。

⚠️ **實體摘要淨係寫首頁見到嗰幾個**：`ENTITY_MAX_PER_TYPE` 要等於
`renderEntities()` 每類顯示數（test 守住）；每個摘要睇最新 8 篇，signature
只 hash 呢 8 篇同佢哋嘅 provenance。之前每類寫 20 個、signature hash 晒全部
member，每次 build 重寫 39–45 個摘要（每日 ~3,000 個 request），首頁得 6 個見到。

### 為你推介（`docs/js/for-you.js`，2026-12-12）

首頁頂（早報下面）最多三篇，全部喺裝置計：讀者狀態（`reader-state.js`）做興趣，
`similar.json`（embed.py 嘅 cosine top-5，再行多一層鄰居）揀候選。唔上傳、唔叫 API。

- **興趣訊號**：碌過正文 15% 以上（`position`）、標已讀、稍後讀；72 小時內先計，
  24 小時後減半。單單開過唔算（reader state 冇記「開過」）。
- 興趣池用成份 index（`state.allArticles`，30 小時），**候選**只揀 24 小時內、未讀、
  唔係 `duplicate_of` 嘅文。冇閱讀紀錄就唔攞 `similar.json`（~190 KB）。
- **同一單新聞唔推**：同 cluster、duplicate、標題雙字重疊 ≥ 0.3，或者互為
  similar 鄰居兼重疊 ≥ 0.15（兩篇「旺角後巷煙頭」標題只重疊 21%）。推介之間都用
  同一條規則去重。少過兩篇就成張卡收埋。
- ⚠️ `.for-you-list` 要保留 `grid-template-columns: minmax(0, 1fr)`：出處嗰行係
  `nowrap`，冇呢個 grid 欄會撐闊，標題喺卡外斷行、右邊啲字俾人切走（外屏 382 實測）。
- 測試：`tests/test_for_you.py`（排序，Node）、`tests/test_for_you_browser.py`（卡、
  冇紀錄唔下載、收埋記得、手機只喺時間線出）。

### 實體別名合併（`entity_digest.ENTITY_ALIASES`）

同一個實體俾 AI 抽成幾個名，count 被拆散——「天文台」21 篇 +「香港天文台」
13 篇，合埋 34 先係真相。`canonical_entity(etype, name)` 做簡繁 normalize +
查表合併（「李慧琼」同「李慧瓊」係同一個人）。

⚠️ **一定要人手維護張表，唔可以用 substring 自動 merge。** 真數據反例：

```
「東京都」contains「京都」          ← 兩個唔同城市
「天文台」contains「歐洲南方天文台」
「香港」contains「香港會議展覽中心」  ← 唔同粒度
```

地點只合併「同一地方嘅寫法差異」，唔合併粒度差異——「廣東東部」唔會 merge
落「廣東」，因為打風報道講嘅正正係東部沿岸。`ENTITY_MIN_ARTICLES = 3` 已經
濾走長尾，所以只需要處理「合併之後會影響排名」嗰幾個。

### 文章頁：關鍵句擺位

關鍵句（`key_sentences`，AI 由原文逐字摘錄嘅 3-5 句）2026-07-25 由右欄
`<aside class="ai">` 搬去主欄 `summaryBox` 下面——同 AI 摘要一樣都係「睇正文
之前想知嘅嘢」，之前擺喺右欄要撳個 AI 掣展開先見到。

⚠️ `.fact-list li` **唔可以有 `-webkit-line-clamp`**。喺右欄嗰陣為咗夾窄闊度
clamp 咗 2 行，但關鍵句每句 10-80 字，長啲嘅直接變「……」——用戶睇唔到重點
先反映。搬咗落主欄有闊度，完整顯示。冇關鍵句就 `$("keyFacts").hidden = true`，
唔好喺摘要同正文之間留個空框。

### 手機 AI tab 三個分頁

`mobile-sub-ai` 有三個 mode：`priority` / `category` / `analysis`。
之前得頭兩個，而分析欄（`.ai`）係硬疊喺清單下面一路捲落去，一頁好長又分唔清。
而家 `analysis` 顯示 `.ai` 收起 `.main`，另外兩個相反——靠 `body.ai-mode-analysis`
呢個 class 二選一（CSS 喺 `index.html` 嘅 `@media (max-width: 800px)` 入面，
class 由 `updateMobileSubUi()` toggle）。
`analysis` 同 `priority` 一樣唔帶 `aiCat`/`aiSource` 篩選（見 `syncStateFromMobile()`）。

⚠️ **三個分頁一定要各有各睇。** `.brief` 入面有兩截（`.brief-priority` 優先排行
／`.brief-category` 今日AI摘要），2026-07-25 之前兩個 tab 都 render 晒成個
`.brief`，所以「優先」同「分類重點」頂部都係優先排行，用戶反映「好混亂」。
而家靠 `body.ai-mode-priority` / `body.ai-mode-category` 二選一。
Desktop 唔受影響（兩截照樣一齊出）。

### 加一個新分類要改八個位

分類名散落喺八個地方，**漏咗任何一個都唔會報錯**，只會靜靜哋冇咗個掣／冇咗
顏色：

| 檔案 | 位置 |
|---|---|
| `src/feeds.py` | feed entry 個 `category` |
| `docs/js/index.js` | `categories`、`categoryEmoji`、`categoryClass`、`SORT_CATEGORY_ORDER`、`CATEGORY_GROUPS`（**五個**） |
| `docs/js/common.js` | `CATEGORIES` |
| `docs/css/categories.css` | dark **同** light 兩套 |
| `docs/index.html` | `.cat-<slug> { --cat-color }` |

`tests/test_frontend.py::test_every_feed_category_is_wired_into_the_whole_frontend`
由 `RSS_FEEDS` 反查全部八個位，漏一個就紅。

⚠️ `docs/js/index.js` 個 `renderDailyBrief()` 入面仲有一條
`groups = ["新聞", "國際", "娛樂"]`——**嗰個係特登揀嘅三大類，唔係漏咗**，
所以個 test 冇檢查佢。

### 繁體轉換一律經 `src/hk_text.py`，唔好直接 call zhconv

`zhconv.convert(text, "zh-hk")`（同 `zh-hant`）一律將 **咸 → 鹹**——簡體個
「咸」一個字兼任「全部」（咸豐）同「鹹」（鹹魚）兩個意思。對真．簡體輸入
多數啱，對已經係繁體嘅文字就係破壞：碧咸（Beckham）→ 碧鹹。

所以拆咗做兩個入口，**按 caller 知唔知個輸入係咩語言嚟揀，唔靠估**：

| 入口 | 用喺邊 | 「咸」 |
|---|---|---|
| `from_simplified()` | `SIMPLIFIED_SOURCES`（cnBeta）嘅標題同內文 | 轉做「鹹」 |
| `to_hk()` | AI 譯文、AI 抽嘅實體名、Google Trends 熱字 | 保護 |

`to_hk()` 只保護「咸」，其餘簡體漏網照掃（實測 M3 會出「湯告鲁斯」，
仍然會變「湯告魯斯」）——**呢個先係佢存在嘅原因，唔好為咗保護而閹咗佢**。

⚠️ 代價：真．簡體來源如果錯用 `to_hk()`，佢個「咸鱼」會停喺「咸魚」。
`tests/test_hk_text.py::test_no_module_calls_zhconv_directly_any_more`
守住冇人繞過。

⚠️ **譯 prompt 嗰句「唔肯定就保留英文原名」實測冇效**——M3 對啲名太有信心，
「唔肯定」條分支根本冇觸發（同一次測試 Scorsese 好咗、DiCaprio 差咗，係
noise）。留住係因為「用香港唔用台灣／大陸」本身有資訊量，但唔好當佢解決咗
人名譯法問題。真正修到嘅係上面個 `to_hk()`。

### 分類色彩系統（`docs/css/categories.css`）

```css
[data-cat="新聞"] { --cat-rgb: 232 124 124; --cat-active-bg: #3d1a1a; }
```

- `--cat-rgb`：用於 `rgb(var(--cat-rgb) / alpha)` 派生各種透明度顏色
- `--cat-active-bg`：filter button active 背景 / ai-pick card 背景
- 兩套：dark theme（`body` 預設）+ light theme（`body.theme-light`）
- 消費方式：CSS variable，不要 hardcode 顏色值

### Code CI 與文章閱讀（2026-09 review fix）

- `ci.yml` 喺 GitHub-hosted Ubuntu 跑 PR regression + desktop/mobile Chromium smoke；
  唔用 self-hosted runner、唔讀 secrets、唔跑真 build 或真 AI。
- `RSS_REQUIRE_BROWSER=1` 令 CI 冇 Playwright／Chromium 時 fail；頁面 assertion
  永遠唔可以轉成 skip。Browser fixture 用固定資料、封鎖 Service Worker。
- `tools/check_sw_cache.py` 對 PR base 檢查 frontend asset 改動必須 bump SW CACHE。
- 文章朗讀（瀏覽器 TTS）2026-12-12 已刪（owner 冇用）；前端唔放 API key。
- 正文 key_sentences 逐字配對，支援跨 inline markup，用 DOM text nodes 包 mark，
  唔改原有字句／HTML 結構；無匹配就唔顯示重點開關。
- Failure 通知（ntfy）只喺 server 確認收到後寫 failure state；發送失敗保留原狀，下次再試。

- PR code gate 用固定 fixture；現有 `docs/data` 另跑 advisory 檢查，失敗會 warning
  同寫 job summary。正式 `update.yml` 仍然完整跑所有測試，資料問題照樣報紅。
- 去重刪走唯一封面圖後，`_write_content_sidecars` 必須補 minimal 摘要／原文連結，
  唔可以寫空白正文。已發布嘅舊空白檔由下一輪正常 build 重新生成。

### RSS access and notification delivery (2026-10-01)

法庭線、The Collective HK、HuffPost use an identified `rss-news` RSS client
header plus an RSS Accept header. The legacy browser header reproduced 403/406
on the Mac; identified public-feed requests returned entries. This is a static
request policy, not a retry after denial. WeekendHK has a 30s request budget
inside the existing 75s feed cap. Empty RSS documents report an explicit error.
Production availability is validated on the current (Mac mini) publisher.

Article HTTP 401/403/406/429/451 and challenge pages stop scraping, record
`scrape_error`, and retain RSS/minimal content. Do not switch clients to bypass
access restrictions. Source-health messages mark delivery only after a 2xx;
failed dead/recovery transitions remain pending for the next build.

RSS fallback HTML passes through `src/rss_html.py`: allowlisted markup only,
validated public HTTP(S) media/links, lazy image normalization, and duplicate
image removal. Never retain scripts, event handlers or publisher embeds.
Only the three repaired RSS-media feeds invalidate old conditional validators
once per `RSS_HTML_VERSION`; article history is retained. Translation cache
replays text into current media markup, including legacy nested blocks.
Article pages label RSS/minimal fallback as partial content and disclose when
RSS supplies no usable image. Missing publisher media must not be invented.

### Verified article retention and summary markers (2026-10-04)

Before translation/analysis, same-ID/same-URL articles retain a stored body and
thumbnail only when the sidecar explicitly has `quality.fallback = "none"` and
the current scrape returns RSS/minimal content or no body. Unknown legacy quality
is not evidence of full text. `content_retention` records the original retrieval
time and latest fallback/error; the reader discloses stored content and current
access failure. Sidecar rewrites/deduplication must not advance that retrieval
time. Successful new full-text scrapes still replace old content.

Summary markers are removed at item starts. Newlines (including literal `\n`)
and whitespace before bullet markers separate items; interpuncts within names
(e.g. 湯姆・科頓) remain intact in cards, article summaries and digests.
A compact string without any whitespace is ambiguous and stays together rather
than treating every name interpunct as a new item.

### Source evidence and cache freshness (2026-10 review)

The final reader body is normalized before translation/analysis as well as on
write. Leading-thumbnail cleanup must be idempotent; image-only/minimal source
bodies never admit paid analysis. Rich input hashes must match the actual final
body/title/date/source/URL and recorded analysis version, not merely another
metadata field. Never rebind an old summary to corrected input by changing its hash.

Every intentional body transform, including fresh/cached translation and known
marker cleanup, first checks the existing body hash, then binds the changed
bytes and invalidates old quote bindings. Do this at the mutation boundary so
partial cancellation also leaves completed bodies consistent. An unchanged
corrupt current/saved body must fail, never acquire a replacement hash. Analysis
still binds its own final input; a body-hash update cannot validate old analysis.

Required regression fixtures include the real build order through pre-analysis
media inventory, translation, analysis and sidecar publication: fresh hashed
leading hero, image-only/minimal inputs, cached/fresh translations, deterministic
cleanup, cancelled tails, and corrupt current/saved caches. Already-canonical
snapshot replay alone misses mutation-order failures. Keep source/model and all
existing budgets unchanged. New output uses the owner-approved compact style;
existing rich/partial output stays visible under its original validation contract.

Missing summaries precede format upgrades inside unchanged per-source AI caps.
Missing work alternates prior backlog/new articles and rotates sources. At most
five batch workers run; each completes its existing bounded fallback before
taking another batch. Request concurrency, attempts, token/time limits, model,
prompt and schedules remain unchanged. Cancellation drains work and flushes
completed cache results. Build status includes sanitized aggregate analysis
admission/request/rejection/cancellation counters; provider token/stop-reason
metadata is recorded only when supplied. No source/model text or credentials
belong in those statistics. An empty limited result is not a recovered summary.
Count requests separately from articles and repeated slot rejections; cancellation
is not a request timeout, summed concurrent seconds are not wall time, and
reported tokens are not a bill. Missing per-request evidence stays unknown.
Report production recovery only from a successful existing new-code publisher,
strict whole-snapshot checks, exact public bytes and retained eligible backlog
cohorts. Local tests, exact-head CI, Pages assets and data recovery are separate
acceptance gates; guidance alone cannot guarantee correctness.

Generation parsing decodes the outer document before nested arrays and checks a
supplied article index consistently for objects and arrays. Never salvage a
truncated/ambiguous document or infer a limited flag to satisfy the contract.
`format_diagnostics.classification_version=2` separates envelope, binding and
typed contract failures. Existing broad counters are compatibility fields, not
unique-article counts. New fixed-enum histograms contain no content or IDs; unique
IDs stay in memory. Binding/envelope-affected cohorts are distinct from uniquely
identified contract rejections. The32KiB diagnostic cap and8192-ID tracking cap
set explicit truncation/lower-bound flags, never limit article publication.
This parser/statistics change leaves the prompt, analysis version and all paid
request/concurrency/token/time/retry/source budgets unchanged.

Analysis input hashes include the actual supplied title/text, publication date,
source/URL and prompt/model version. Corrected input cannot reuse an ID-only
cache or restore an old summary after a failed refresh. Panel and entity digests
also hash their actual formatted inputs and provenance; failed refreshes remove
obsolete digests. Legacy entries without provenance are refreshed normally.

Upcoming events require a verbatim source quote and original date expression.
Relative dates are anchored to publication in Asia/Hong_Kong. Approximate dates
and conflicting dates remain uncertain, visible outside calendar exports.
Only explicit equivalent event titles merge; bus routes do not merge with the
opening of a border crossing. Calendar end dates are exclusive UTC date arithmetic.

Contradiction labels require linked article IDs, verified title/body quotations
and deterministically incompatible facts. AI summaries are not source evidence;
identical dates and compatible percentage bounds are rejected. Unverified tension
does not appear in the contradictions block. Reader and TVB HTML both use markup
and protocol allowlists. TLS verification failures never retry insecurely.

Feed health reports fresh observations independently of retained article history,
including feed identity/URL. Validated HTTP 304 is a successful observation.
Guardian and update failure notifications acknowledge delivery only after ntfy
acknowledges the message; failed delivery stays pending for retry. Tests mock notifications.

### Review repairs: publisher transport and data contracts (2026-10-12)

- Publisher/feed GETs use `src/public_http.py`: validate every redirect, public-only
  connection-time DNS, one request budget and 8 MiB response cap. Keep public CDN
  redirects; never reintroduce unrestricted urllib/cloudscraper fetches or a
  separate DNS pre-check followed by a second unrestricted resolution.
- Paragraph dedupe compares disjoint blocks; a container and its descendant are
  one text occurrence. Translation preserves text-node/inline/block structure.
- Browser regression uses the actual homepage index writer projection. Mutable
  content sidecars are network-first with offline fallback.
- Embedding cancellation kills/drains/reaps the child; timeout/nonzero exit must
  mark the optional stage failed. (The Telegram-era daily brief was retired on
  2026-12-07; it returned on 2026-12-12 as `src/daily_brief.py` on OpenAI + ntfy.)
- Explicit start dates can normalize safely; ranges/conflicts stay uncertain
  and event merging remains conservative.

### Traceable reading and publication (2026-10-12)

- `summary_evidence` maps a specific current summary point to a verbatim body
  quote; missing support stays unavailable. Never pair points/quotes by position.
  Rich points retain support for each sentence. Evidence is internal: no evidence
  controls/panels in cards, reader or topic comparisons. Keep concise
  incomplete/unverified notices and the original publisher navigation.
  Panel shared facts/attributed accounts/developments retain actual article IDs,
  quotes and source attribution; a topic association is not event identity.
- Publication, fetch and content-update clocks are separate. Unchanged body hash
  retains its content-update time; unknown legacy times remain unknown.
  Article UI shows only labelled last-updated time from content_updated_at;
  missing values stay unknown, never fall back to fetch/publication time.
- `reader-state.js` stores only bounded device-local state, never uploads it.
  Denied storage degrades to session memory. Restore position only on user
  action; navigation/reload never jumps the page.
- Code regression and strict generated snapshot validation precede data push.
  Recovery archives contain public tracked docs only and restore into an empty
  review folder. See `ROLLBACK.md`; rollback/merge/deploy require approval.

### Source/media verification (2026-10-13)

Use `SOURCE-MEDIA-QA.md` and its dated audit matrix.
Count current configured feeds, not old baselines. Keep all-article integrity,
sampled original fidelity, image load coverage and source health separate. Quotes/tables and source revisions require explicit checks; hero/body
deduplication and category-grouped lists can explain apparent differences.
The bounded media loop runs in the existing publisher cycle; see the QA runbook
for CPU deadlines, checkpoint/backoff, pending notification and paid-call boundaries.
Its one-time approval grants no future arbitrary release authority.

### Source retention and search integrity (2026-10-22)

- A successful bounded feed batch is not a deletion list. Merge every previously
  observed article still within the existing 30h window, preserving its body and
  observation clocks. A source 304 never advances all retained article clocks.
- Recognized publisher IDs bind slug revisions to existing published IDs. Keep
  URL/ID aliases and feed/category memberships; reader state resolves aliases
  locally without deleting saved/read/position records. Unknown GUID/URL shapes
  stay conservative; do not infer identities from titles or decode reserved paths.
- The default news views display the latest24h;30h remains the internal overlap
  and retained reader-history window. A source's prior article-count budget is
  not collection eligibility. Scan the finite provided feed/index, with bounded
  requests/time/bytes, and expose accepted/excluded/pending coverage. Now and
  public WordPress refresh page1 and resume older pages (at most3requests;
  WordPress15s total); on.cc covers intersecting HKT dates. Published intake
  cursors resume work in the next existing cycle; pinned/old head items never
  stop scanning. Failure retains partial/last-good data and never proves full
  coverage. Feed validators persist after materialization; invalid/orphan304 fails.
- Keep uncached title/body translation, body fetching and analysis admission at
  the prior per-source budgets; cache reuse is free. Deferred metadata stays
  visible with partial/pending status; never increase paid quota to catch up.
  Uncached body translation above8000characters is deferred with original text
  intact; valid long translations already cached are reused. Cancellation drains
  work and saves completed translations; per-article failures remain explicit.
- Preserve figure/image/caption/credit as one editorial subtree, mixed inline
  text and legitimate repeated images. Resolve relative media against the article
  URL. Captioned hero figures remain in the body; text mode keeps captions. Only
  exact normalized image URLs prove identity without a verified publisher mapping.
- The publication, media and generated-data gates require metadata/sidecar/body
  SHA256 equality and the complete homepage projection. Quote evidence remains
  independently checked. Reusing an extractor is not an original-fidelity oracle.
- Desktop/mobile share metadata matching (NFKC, case/space normalization,
  AND terms and quoted phrases), filters before duplicate presentation, and counts
  of matching records/cards. All matches remain reachable via existing scrolling
  or search pagination. IME composition preserves focus and waits for completion;
  loading/failure must not appear as a confirmed zero. AI and Read Later remain.
- Explicit duplicate groups expose every underlying article. Broad topics do
  not establish same-event identity; cycles/dangling chains fail open. Source
  paragraph links bind literal quotations to the current body hash and a unique
  rendered paragraph; ambiguous/partial/unavailable evidence stays honest.
- Device-only revision labels use separate bounded visit state and aliases;
  never delete saved/read/position data. Visible-page index checks only offer
  a new-count prompt. Applying requires a click and preserves current query,
  filters, focus and a visible reading anchor; polling never reloads the page.
