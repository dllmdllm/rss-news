"""Exact, source-verified boilerplate removal for article bodies.

Each rule names its source and an exact feature counted in the stored bodies
on 2026-12-11. Rules only remove; they are idempotent and run inside
build._finalize_article_body, which first checks the stored body hash, then
re-binds the hash and drops quote bindings that no longer verify. An
unchanged body is returned byte for byte.

Never add a pattern guessed from a single page (CLAUDE.md: boilerplate only
by exact verified source features).
"""
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag

# Yahoo 科技: the「其他人也在看」heading starts a rail of whole unrelated
# stories inside div.atoms (62 of 118 bodies; median 77% of their text).
_YAHOO_RAIL = re.compile(r"^其他人也在看$")
# 星島頭條: every body (415/415) opens with the page's time stamps, placed
# before the hero image: "發佈時間：HH:MM YYYY-MM-DD HKT", and on the newer
# layout (33) an extra "更新時間：… <br> 發佈時間：…" paragraph first.
_STHEADLINE_STAMP = re.compile(r"^(?:(?:更新|發佈)時間：\d{2}:\d{2} \d{4}-\d{2}-\d{2} HKT ?)+$")
# 東網: a closing "on.cc東網" credit (261/264) and two Oriental Daily promos.
_ONCC_TAIL = (
    re.compile(r"^on\.cc東網$"),
    re.compile(r"^更多新聞，請瀏覽東方日報網頁：\s*https?://orientaldaily\.on\.cc/?$"),
    re.compile(r"^一貼睇晒《東方日報》A\d+新聞頭條、B\d+財經要聞及C\d+娛樂最爆，"
               r"以及東網嚴選的本港、兩岸及國際重點新聞，名家評論，讓你在最短時間掌握最重要資訊。$"),
)
# HK01: "（全文完）" ends the article; promo lines follow it (7 bodies).
_HK01_END = re.compile(r"^（全文完）")
# RTHK: a 1x1 analytics beacon (<img id="DCSIMG" src="http://sdc.rthk.hk/…">).
_RTHK_BEACON_HOST = "sdc.rthk.hk"
# WeekendHK and GoTrip (same publisher): a site-wide FAQ appended to articles
# (WeekendHK 40 of 123, GoTrip 31 of 96): question lines ending in an empty
# <i></i>, answers linking with utm_source=faq.
_FAQ_LINK = "utm_source=faq"
# cnBeta: when trafilatura misses the article it returns the page's sidebar
# widgets instead: headings 最新资讯 → 编辑精选 → 热门评论 → 相关文章 →
# Top 10, with empty loading placeholders and unrelated headlines (1 of 78
# stored bodies on 2026-12-12; the original article had five paragraphs, the
# body kept only its lead). Matched before and after the HK conversion.
_CNBETA_WIDGET_FIRST = re.compile(r"^最新(?:資訊|资讯)$")
_CNBETA_WIDGET_NEXT = re.compile(r"^(?:編輯精選|编辑精选)$")
# Between the two widget headings there is at most a loading placeholder
# (「加载中...」); real article text there means it is not the sidebar.
_CNBETA_WIDGET_GAP_CHARS = 20


def _text(node) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()


def _drop_from(node: Tag, root: Tag) -> None:
    """Remove node and everything after it, in document order, inside root."""
    current = node
    while current is not None and current is not root:
        for sibling in list(current.next_siblings):
            sibling.extract()
        current = current.parent
    node.extract()


def _only_space_after(node: Tag, root: Tag) -> bool:
    """True when no text follows node (outside node itself) inside root."""
    current = node
    while current is not None and current is not root:
        for sibling in current.next_siblings:
            text = sibling.get_text() if isinstance(sibling, Tag) else str(sibling)
            if text.strip():
                return False
        current = current.parent
    return True


def _yahoo(root: Tag) -> bool:
    for node in root.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "span", "strong"]):
        if _YAHOO_RAIL.fullmatch(_text(node)):
            _drop_from(node, root)
            return True
    return False


def _stheadline(root: Tag) -> bool:
    changed = False
    while True:
        first = next((s for s in root.find_all(string=True) if s.strip()), None)
        paragraph = first.find_parent("p") if first is not None else None
        if (paragraph is None or root not in paragraph.parents
                or not _STHEADLINE_STAMP.fullmatch(_text(paragraph))):
            return changed
        paragraph.extract()
        changed = True


def _oncc(root: Tag) -> bool:
    changed = False
    while True:
        last = next((p for p in reversed(root.find_all("p")) if _text(p)), None)
        if (last is None or not any(rule.fullmatch(_text(last)) for rule in _ONCC_TAIL)
                or not _only_space_after(last, root)):
            return changed
        last.extract()
        changed = True


def _hk01(root: Tag) -> bool:
    for paragraph in root.find_all("p"):
        if _HK01_END.match(_text(paragraph)):
            _drop_from(paragraph, root)
            return True
    return False


def _sibling_gap_text(start: Tag, end: Tag) -> str | None:
    """Text between two sibling elements, without whitespace; None if not siblings."""
    parts = []
    for sibling in start.next_siblings:
        if sibling is end:
            return re.sub(r"\s+", "", "".join(parts))
        parts.append(sibling.get_text() if isinstance(sibling, Tag) else str(sibling))
    return None


def _cnbeta_widget_start(root: Tag) -> Tag | None:
    """The 最新资讯 heading, only when 编辑精选 follows with no real text between."""
    headings = root.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])
    for heading, following in zip(headings, headings[1:]):
        if not (_CNBETA_WIDGET_FIRST.fullmatch(_text(heading)) and _CNBETA_WIDGET_NEXT.fullmatch(_text(following))):
            continue
        gap = _sibling_gap_text(heading, following)
        if gap is not None and len(gap) <= _CNBETA_WIDGET_GAP_CHARS:
            return heading
    return None


def _cnbeta(root: Tag) -> bool:
    start = _cnbeta_widget_start(root)
    if start is None:
        return False
    _drop_from(start, root)
    return True


def has_cnbeta_widgets(content: str | None) -> bool:
    """True when an extracted cnBeta body is the page sidebar (the article was missed)."""
    if not content:
        return False
    soup = BeautifulSoup(content, "html.parser")
    return _cnbeta_widget_start(soup.body or soup) is not None


def _rthk(root: Tag) -> bool:
    changed = False
    for image in root.find_all("img"):
        if (urlparse(image.get("src") or "").hostname or "").lower() == _RTHK_BEACON_HOST:
            image.extract()
            changed = True
    return changed


def _is_faq_question(node) -> bool:
    if not isinstance(node, Tag) or node.name != "p":
        return False
    marker = node.find("i")
    return (marker is not None and not marker.get_text(strip=True)
            and _text(node).endswith(("？", "?")))


def _is_faq_answer(node) -> bool:
    return (isinstance(node, Tag) and node.name == "p" and bool(_text(node))
            and not _is_faq_question(node) and not node.find(["img", "figure", "video", "iframe"]))


def _weekendhk(root: Tag) -> bool:
    """Remove the FAQ's question/answer pairs only; credits after it stay."""
    for question in root.find_all("p"):
        if not _is_faq_question(question):
            continue
        # Some bodies nest the FAQ inside another <p>: pair within its parent.
        blocks = [child for child in question.parent.children if isinstance(child, Tag)]
        run, j = [], blocks.index(question)
        while j < len(blocks) and _is_faq_question(blocks[j]):
            # Every stored FAQ question has exactly one answer paragraph
            # (144 of 144): a following paragraph such as an image credit
            # is article content and stays.
            if j + 1 >= len(blocks) or not _is_faq_answer(blocks[j + 1]):
                break
            run += [blocks[j], blocks[j + 1]]
            j += 2
        # An article's own question is never removed: the run must carry the
        # FAQ's campaign links.
        if not run or not any(_FAQ_LINK in (a.get("href") or "") for node in run for a in node.find_all("a")):
            continue
        previous = run[0].find_previous_sibling()
        while (isinstance(previous, Tag) and previous.name == "p"
               and not _text(previous) and not previous.find(["img", "video", "audio"])):
            run.insert(0, previous)
            previous = previous.find_previous_sibling()
        for node in run:
            node.extract()
        return True
    return False


_RULES = (
    (lambda source: source == "Yahoo 科技", _yahoo),
    (lambda source: source == "星島頭條", _stheadline),
    (lambda source: source.startswith("東網"), _oncc),
    (lambda source: source.startswith("HK01"), _hk01),
    (lambda source: source.startswith("RTHK"), _rthk),
    (lambda source: source in {"WeekendHK", "GoTrip"}, _weekendhk),
    (lambda source: source == "cnBeta", _cnbeta),
)


def strip_known_boilerplate(content: str | None, source: str) -> tuple[str | None, bool]:
    """Return (content, changed). Unchanged content is the same string."""
    rules = [rule for applies, rule in _RULES if applies(source or "")]
    if not content or not rules:
        return content, False
    soup = BeautifulSoup(content, "html.parser")
    root = soup.body or soup
    changed = False
    for rule in rules:
        changed = rule(root) or changed
    return (str(soup), True) if changed else (content, False)
