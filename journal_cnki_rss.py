"""Read the public feeds published by CNKI's journal subscription service."""

import re
from bisect import bisect_right
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

import journal_monitor_pilot as sources
import journal_net as net
from journal_web_sources import article_url

HOST = "rss.cnki.net"
CODE = r"[A-Z0-9]{2,12}"
FEED_PATH = re.compile(r"/knavi/(?:rss|alltables/journals)/(" + CODE + r")/?", re.ASCII | re.I)
JOURNAL_PATH = re.compile(r"/knavi/journals/(" + CODE + r")(?:/[^?#]*)?", re.ASCII | re.I)
HAN_CHARS = re.compile(r"[\u3400-\u9fff]+")
SUBTITLE_SPLIT = re.compile(r"[：:（(]")
BEIJING = timezone(timedelta(hours=8))
LABEL = "知网公开 RSS"
ABSTRACT_LABEL = "知网 RSS 简介，可能截断"
NOTE = "知网 RSS 提供滚动条目。条目日期由订阅源提供，首次发现日期由工具记录。"
NOTICES = ("征稿启事", "征文启事", "期刊目录", "本期目录", "下期预告")

# GB2312 / GBK Level-1 Hanzi boundary table mapped to standard Hanyu Pinyin initials.
_GBK_BOUNDARIES = (
    0xB0A1, 0xB0C5, 0xB2C1, 0xB4EE, 0xB6EA, 0xB7A2, 0xB8C1, 0xB9FE,
    0xBBF7, 0xBFA6, 0xC0AC, 0xC2E8, 0xC4C3, 0xC5B6, 0xC5BE, 0xC6DA,
    0xC8BB, 0xC8F6, 0xCBFA, 0xCDDA, 0xCEF4, 0xD1B9, 0xD4D1,
)
_GBK_INITIALS = "ABCDEFGHJKLMNOPQRSTWXYZ"
_PINYIN_OVERRIDES = {
    "重": "C", "厦": "X", "长": "C", "藏": "Z", "乐": "Y", "暨": "J",
    "缪": "M", "乾": "Q", "玮": "W", "鄱": "P", "泸": "L", "禅": "C",
    "筠": "J", "茗": "M", "萃": "C", "菁": "J", "睿": "R", "晖": "H",
    "昊": "H", "炜": "W", "煜": "Y", "鑫": "X",
}


def extract_code(value):
    """Extract an uppercase CNKI journal code from any CNKI journal or RSS HTTPS URL."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        address = urlsplit(value.strip())
    except ValueError:
        return ""
    host = (address.hostname or "").lower()
    if address.scheme != "https" or not (host == "cnki.net" or host.endswith(".cnki.net")):
        return ""
    match = FEED_PATH.fullmatch(address.path) or JOURNAL_PATH.fullmatch(address.path)
    if match:
        return match.group(1).upper()
    for param, item in parse_qsl(address.query, keep_blank_values=False):
        if param.lower() in {"pykm", "baseid"} and re.fullmatch(CODE, item.strip(), re.I):
            return item.strip().upper()
    return ""


def code_from_url(value):
    code = extract_code(value)
    if not code:
        raise ValueError("请输入知网期刊页或 RSS 的 HTTPS 链接。")
    return code


def feed_url(code):
    if not re.fullmatch(CODE, code):
        raise ValueError("期刊订阅代码格式无效。")
    return f"https://{HOST}/knavi/rss/{code}"


def _parse_rss(code):
    try:
        root = ElementTree.fromstring(sources.fetch(feed_url(code)))
    except ElementTree.ParseError as error:
        raise ValueError("知网订阅没有返回可解析的 RSS。") from error
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise ValueError("知网订阅没有返回 RSS 频道。")
    title = re.sub(r"\s*[-–—]\s*CNKI$", "", sources.plain(channel.findtext("title")), flags=re.I)
    items = channel.findall("item")
    if not items:
        raise ValueError("知网 RSS 频道没有返回条目，无法核对当前覆盖情况。")
    return title, items


def inspect_feed(code):
    """Fetch a CNKI RSS feed and return its normalized journal title and item count."""
    title, items = _parse_rss(code)
    return title, len(items)


def pinyin_initials(text):
    """Convert Chinese characters in text into uppercase Pinyin initials using stdlib GBK ordering."""
    letters = []
    for char in text:
        if char in _PINYIN_OVERRIDES:
            letters.append(_PINYIN_OVERRIDES[char])
            continue
        if not HAN_CHARS.fullmatch(char):
            continue
        try:
            raw = char.encode("gbk")
        except UnicodeEncodeError:
            continue
        if len(raw) == 2:
            point = (raw[0] << 8) | raw[1]
            if 0xB0A1 <= point <= 0xD7F9:
                index = bisect_right(_GBK_BOUNDARIES, point) - 1
                if index >= 0:
                    letters.append(_GBK_INITIALS[index])
    return "".join(letters)


def _variants_for_title(title, *, has_cn_prefix):
    full = pinyin_initials(title)
    parts = [pinyin_initials(part) for part in SUBTITLE_SPLIT.split(title, 1)]
    main = parts[0] if parts else full
    sub = parts[1] if len(parts) > 1 else ""
    candidates = []
    for s in (full, main):
        if len(s) == 4:
            candidates.extend((s, s[:3] + "Z"))
        elif len(s) > 4:
            candidates.extend((s[:4], s[:3] + s[-1], s[:2] + s[-2:], s[0] + s[1] + s[2] + s[-2]))
            if has_cn_prefix and s.startswith("ZG"):
                candidates.extend(("Z" + s[2] + s[-2:], "ZG" + s[2:4], s[2:6]))
        elif len(s) == 3:
            candidates.extend((s + "Z", s + "X", s + "K"))
        elif len(s) == 2:
            candidates.extend((s + "ZZ", s + "XK"))
    if main and sub:
        if len(main) >= 2 and len(sub) >= 2:
            candidates.append(main[:2] + sub[:2])
        if len(main) >= 3:
            candidates.append(main[:3] + sub[0])
    return candidates


def candidate_codes(title, aliases=()):
    """Generate up to 8 deduplicated CNKI 4-letter candidate codes from journal title and aliases."""
    seen = []
    for idx, name in enumerate((title, *(aliases or ()))):
        clean = (name or "").strip()
        if not clean:
            continue
        has_prefix = idx == 0 and clean.startswith("中国")
        for code in _variants_for_title(clean, has_cn_prefix=has_prefix):
            if re.fullmatch(CODE, code) and code not in seen:
                seen.append(code)
                if len(seen) >= 8:
                    return tuple(seen)
    return tuple(seen)


def probe_code(title, aliases=(), *, max_probes=5):
    """Try likely CNKI RSS codes and return the first one whose channel title matches strictly."""
    names = (title, *(aliases or ()))
    for code in candidate_codes(title, aliases)[:max_probes]:
        try:
            feed_papers(code, names)
            return code
        except net.Deferred:
            raise
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return ""


def feed_papers(code, names):
    title, items = _parse_rss(code)
    expected = {sources.title_key(name) for name in names if name}
    if sources.title_key(title) not in expected:
        raise ValueError(f"订阅源显示《{title or '未知刊名'}》，与所选期刊不一致。")

    papers = {}
    for item in items:
        title = sources.plain(item.findtext("title"))
        if not title or sources.journal_notice(title) or any(title.endswith(notice) for notice in NOTICES):
            continue
        url = (item.findtext("link") or "").strip()
        target = urlsplit(url)
        if target.scheme != "https" or target.hostname not in {"kns.cnki.net", "kns8.cnki.net"}:
            raise ValueError("知网 RSS 条目缺少可核验的文章链接。")
        date_text = (item.findtext("pubDate") or "").strip()
        rss_date = ""
        if date_text:
            stamp = parsedate_to_datetime(date_text)
            if stamp.tzinfo is None:
                raise ValueError("知网 RSS 条目日期缺少时区。")
            rss_date = stamp.astimezone(BEIJING).date().isoformat()
        key = article_url(url)
        if not key:
            continue
        authors = "; ".join(x.strip() for x in sources.plain(item.findtext("author")).split(";") if x.strip())
        abstract = sources.plain(item.findtext("description"))
        paper = sources.Paper("", title, authors, abstract=abstract,
                              abstract_source=ABSTRACT_LABEL if abstract else "",
                              publisher_url=url, identity_source=LABEL, source_id=key,
                              rss_date=rss_date, feed_source=LABEL, abstract_kind="snippet" if abstract else "")
        if key in papers and sources.title_key(papers[key].title) != sources.title_key(title):
            raise ValueError("知网 RSS 返回同一文章链接的不同题名。")
        papers[key] = paper
    return papers
