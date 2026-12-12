"""為你推介 ranking (docs/js/for-you.js), run under Node.

Recommendations come from this device's reading history and the build's
similar.json; everything is computed on the device.
"""
import subprocess
from pathlib import Path

from test_frontend import _require_node

ROOT = Path(__file__).resolve().parents[1]

PRELUDE = r'''
const assert = require('node:assert/strict');
require('./docs/js/for-you.js');
const api = globalThis.RssForYou;
const HOUR = 3600 * 1000;
const now = Date.parse('2026-12-12T04:00:00Z');
const ago = h => new Date(now - h * HOUR).toISOString();
const article = (id, title, extra = {}) => ({id, title, source: '測試來源', date: ago(1), score: 6, ...extra});
const states = rows => id => rows[id] || null;
const engagedAt = (hours, extra = {}) => ({read: false, saved: false, position: 0.5, updated: now - hours * HOUR, ...extra});
'''


def _run(body):
    node = _require_node()
    subprocess.run([node, '-e', PRELUDE + body], cwd=ROOT, check=True)


def test_reading_signals_are_weighted_and_expire():
    _run(r'''
    const w = (state) => api.seedWeight(state, now);
    assert.equal(w(null), 0);
    assert.equal(w(engagedAt(1, {position: 0.05})), 0);          // opened, barely scrolled
    assert(w(engagedAt(1, {position: 0.2})) > 0);
    assert(w(engagedAt(1, {saved: true, position: 0})) > w(engagedAt(1, {read: true, position: 0})));
    assert(w(engagedAt(1, {read: true, position: 0})) > w(engagedAt(1, {position: 0.2})));
    assert(w(engagedAt(48)) < w(engagedAt(2)));                    // older reads count less
    assert.equal(w(engagedAt(80)), 0);                             // and stop counting
    ''')


def test_recommends_unread_neighbours_with_a_reason():
    _run(r'''
    const articles = [
      article('s', '尖沙咀酒店職員揭私家車司機酒後駕駛'),
      article('a', '荔景專線小巴疑司機分心失控撼消防栓', {score: 7}),
      article('b', '元朗過路男遭的士撞飛上車頭蓋'),
      article('c', '旺角後巷煙頭風波食環截停'),
      article('r', '已讀過嘅另一單交通新聞'),
    ];
    const similar = {s: ['a', 'b', 'r'], a: ['c'], b: [], c: []};
    const out = api.recommend({articles, similar, now, stateOf: states({s: engagedAt(1), r: engagedAt(2, {read: true})})});
    assert.equal(out.seeds, 2);
    const ids = out.items.map(item => item.article.id);
    assert.deepEqual(ids.slice(0, 2), ['a', 'b']);               // direct neighbours first
    assert(ids.includes('c'));                                     // second hop still counts
    assert(!ids.includes('s') && !ids.includes('r'));              // nothing already read
    assert.equal(out.items[0].reason.id, 's');
    ''')


def test_drops_the_story_already_read_and_repeats_of_one_story():
    _run(r'''
    const articles = [
      article('s', '尖沙咀酒店職員揭私家車司機酒後駕駛　酒精超標逾三倍'),
      article('same', '尖沙咀香港朗廷酒店　職員揭私家車司機有酒氣　疑醉駕超標'),
      article('dup', '另一篇標題完全唔同', {duplicate_of: 'x'}),
      article('clu', '同一個話題群組', {cluster_id: 'k1'}),
      article('s2', '同一個話題群組嘅讀過文', {cluster_id: 'k1'}),
      article('p1', '旺角後巷煙頭風波｜普通話男被食環截停　途人引香港法律當場斥責'),
      article('p2', '旺角後巷男子涉亂丟煙頭被截停　食環署一句「沒有允許」引網民熱議'),
      article('old', '昨日嘅新聞', {date: ago(30)}),
      article('other', '荔景專線小巴失控撼消防栓'),
    ];
    const similar = {s: ['same', 'dup', 'clu', 'p1', 'old'], s2: ['p2', 'other'], p1: ['p2'], p2: ['p1']};
    const out = api.recommend({articles, similar, now, stateOf: states({s: engagedAt(1), s2: engagedAt(1)})});
    const ids = out.items.map(item => item.article.id);
    for (const gone of ['same', 'dup', 'clu', 'old']) assert(!ids.includes(gone), gone);
    assert.equal(ids.filter(id => id === 'p1' || id === 'p2').length, 1);   // one copy of the 旺角 story
    assert(ids.includes('other'));
    ''')


def test_needs_history_and_at_least_two_picks():
    _run(r'''
    const articles = [article('s', '甲'), article('a', '乙乙乙'), article('b', '丙丙丙')];
    assert.deepEqual(api.recommend({articles, similar: {s: ['a', 'b']}, now, stateOf: states({})}), {seeds: 0, items: []});
    assert.deepEqual(api.recommend({articles, similar: null, now, stateOf: states({s: engagedAt(1)})}).items, []);
    // One candidate alone is not a list worth showing.
    assert.deepEqual(api.recommend({articles, similar: {s: ['a']}, now, stateOf: states({s: engagedAt(1)})}).items, []);
    assert.equal(api.recommend({articles, similar: {s: ['a', 'b']}, now, stateOf: states({s: engagedAt(1)})}).items.length, 2);
    ''')


def test_render_escapes_titles_and_names_the_reason():
    _run(r'''
    const seed = article('s', '一個好長好長好長好長好長好長嘅讀過標題');
    const html = api.render([{article: article('x"1', '<img src=x onerror=alert(1)>'), reason: seed}]);
    assert(html.includes('article.html?id=x%221'));
    assert(html.includes('&lt;img src=x onerror=alert(1)&gt;') && !html.includes('<img'));
    assert(html.includes('因為你睇過《一個好長好長好長好長好…》'));   // 12 字封頂
    assert.equal(api.render([]), '');
    ''')


def test_title_overlap_separates_same_story_from_related_story():
    _run(r'''
    const seed = '尖沙咀酒店職員揭私家車司機酒後駕駛　酒精超標逾三倍';
    assert(api.titleOverlap(seed, '尖沙咀香港朗廷酒店　職員揭私家車司機有酒氣　疑醉駕超標逾三倍') >= 0.3);
    assert(api.titleOverlap(seed, '荔景專線小巴疑司機分心　失控撼消防栓') < 0.15);
    assert.equal(api.titleOverlap('', seed), 0);
    ''')
