"""Read the public feeds published by CNKI's journal subscription service."""

import re
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import journal_monitor_pilot as sources
from journal_web_sources import article_url

HOST = "rss.cnki.net"
CODE = r"[A-Z0-9]{2,12}"
FEED_PATH = re.compile(r"/knavi/rss/(" + CODE + r")/?", re.ASCII | re.I)
BEIJING = timezone(timedelta(hours=8))
LABEL = "知网公开 RSS"
ABSTRACT_LABEL = "知网 RSS 简介，可能截断"
NOTE = "知网 RSS 提供滚动条目。条目日期由订阅源提供，首次发现日期由工具记录。"
NOTICES = ("征稿启事", "征文启事", "期刊目录", "本期目录", "下期预告")


def code_from_url(value):
    address = urlsplit(value.strip())
    match = FEED_PATH.fullmatch(address.path)
    if (address.scheme != "https" or address.netloc.lower() not in {HOST, "navi.cnki.net"} or not match):
        raise ValueError("请输入知网页面提供的 HTTPS RSS 订阅链接。")
    return match.group(1).upper()


def feed_url(code):
    if not re.fullmatch(CODE, code):
        raise ValueError("期刊订阅代码格式无效。")
    return f"https://{HOST}/knavi/rss/{code}"


def feed_papers(code, names):
    try:
        root = ElementTree.fromstring(sources.fetch(feed_url(code)))
    except ElementTree.ParseError as error:
        raise ValueError("知网订阅没有返回可解析的 RSS。") from error
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        raise ValueError("知网订阅没有返回 RSS 频道。")

    title = sources.plain(channel.findtext("title"))
    title = re.sub(r"\s*[-–—]\s*CNKI$", "", title, flags=re.I)
    expected = {sources.title_key(name) for name in names if name}
    if sources.title_key(title) not in expected:
        raise ValueError(f"订阅源显示《{title or '未知刊名'}》，与所选期刊不一致。")

    papers = {}
    items = channel.findall("item")
    if not items:
        raise ValueError("知网 RSS 频道没有返回条目，无法核对当前覆盖情况。")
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
