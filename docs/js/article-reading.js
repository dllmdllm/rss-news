/* Article-only reading controls. No API credentials or paid network requests. */
(function () {
  function highlightKeySentences(root, quotes) {
    root.querySelectorAll('mark.key-sentence').forEach(mark => mark.replaceWith(...mark.childNodes));
    root.normalize();
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let text = '', node;
    while ((node = walker.nextNode())) {
      nodes.push({ node, start: text.length, end: text.length + node.data.length });
      text += node.data;
    }
    const ranges = [];
    for (const quote of [...new Set((quotes || []).filter(q => typeof q === 'string' && q.trim()))].slice(0, 5)) {
      let from = 0, at;
      while ((at = text.indexOf(quote, from)) !== -1) {
        ranges.push([at, at + quote.length]);
        from = at + quote.length;
      }
    }
    ranges.sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const range of ranges) {
      const last = merged[merged.length - 1];
      if (last && range[0] <= last[1]) last[1] = Math.max(last[1], range[1]);
      else merged.push([...range]);
    }
    for (const { node, start, end } of nodes) {
      const hits = merged.filter(r => r[0] < end && r[1] > start);
      if (!hits.length) continue;
      const fragment = document.createDocumentFragment();
      let offset = 0;
      for (const range of hits) {
        const left = Math.max(start, range[0]) - start;
        const right = Math.min(end, range[1]) - start;
        fragment.append(document.createTextNode(node.data.slice(offset, left)));
        const mark = document.createElement('mark');
        mark.className = 'key-sentence';
        mark.textContent = node.data.slice(left, right);
        fragment.append(mark);
        offset = right;
      }
      fragment.append(document.createTextNode(node.data.slice(offset)));
      node.replaceWith(fragment);
    }
    return merged.length;
  }

  function init(article) {
    const root = document.getElementById('content');
    const highlight = document.getElementById('highlightToggle');
    const count = highlightKeySentences(root, article.key_sentences);
    const reader = window.RssReaderState;
    const saved = reader.articleState(article.id);
    const read = document.getElementById('readerRead');
    const resume = document.getElementById('readerResume');
    const localStatus = document.getElementById('readerLocalStatus');
    function localUi() {
      const state = reader.articleState(article.id);
      read.setAttribute('aria-pressed', String(state.read));
      read.textContent = state.read ? '標記未讀' : '標記已讀';
      localStatus.textContent = reader.isPersistent() ? '記錄只保留在此裝置' : '儲存被封鎖，記錄只保留在本次頁面';
    }
    read.addEventListener('click', () => { reader.markRead(article.id, !reader.articleState(article.id).read); localUi(); });
    // Storage/pageshow refreshes emit without an id; update labels only, leaving
    // this tab's scroll position under the user's control.
    window.addEventListener('rss-reader-state', event => {
      if (!event.detail?.id || event.detail.id === String(article.id)) localUi();
    });
    resume.hidden = saved.position <= 0.01;
    resume.textContent = `繼續上次位置（${Math.round(saved.position * 100)}%）`;
    let moved = false, scrollTimer;
    function savePosition() {
      if (!moved) return;
      const top = root.getBoundingClientRect().top + window.scrollY;
      const span = Math.max(1, root.scrollHeight - window.innerHeight);
      reader.set(article.id, {position: (window.scrollY - top) / span});
      localUi();
    }
    resume.addEventListener('click', () => {
      moved = true;
      const top = root.getBoundingClientRect().top + window.scrollY;
      window.scrollTo({top: top + saved.position * Math.max(1, root.scrollHeight - window.innerHeight), behavior: 'auto'});
      resume.hidden = true;
    });
    window.addEventListener('scroll', () => {
      moved = true;
      clearTimeout(scrollTimer);
      scrollTimer = setTimeout(savePosition, 250);
    }, {passive: true});
    window.addEventListener('pagehide', savePosition);
    localUi();
    root.classList.toggle('hide-key-sentences', reader.preference('rss_highlight', '1') === '0');
    highlight.setAttribute('aria-pressed', String(!root.classList.contains('hide-key-sentences')));
    highlight.hidden = !count;
    highlight.addEventListener('click', () => {
      const enabled = root.classList.toggle('hide-key-sentences');
      highlight.setAttribute('aria-pressed', String(!enabled));
      reader.setPreference('rss_highlight', enabled ? '0' : '1');
    });
  }
  window.RssArticleReading = { init, highlightKeySentences };
}());
