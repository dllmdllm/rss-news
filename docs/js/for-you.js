/* 為你推介：按呢部機最近讀過嘅新聞，喺首頁範圍內未讀嘅文入面揀。
 * 全部喺裝置計，唔上傳、唔叫 API。相似度用 build 時 embed.py 計好嘅
 * similar.json（sentence-transformers cosine top-5）。
 *
 *   recommend({articles, stateOf, similar, now, limit}) → {seeds, items}
 *   render(items) → HTML（冇 item 就空字串）
 */
(function (root) {
  'use strict';
  const HOUR = 3600 * 1000;
  const WINDOW_HOURS = 24;       // 只推首頁預設顯示範圍內嘅文
  const SEED_MAX_HOURS = 72;     // 幾耐內讀過嘅先當興趣
  const SAME_STORY = 0.3;        // 標題雙字重疊比例 ≥ 呢個就當同一單新聞
  const SAME_STORY_NEAR = 0.15;  // 互為 similar.json 鄰居嘅話，重疊 ≥ 呢個已經算
  const MIN_ITEMS = 2;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  // 讀者狀態只有 read／saved／position／updated：冇「開過」呢個訊號，所以
  // 要碌過正文（position）或者自己標已讀／稍後讀先算有興趣。
  function seedWeight(state, now) {
    if (!state) return 0;
    const ageHours = (now - (Number(state.updated) || 0)) / HOUR;
    if (!(ageHours >= -0.1 && ageHours <= SEED_MAX_HOURS)) return 0;
    let weight = 0;
    if (state.saved) weight = 1.5;
    else if (state.read || state.position >= 0.6) weight = 1.2;
    else if (state.position >= 0.15) weight = 1;
    if (!weight) return 0;
    return weight * (ageHours <= 24 ? 1 : 1 - 0.5 * (ageHours - 24) / (SEED_MAX_HOURS - 24));
  }

  function engaged(state) {
    return Boolean(state && (state.read || state.saved || state.position > 0.02));
  }

  function bigrams(title) {
    const text = String(title || '').replace(/[\s\p{P}\p{S}]/gu, '');
    const out = new Set();
    for (let i = 0; i < text.length - 1; i += 1) out.add(text.slice(i, i + 2));
    return out;
  }

  // 同一單新聞唔同媒體嘅標題會共用好多雙字（地點、人物、動作）。用細嗰邊做
  // 分母，短標題都計得準。
  function titleOverlap(a, b) {
    const left = bigrams(a), right = bigrams(b);
    if (!left.size || !right.size) return 0;
    let shared = 0;
    for (const pair of left) if (right.has(pair)) shared += 1;
    return shared / Math.min(left.size, right.size);
  }

  // 同一單新聞唔同媒體寫法：明確 duplicate／同一個話題 cluster、標題大量重疊，
  // 或者 embedding 已經判定好近（互為 similar.json 鄰居）而標題又有少量重疊
  // （例：兩篇「旺角後巷煙頭」標題只重疊 21%）。
  function sameStory(a, b, similar) {
    if (!a || !b) return false;
    if (a.id === b.id) return true;
    if (a.cluster_id && a.cluster_id === b.cluster_id) return true;
    if (a.duplicate_of && (a.duplicate_of === b.id || a.duplicate_of === b.duplicate_of)) return true;
    if (b.duplicate_of === a.id) return true;
    const overlap = titleOverlap(a.title, b.title);
    if (overlap >= SAME_STORY) return true;
    const near = (x, y) => Array.isArray(similar && similar[x.id]) && similar[x.id].includes(y.id);
    return overlap >= SAME_STORY_NEAR && (near(a, b) || near(b, a));
  }

  function inWindow(article, now) {
    const time = Date.parse(article && article.date);
    return Number.isFinite(time) && time <= now + 5 * 60 * 1000 && now - time <= WINDOW_HOURS * HOUR;
  }

  function recommend({articles, stateOf, similar, now = Date.now(), limit = 3} = {}) {
    const rows = Array.isArray(articles) ? articles : [];
    const byId = new Map(rows.map(article => [article.id, article]));
    const lookup = typeof stateOf === 'function' ? stateOf : () => null;
    const seeds = [];
    for (const article of rows) {
      const weight = seedWeight(lookup(article.id), now);
      if (weight > 0) seeds.push({article, weight});
    }
    if (!seeds.length || !similar || typeof similar !== 'object') return {seeds: seeds.length, items: []};

    const scores = new Map();
    const add = (id, value, seed) => {
      if (!byId.has(id) || value <= 0) return;
      const entry = scores.get(id) || {score: 0, bySeed: new Map()};
      entry.score += value;
      entry.bySeed.set(seed.id, (entry.bySeed.get(seed.id) || 0) + value);
      scores.set(id, entry);
    };
    const neighbours = id => (Array.isArray(similar[id]) ? similar[id] : []).slice(0, 5);
    for (const {article: seed, weight} of seeds) {
      neighbours(seed.id).forEach((id, rank) => {
        const direct = weight * (1 - 0.12 * rank);
        add(id, direct, seed);
        // 第二層：相似文嘅相似文，擴闊到同類但唔同單嘅新聞。
        neighbours(id).forEach((next, nextRank) => add(next, 0.35 * direct * (1 - 0.12 * nextRank), seed));
      });
    }

    const seedArticles = seeds.map(seed => seed.article);
    const ranked = [];
    for (const [id, entry] of scores) {
      const article = byId.get(id);
      if (!inWindow(article, now) || article.duplicate_of || engaged(lookup(id))) continue;
      if (seedArticles.some(seed => sameStory(article, seed, similar))) continue;
      const importance = Number.isFinite(Number(article.score)) ? Number(article.score) : 5;
      const ageHours = Math.max(0, (now - Date.parse(article.date)) / HOUR);
      const value = entry.score * (0.85 + 0.03 * importance) * (1 - 0.25 * Math.min(1, ageHours / WINDOW_HOURS));
      const [reasonId] = [...entry.bySeed].sort((a, b) => b[1] - a[1])[0];
      ranked.push({article, score: value, reason: byId.get(reasonId)});
    }
    ranked.sort((a, b) => b.score - a.score || String(b.article.date).localeCompare(String(a.article.date)));

    const items = [];
    for (const row of ranked) {
      if (items.length >= limit) break;
      if (items.some(picked => sameStory(picked.article, row.article, similar))) continue;
      items.push(row);
    }
    return {seeds: seeds.length, items: items.length >= MIN_ITEMS ? items : []};
  }

  function shorten(text, max) {
    const value = String(text || '').trim();
    return value.length > max ? value.slice(0, max - 1) + '…' : value;
  }

  function render(items) {
    if (!Array.isArray(items) || !items.length) return '';
    return items.map(({article, reason}) => `<li>
        <a href="article.html?id=${encodeURIComponent(article.id)}">${esc(article.title)}</a>
        <span class="for-you-meta">${esc(article.source || '')}${reason ? ` · 因為你睇過《${esc(shorten(reason.title, 12))}》` : ''}</span>
      </li>`).join('');
  }

  root.RssForYou = {recommend, render, seedWeight, titleOverlap, sameStory};
})(typeof window === 'undefined' ? globalThis : window);
