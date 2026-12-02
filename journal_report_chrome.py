"""Serve the current journal report as an English-language page for Chrome."""

import argparse
import csv
import io
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from hashlib import sha256
from html import escape, unescape
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from bs4 import BeautifulSoup

import journal_catalog as catalog
import journal_abstract_queue as abstract_queue
import journal_access as access
import journal_chinese as chinese
import journal_cnki_rss as cnki_rss
import journal_manual as manual
import journal_marks as reading
import journal_monitor_pilot as papers
import journal_refresh as refresh
import journal_store as store
import journal_web_sources as web
import journal_weekly as weekly

DEFAULT_PORT = 8767
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE_DIR = ROOT / "周报运行"
STYLESHEET = ROOT / "journal_editorial.css"
READER_ASSETS = {
    "/assets/journal-reader.js": (ROOT / "journal_reader.js", "text/javascript; charset=utf-8"),
    "/assets/journal-theme.js": (ROOT / "journal_theme.js", "text/javascript; charset=utf-8"),
    "/assets/journal-editorial.css": (STYLESHEET, "text/css; charset=utf-8"),
}
THEMES = (
    ("editorial", "编辑", "编辑风格"),
    ("soft-ui", "柔和", "柔和界面"),
    ("glassmorphism", "玻璃", "玻璃拟态"),
    ("neo-brutalist-playful", "野兽", "俏皮野兽派"),
)
REPORT_NAME = re.compile(r"(?:weekly|preview)-(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.html")
ISSUE_PATH = re.compile(
    r"(?:/week/(?P<end>\d{4}-\d{2}-\d{2}))?(?:/journal/(?P<journal>" + catalog.JOURNAL_KEY + r"))?"
)
MANUAL_PATH = re.compile(
    r"/collect/(?P<id>" + manual.RUN_ID + r")(?:/journal/(?P<journal>" + catalog.JOURNAL_KEY + r"))?"
)
MANUAL_STATUS_PATH = re.compile(r"/collect/(?P<id>" + manual.RUN_ID + r")/status")
RECENT_PATH = re.compile(
    r"/recent/(?P<days>7|14|15|21)(?:/(?P<end>\d{4}-\d{2}-\d{2}))?"
    r"(?:/journal/(?P<journal>" + catalog.JOURNAL_KEY + r"))?"
)
EDITION_PATH = re.compile(r"(?P<edition>/weekly|/preview)(?:/journal/(?P<journal>" + catalog.JOURNAL_KEY + r"))?")
ARTICLE_ANCHOR = r"article-(?:period|index|pending|rss)-[a-f0-9]{24}"
RESULT_ANCHOR = re.compile(r"result-" + catalog.JOURNAL_KEY + "-" + ARTICLE_ANCHOR)
RECENT_TITLE = "近期发文"
WEEKLY_TITLE = "正式周报"
PREVIEW_TITLE = "周报预览"
SAMPLE_TITLE = "周报样例"
MANUAL_TITLE = "手动采集快照"

LEGACY_JOURNAL_LABELS = {
    "management": ("Management Science", "Online publication dates from INFORMS RSS and Crossref."),
    "cities": ("Cities", "OpenAlex publication dates. First online dates await publisher verification."),
    "nature": ("Nature", "Research articles and reviews from the flagship journal, dated by online publication."),
    "geography": ("Acta Geographica Sinica (地理学报)", "Issue publication date. The journal publishes in Chinese."),
}
DATE_FIELDS = {
    "Crossref 在线发表日": "Crossref online publication date",
    "Crossref 发表日": "Crossref publication date",
    "Crossref 印刷发表日": "Crossref print publication date",
    "DOI 登记日，发表日待核": "DOI registration date · publication date pending",
    "INFORMS RSS 日期": "INFORMS RSS date",
    "Nature RSS 在线日期": "Nature RSS online date",
    "OpenAlex 发表日，待出版社核对": "OpenAlex publication date · publisher verification pending",
    "官网刊出日": "Issue publication date",
    chinese.CSSN_DATE_SOURCE: "Article posted on China Social Sciences Network",
}


def heading(node, value):
    node.string = value


NAV_ICONS = {
    "issues": '<svg class="nav-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/><path d="M5.5 6h5M5.5 9h5M5.5 11.5h3"/></svg>',
    "reading": '<svg class="nav-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2.5h8a1 1 0 0 1 1 1v10.5l-5-3-5 3V3.5a1 1 0 0 1 1-1Z"/></svg>',
    "archive": '<svg class="nav-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2.5" width="12" height="3" rx="1"/><path d="M3 5.5v7.5a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1V5.5M6.5 8.5h3"/></svg>',
    "watch": '<svg class="nav-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11"/><circle cx="5.5" cy="4.5" r="1.4" fill="currentColor"/><circle cx="10.5" cy="8" r="1.4" fill="currentColor"/><circle cx="6.5" cy="11.5" r="1.4" fill="currentColor"/></svg>',
}


def empty_state(doc, text, *, css="empty-section", href="", link_label=""):
    box = doc.new_tag("div", lang="zh-CN", translate="no", attrs={"class": f"empty-card {css}"})
    icon = BeautifulSoup(
        '<svg class="empty-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/></svg>',
        "lxml",
    ).svg
    msg = doc.new_tag("p")
    msg.string = text
    box.extend([icon, msg])
    if href and link_label:
        cta = doc.new_tag("a", href=href, attrs={"class": "manage-button manage-secondary empty-cta"})
        cta.string = link_label
        box.append(cta)
    return box


def masthead(doc, active, current_path):
    navigation = doc.new_tag("nav", attrs={"class": "masthead", "aria-label": "主导航",
                                          "lang": "zh-CN", "translate": "no"})
    brand = doc.new_tag("span", attrs={"class": "brand"})
    brand.append(doc.new_tag("i", attrs={"class": "brand-mark", "aria-hidden": "true"}))
    brand.append("期刊周报")
    navigation.append(brand)
    entries = (("/", RECENT_TITLE, "issues"), ("/reading-list", "待精读", "reading"),
               ("/history", "往期档案", "archive"), ("/journals", "管理期刊", "watch"))
    for href, label, icon in entries:
        anchor = doc.new_tag("a", href=href, attrs={"class": "main-link"})
        anchor.append(BeautifulSoup(NAV_ICONS[icon], "lxml").svg)
        anchor.append(label)
        if href == active:
            anchor["aria-current"] = "page" if href == current_path else "location"
        navigation.append(anchor)
    picker = doc.new_tag("div", attrs={"class": "theme-picker", "role": "group",
                                       "aria-label": "界面风格", "data-theme-picker": "", "hidden": ""})
    label = doc.new_tag("span", attrs={"class": "theme-picker-label"})
    label.string = "界面风格"
    grid = doc.new_tag("div", attrs={"class": "theme-grid"})
    for value, short_name, full_name in THEMES:
        btn = doc.new_tag("button", type="button", attrs={
            "class": "theme-option", "data-theme-choice": value,
            "aria-pressed": "false", "title": full_name,
        })
        swatch = doc.new_tag("span", attrs={"class": "theme-swatch", "data-swatch": value, "aria-hidden": "true"})
        btn.extend([swatch, short_name])
        grid.append(btn)
    picker.extend([label, grid])
    navigation.append(picker)
    return navigation


def stylesheet_href():
    try:
        version = STYLESHEET.stat().st_mtime_ns
    except OSError:
        version = 0
    return f"/assets/journal-editorial.css?v={version}"


def apply_editorial_style(doc, marks=None):
    if marks is not None:
        doc.head.append(doc.new_tag("meta", attrs={"name": "reading-token", "content": marks.token}))
        if not doc.select_one('script[src="/assets/journal-reader.js"]'):
            doc.body.append(doc.new_tag("script", src="/assets/journal-reader.js", defer=""))
    if doc.h1 and (nav := doc.select_one("nav.masthead")):
        target = doc.h1.attrs.setdefault("id", "page-title")
        doc.h1["tabindex"] = "-1"
        skip = doc.new_tag("a", href=f"#{target}", attrs={"class": "skip-page", "lang": "zh-CN", "translate": "no"})
        skip.string = "跳至正文"
        nav.insert_before(skip)
    style = doc.head.find("style")
    if style is not None:
        style.decompose()
    doc.head.append(doc.new_tag("script", src="/assets/journal-theme.js"))
    doc.head.append(doc.new_tag("link", rel="stylesheet", href=stylesheet_href()))


def section_layout(doc, section, title, note, *, navigation=None,
                   empty_text="No records in this issue."):
    section["class"] = ["journal-section"]
    label = doc.new_tag("header", attrs={"class": "section-heading"})
    for tag, value in (("h2", title), ("p", note)):
        original = section.find(tag, recursive=False)
        node = original.extract() if original is not None else doc.new_tag(tag)
        heading(node, value)
        label.append(node)
    if navigation is not None:
        label.append(navigation)
    listing = doc.new_tag("div", attrs={"class": "article-list"})
    for child in list(section.children):
        listing.append(child.extract())
    if not listing.select_one("article"):
        listing.append(empty_state(doc, empty_text))
    section.append(label)
    section.append(listing)


def supplement(doc, ident, records, title, note, *, search_label, opened=False):
    panel = doc.new_tag("details", id=ident, attrs={"class": "article-supplement", "data-search-group": search_label})
    if opened:
        panel["open"] = ""
    summary = doc.new_tag("summary", lang="zh-CN", translate="no")
    summary.string = f"{title}（{len(records)} 条）"
    description = doc.new_tag("p", lang="zh-CN", translate="no")
    description.string = note
    listing = doc.new_tag("div", attrs={"class": "article-list"})
    listing.extend(card.extract() for card in records)
    panel.extend([summary, description, listing])
    return panel


def issue_return(doc, issue_path, journal=None, search_return=("", ""), *, overview=False):
    nav = doc.new_tag("nav", attrs={"class": "issue-return", "aria-label": "返回期刊总览",
                                    "lang": "zh-CN", "translate": "no"})
    anchor = doc.new_tag("a", href=f"{issue_path}#journal-{journal}" if journal else issue_path)
    arrow = doc.new_tag("span", attrs={"aria-hidden": "true"})
    arrow.string = "←"
    anchor.extend([arrow, " 全部期刊"])
    query, hit = search_return
    if query and journal:
        back = doc.new_tag("a", href=journal_search_url(issue_path, query, hit))
        back.string = "← 返回搜索结果"
        nav.append(back)
    if not overview:
        nav.append(anchor)
    if issue_path.startswith("/week/"):
        archive = doc.new_tag("a", href="/history#week-" + issue_path.removeprefix("/week/"))
        archive.string = "← 返回往期档案"
        nav.append(archive)
    if journal and issue_path.startswith(("/week/", "/collect/")):
        recent = doc.new_tag("a", href=journal_path("/recent/7", journal))
        recent.string = "查看本刊近期发文"
        nav.append(recent)
    return nav


def issue_header(doc, header, title, issue_path, current_path, edition_label, listed_journal, search_return):
    intro = header.find("p", recursive=False)
    period = intro.strong.get_text(" ", strip=True).replace(" 至 ", " – ")
    recent = RECENT_PATH.fullmatch(issue_path)
    status = header.select_one("#run-status")
    if status is not None:
        status.extract()
        status["lang"] = "zh-CN"
        status["translate"] = "no"

    article_title = header.h1.extract()
    heading(article_title, title)
    header.clear()
    header["class"] = ["issue-head"]
    header.append(article_title)
    meta = doc.new_tag("div", attrs={"class": "issue-meta"})
    period_node = doc.new_tag("p", attrs={"class": "issue-period", "lang": "zh-CN", "translate": "no"})
    edition = doc.new_tag("span", attrs={"class": "edition-label"})
    if recent:
        edition.string = (f'截至 {recent["end"]} · {recent["days"]} 天' if recent["end"]
                          else f'最近 {recent["days"]} 天')
    else:
        edition.string = edition_label
    dates = doc.new_tag("span", attrs={"class": "edition-dates", "translate": "no"})
    dates.string = period
    period_node.extend([edition, dates])
    meta.append(period_node)
    if status is not None and issue_path == current_path:
        meta.append(status)
    header.append(meta)
    active = "/" if issue_path in {"/", "/weekly", "/preview"} or recent else "/history"
    header.insert_before(masthead(doc, active, current_path))
    if issue_path != current_path or issue_path.startswith("/week/"):
        header.insert_before(issue_return(doc, issue_path, listed_journal, search_return,
                                          overview=issue_path == current_path))


def journal_path(issue_path, journal):
    return f"{issue_path.rstrip('/')}/journal/{journal}"


def search_context(params, journal):
    query = " ".join(params.get("from_search", [""])[0][:160].split())
    hit = params.get("return_hit", [""])[0]
    if not RESULT_ANCHOR.fullmatch(hit):
        match = params.get("match", [""])[0]
        hit = f"result-{journal}-{match}" if journal and re.fullmatch(ARTICLE_ANCHOR, match) else ""
    return (query, hit) if query else ("", "")


def carry_search(path, context):
    query, hit = context
    if not query:
        return path
    params = {"from_search": query}
    if hit:
        params["return_hit"] = hit
    return path + ("&" if "?" in path else "?") + urlencode(params)


def manual_recent_path(run):
    begin, end = date.fromisoformat(run["begin"]), date.fromisoformat(run["end"])
    days = (end - begin).days + 1
    return f"/recent/{days}/{end}" if days in {7, 14, 15, 21} else None


def run_location(run):
    path = manual_recent_path(run) or "/recent/7"
    if run["status"] == "complete":
        return path + "#journals-title"
    return f'{path}?{urlencode({"run": run["id"]})}#collection-result'


def run_for_window(runs, begin, end, requested):
    try:
        run = runs.get(requested)
    except FileNotFoundError:
        return None, ("找不到指定的采集记录。", "/history", "查看历史采集记录")
    if (run["begin"], run["end"]) == (begin, end):
        return run, None
    message = f'指定的采集记录覆盖 {run["begin"]} 至 {run["end"]}，与当前日期范围不匹配。'
    if run["status"] in {"complete", "partial"}:
        return None, (message, f'/collect/{run["id"]}', "打开指定采集快照")
    if manual_recent_path(run):
        return None, (message, run_location(run), "打开指定采集记录")
    return None, (message, "/history", "查看历史采集记录")


@dataclass(frozen=True)
class IssueJournal:
    title: str
    note: str
    articles: str
    abstracts: str
    rss_mode: str = ""
    rss_count: int = 0
    pending_count: int = 0
    coverage: str = ""
    last_success: str = ""
    coverage_begin: str = ""
    coverage_end: str = ""
    index_count: int = 0
    index_abstracts: int = 0
    coverage_gaps: str = ""
    coverage_unverified: str = ""
    rss_name: str = "知网 RSS"
    last_range: str = ""
    verified_begin: str = ""
    verified_end: str = ""
    rss_available: bool = False


def report_journals(doc):
    overview = doc.select_one('section[aria-label="两周统计"]')
    if overview is None:
        raise ValueError("The journal summary is missing from the source report.")
    journals = {}
    for row in overview.select("tbody tr"):
        link = row.select_one('th a[href^="#"]')
        cells = row.find_all("td", recursive=False)
        if link is None or len(cells) < 5:
            raise ValueError("The source report has incomplete journal statistics.")
        key = link["href"][1:]
        if not re.fullmatch(catalog.JOURNAL_KEY, key) or key in journals:
            raise ValueError("The source report contains an invalid or duplicate journal key.")
        title, note = LEGACY_JOURNAL_LABELS.get(key, (link.get_text(" ", strip=True), cells[4].get_text(" ", strip=True)))
        if row.has_attr("data-coverage-status"):
            note = cells[4].get_text(" ", strip=True)
        articles, abstracts = (cell.get_text(strip=True) for cell in cells[1:3])
        section = doc.main.find(id=key, recursive=False)
        indexed = indexed_cards(section) if section else []
        pending = pending_container(doc, section, key)
        indexed_abstracts = sum(full_abstract(card) for card in indexed)
        if any(card.parent is section for card in indexed):
            verified = [card for card in section.find_all("article", recursive=False) if not has_only_index_date(card)]
            articles = str(len(verified))
            abstracts = f"{sum(full_abstract(card) for card in verified)}/{articles}"
        journals[key] = IssueJournal(title, note, articles, abstracts,
                                     row.get("data-rss-mode", ""), int(row.get("data-rss-count", 0)),
                                     len(pending.select("article[data-doi]")) if pending else 0,
                                     coverage=row.get("data-coverage-status", ""),
                                     last_success=row.get("data-coverage-last-success", ""),
                                     coverage_begin=row.get("data-coverage-begin", ""),
                                     coverage_end=row.get("data-coverage-end", ""),
                                     index_count=len(indexed),
                                     index_abstracts=indexed_abstracts,
                                     coverage_gaps=row.get("data-coverage-gaps", ""),
                                     coverage_unverified=row.get("data-coverage-unverified", ""),
                                     rss_name=row.get("data-rss-name", "知网 RSS"),
                                     last_range=row.get("data-coverage-last-range", ""),
                                     verified_begin=row.get("data-coverage-verified-begin", ""),
                                     verified_end=row.get("data-coverage-verified-end", ""),
                                     rss_available=row.get("data-coverage-rss-available") == "yes")
    return journals


def journal_switcher(doc, issue_path, journal, journals, search_return=("", "")):
    nav = doc.new_tag("nav", attrs={"class": "issue-journals", "aria-labelledby": "issue-journals-title"})
    picker = doc.new_tag("details", attrs={"class": "journal-picker"})
    title = doc.new_tag("summary", id="issue-journals-title")
    title.string = "切换期刊"
    title.attrs.update(lang="zh-CN", translate="no")
    listing = doc.new_tag("ul", attrs={"role": "list"})
    for key, entry in journals.items():
        row = doc.new_tag("li")
        link = doc.new_tag("a", href=carry_search(journal_path(issue_path, key), search_return))
        link.string = entry.title
        if key == journal:
            link["aria-current"] = "page"
        row.append(link)
        listing.append(row)
    nav.append(listing)
    picker.extend([title, nav])
    return picker


def journal_indicator(state, *, last_success="", last_range="", verified_span=None, ident="", scope=""):
    if state not in store.STATUS_LABELS:
        return ""
    explanation = [scope, store.STATUS_LABELS[state]] if scope else [store.STATUS_LABELS[state]]
    if last_success:
        explanation.append("上次成功 " + last_success[:16].replace("T", " "))
    if last_range:
        explanation.append("上次可用查询 " + last_range)
    weeks = ""
    if verified_span and all(verified_span):
        first, last = verified_span
        try:
            duration = (date.fromisoformat(last) - date.fromisoformat(first)).days + 1
        except ValueError:
            duration = 0
        if duration >= 7:
            count = min(duration // 7, 3)
            suffix = "+" if duration >= 28 else ""
            weeks = f'<span class="journal-weeks" data-weeks="{count}" aria-hidden="true">{count}周{suffix}</span>'
            explanation.append(f"最近一次核实的范围 {first} 至 {last}（{duration} 天）")
    label = escape(" · ".join(explanation), quote=True)
    identifier = f' id="{escape(ident, quote=True)}"' if ident else ""
    return (f'<span class="journal-indicator" data-state="{state}"{identifier} lang="zh-CN" translate="no" '
            f'title="{label}" role="img" aria-label="{label}">'
            f'<span class="journal-status-dot" aria-hidden="true"></span>{weeks}</span>')


def article_count_note(doc, entry):
    descriptions = []
    if entry.pending_count:
        descriptions.append(f"{entry.pending_count} 条记录仅有 DOI 登记日期")
    if entry.index_count:
        descriptions.append(f"{entry.index_count} 篇采用待核索引日期")
    if entry.rss_count:
        scope = "按订阅日期归入期内，发表日待核" if entry.rss_mode == "dated" else "另列"
        descriptions.append(f"{entry.rss_name} {entry.rss_count} 条{scope}")
    if not descriptions:
        return None
    explanation = " · ".join(descriptions)
    badge = doc.new_tag("span", attrs={"class": "journal-count-note", "lang": "zh-CN", "translate": "no",
                                      "role": "img", "aria-label": explanation, "title": explanation})
    badge.string = (f"索引待核 {entry.index_count}" if entry.index_count else
                    "日期待核" if entry.pending_count else f"RSS 候选 {entry.rss_count}")
    return badge


def journal_index(doc, journals, issue_path):
    index = doc.new_tag("section", attrs={"class": "journal-index", "aria-labelledby": "journals-title"})
    labels = ("已核实篇数", "已核实摘要")
    column_header = doc.new_tag("div", attrs={"class": "journal-index-header"})
    title = doc.new_tag("h2", id="journals-title", lang="zh-CN", translate="no")
    title.string = "期刊目录"
    size = doc.new_tag("span", attrs={"class": "directory-count"})
    size.string = f"{len(journals)} 本"
    title.append(size)
    column_header.append(title)
    for label in labels:
        caption = doc.new_tag("span", attrs={"aria-hidden": "true", "lang": "zh-CN", "translate": "no"})
        caption.string = label
        column_header.append(caption)
    index.append(column_header)

    if not journals:
        index.append(empty_state(doc, "本期没有监测期刊。", css="archive-empty",
                                 href="/journals#add-journal", link_label="前往添加期刊"))
        return index

    listing = doc.new_tag("ul", attrs={"class": "journal-index-list", "role": "list"})
    for key, entry in journals.items():
        row = doc.new_tag("li", id=f"journal-{key}")
        link = doc.new_tag("a", href=journal_path(issue_path, key), attrs={"class": "journal-index-link"})
        name_block = doc.new_tag("div", attrs={"class": "journal-index-name"})
        journal_name = doc.new_tag("span", id=f"{key}-name", attrs={"class": "journal-index-title"})
        if alias := re.fullmatch(r"(.+\s+)([（(][\u3400-\u9fff]{2,10}[）)])", entry.title):
            journal_name.append(alias[1])
            suffix = doc.new_tag("span", attrs={"class": "journal-alias"})
            suffix.string = alias[2]
            journal_name.append(suffix)
        else:
            journal_name.string = entry.title
        link.append(journal_name)
        name_block.append(link)
        description_ids = []
        status = journal_indicator(entry.coverage, last_success=entry.last_success, last_range=entry.last_range,
                                   verified_span=(entry.verified_begin, entry.verified_end), ident=f"{key}-coverage")
        if status:
            indicator = BeautifulSoup(status, "lxml").span
            hint = indicator["title"]
            for attr in ("title", "role", "aria-label"):
                del indicator[attr]
            control = doc.new_tag("details", attrs={"class": "journal-status-details", "name": "journal-status",
                                                   "lang": "zh-CN", "translate": "no"})
            summary = doc.new_tag("summary", attrs={"title": hint, "aria-label": f"查看 {entry.title} 的采集状态"})
            summary.append(indicator)
            info = doc.new_tag("span", id=f"{key}-coverage-note", attrs={"class": "journal-status-note"})
            info.string = hint
            summary["aria-describedby"] = info["id"]
            control.extend([summary, info])
            name_block.extend([" ", control])
        row.append(name_block)
        for metric, label, number in zip(("articles", "abstracts"), labels, (entry.articles, entry.abstracts)):
            stat = doc.new_tag("span", id=f"{key}-{metric}", attrs={"class": "journal-index-stat"})
            description_ids.append(stat["id"])
            caption = doc.new_tag("span", attrs={"class": "journal-index-caption", "lang": "zh-CN", "translate": "no"})
            caption.string = label
            value = doc.new_tag("strong")
            value.string = number
            measures = doc.new_tag("span", attrs={"class": "journal-stat-values"})
            measures.append(value)
            if metric == "abstracts" and (ratio := re.fullmatch(r"(\d+)/(\d+)", number)):
                collected, total = map(int, ratio.groups())
                value.string = ratio[1]
                denominator = doc.new_tag("span", attrs={"class": "abstract-total"})
                denominator.string = "/" + ratio[2]
                value.append(denominator)
                if 0 <= collected <= total and total > 0:
                    ratio_pct = collected / total
                    band = "high" if ratio_pct >= 0.7 else "mid" if ratio_pct >= 0.3 else "low"
                    measures.append(doc.new_tag("meter", value=str(collected), max=str(total),
                                                attrs={"class": "abstract-meter", "data-ratio": band, "aria-hidden": "true"}))
            note = article_count_note(doc, entry) if metric == "articles" else None
            if note is not None:
                measures.extend([" ", note])
            if metric == "abstracts" and entry.index_count:
                note = doc.new_tag("span", attrs={"class": "journal-count-note", "lang": "zh-CN", "translate": "no"})
                note.string = f"待核 {entry.index_abstracts}/{entry.index_count}"
                measures.extend([" ", note])
            stat.extend([caption, " ", measures])
            row.append(stat)
        arrow = doc.new_tag("span", attrs={"class": "row-arrow", "aria-hidden": "true"})
        arrow.string = "→"
        row.append(arrow)
        link["aria-labelledby"] = journal_name["id"]
        link["aria-describedby"] = " ".join(description_ids)
        listing.append(row)
    index.append(listing)
    if any(entry.coverage in store.STATUS_LABELS for entry in journals.values()):
        legend = doc.new_tag("details", attrs={"class": "journal-legend", "lang": "zh-CN", "translate": "no"})
        heading_ = doc.new_tag("summary")
        heading_.string = "标记说明"
        explanation = doc.new_tag("p")
        explanation.string = ("绿点表示当前范围已查，黄点表示部分来源或滚动覆盖，红点表示采集失败，灰点表示尚未核实。"
                              "周数表示最近一次核对范围包含的整周。轻点状态标记可查看日期和说明。")
        legend.extend([heading_, explanation])
        index.append(legend)
    return index


def article_id(card, group):
    identity = card.get("data-doi") or card.get("data-source-id") or card.h3.get_text(" ", strip=True)
    digest = sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"article-{group}-{digest}"


def full_abstract(card):
    if card.has_attr("data-full-abstract"):
        return card["data-full-abstract"] == "true"
    abstract = card.select_one(".abstract")
    return bool(abstract and "RSS 简介" not in abstract.parent.get_text(" ", strip=True))


def has_only_index_date(card):
    if card.has_attr("data-date-basis"):
        return card["data-date-basis"] == "index"
    labels = {node.get_text(strip=True) for node in card.select(".article-dates strong")}
    dates = dict(papers.DATE_TYPES)
    if dates["index"] in labels:
        return not any(dates[kind] in labels for kind in ("online", "issue", "post"))
    return "OpenAlex 发表日" in card.select_one(".metadata").get_text(" ", strip=True)


def indexed_cards(section):
    return [card for card in section.select(":scope > article, :scope > .index-entries > article")
            if has_only_index_date(card)]


def pending_container(doc, section, journal):
    if section and (group := section.find(class_="pending-entries", recursive=False)):
        return group
    if journal == "cities":
        return doc.main.find(id="pending", recursive=False)


def article_access_badge(doc, record, marks):
    evidence, language = (marks.access_for(record) if marks else
                          (access.decode(record.get("access")), record.get("language", "")))
    if not access.english(record["title"], language):
        return None
    status = evidence.get("status", "")
    if status not in access.STATUS:
        status = "unknown"
    label = {"green": "OA · 仓储版", "bronze": "免费全文", "closed": "非 OA",
             "unknown": "OA 待核实", "open": "OA 线索"}.get(status, "OA")
    detail = " · ".join(filter(None, (access.STATUS.get(status, "暂无可核实的全文开放状态"),
                                      evidence.get("source"), evidence.get("checked"), evidence.get("license"))))
    wrap = doc.new_tag("div", attrs={"class": "article-access", "lang": "zh-CN", "translate": "no"})
    url = access.https(evidence.get("url")) if status not in {"closed", "unknown"} else ""
    if papers.VIRAL_MECHANISM.search(record["title"]):
        url = ""
    attrs = {"class": "access-badge", "data-access-status": status, "title": detail}
    badge = doc.new_tag("a" if url else "span", attrs=attrs)
    if url:
        badge.attrs.update(href=url, rel="noreferrer", **{"aria-label": label + " · " + detail})
    badge.string = label
    wrap.append(badge)
    return wrap


def prepare_articles(doc, section, *, rss_mode="", marks=None, journal="", name=""):
    for card in section.select("article"):
        record = reading.article_record(card, journal, name)
        if marks:
            marks.decorate(card, record)
        if badge := article_access_badge(doc, record, marks):
            card.h3.insert_after(badge)
        group = ("pending" if section.get("id") == "pending" or card.find_parent(class_="pending-entries") else
                 "rss" if card.find_parent(class_="rss-entries") else
                 "index" if has_only_index_date(card) else "period")
        card["id"] = article_id(card, group)
        title = card.select_one("h3 a") or card.h3
        heading(title, unescape(title.get_text(" ", strip=True)))
        is_chinese = bool(catalog.HAN.search(title.get_text())) if card.select_one(".article-dates") else (
            bool(rss_mode) or section.get("id") == "geography" or section.get("id") in catalog.LOCAL_SOURCE_LABELS
        )
        card.select_one(".authors")["translate"] = "no"
        metadata = card.select_one(".metadata")
        for string in metadata.find_all(string=True, recursive=False):
            value = str(string)
            for original, replacement in DATE_FIELDS.items():
                value = value.replace(original, replacement)
            value = value.replace("研究类候选", "Research candidate").replace("综述", "Review")
            string.replace_with(value)
        doi_link = metadata.select_one("a")
        if doi_link is not None:
            doi_link["translate"] = "no"
        details = card.select_one("details:has(.abstract)")
        if details is not None:
            details.attrs.pop("open", None)
            if is_chinese:
                details["lang"] = "zh-CN"
                details["translate"] = "no"
            else:
                source = details.summary.get_text(" ", strip=True).split("·", 1)[-1].strip()
                kind = "Source excerpt" if details.get("data-abstract-kind") == "snippet" else "Abstract"
                heading(details.summary, f"{kind} · {source}")
        if is_chinese:
            title["lang"] = "zh-CN"
            title["translate"] = "no"
        missing = card.select_one(".missing")
        if missing and not missing.has_attr("data-abstract-status"):
            heading(missing, "Abstract unavailable from the sources checked.")
        elif missing:
            missing["lang"] = "zh-CN"
            missing["translate"] = "no"


def coverage_label(entry, *, with_span=False):
    text = store.STATUS_LABELS[entry.coverage]
    if with_span and entry.coverage_begin and entry.coverage_end:
        text += f" · 查询 {entry.coverage_begin} 至 {entry.coverage_end}"
    if entry.last_success:
        text += " · 上次成功 " + entry.last_success[:16].replace("T", " ")
    return text

def source_panel(doc, audit):
    panel = doc.new_tag("details", id="audit")
    summary = doc.new_tag("summary", lang="zh-CN", translate="no")
    summary.string = "数据来源与核验"
    panel.append(summary)
    for node in audit.find_all(recursive=False):
        if node != audit.h2:
            node["lang"] = "zh-CN"
            node["translate"] = "no"
            panel.append(node.extract())
    return panel


def range_switcher(doc, issue_path, journal, editions, query="", search_return=("", "")):
    nav = doc.new_tag("nav", attrs={"class": "range-switcher", "aria-label": "报告范围",
                                    "lang": "zh-CN", "translate": "no"})
    active = RECENT_PATH.fullmatch(issue_path)
    ending = f'/{active["end"]}' if active and active["end"] else ""
    days = {7, 21}
    if active:
        days.add(int(active["days"]))
    choices = [(f"/recent/{duration}{ending}", f"{duration} 天" if ending else f"最近 {duration} 天")
               for duration in sorted(days)]
    if ending:
        choices.append((f'/recent/{active["days"]}', "查看本刊最新发文" if journal else "查看最新发文"))
    published, _ = editions
    choices.append(("/weekly", "最新正式周报" if published else "正式周报发布状态"))
    choices.append(("/preview", PREVIEW_TITLE))
    for path, label in choices:
        href = journal_path(path, journal) if journal else path
        if path.startswith("/recent/"):
            if journal and search_return[0]:
                context = search_return if path == issue_path else (search_return[0], "")
                href = carry_search(href, context)
            elif query:
                href = journal_search_url(href, query)
        link = doc.new_tag("a", href=href)
        if journal:
            link["data-article-range"] = ""
        if issue_path == path:
            link["aria-current"] = "page"
        link.string = label
        nav.append(link)
    return nav


def journal_search_form(doc, issue_path, query):
    form = BeautifulSoup("""<form class="all-journal-search" method="get" role="search" lang="zh-CN" translate="no">
<label for="journal-search">搜索全部监测期刊</label>
<input id="journal-search" name="q" type="search" maxlength="160" required placeholder="跨刊搜索题名、作者或 DOI">
<button type="submit" class="manage-button">搜索</button></form>""", "lxml").form
    form["action"] = issue_path + "#journal-search-results"
    form.input["value"] = query
    if query:
        clear = doc.new_tag("a", href=issue_path)
        clear.string = "清除"
        form.append(clear)
    return form


def journal_search_url(path, query, hit=""):
    return f'{path}?{urlencode({"q": query})}#{hit or "journal-search-results"}'


def search_terms(query):
    text = unicodedata.normalize("NFKC", query).lower()
    text = re.sub(r"(?<!\S)(?:https?://)?(?:dx\.)?doi\.org/(10\.\d{4,9}(?:/|%2f)[^\s?#]+)(?:[?#]\S*)?",
                  lambda match: unquote(match[1]).lower(), text)
    return re.sub(r"(?<!\S)doi:\s*(?=10\.\d{4,9}/)", "", text).split()


def search_journal_articles(doc, main, journals, issue_path, query, marks=None):
    terms = search_terms(query)
    labels = {"period": "期内文章", "index": "索引日期待核", "pending": "发表日期待核", "rss": "RSS 候选"}
    counts = dict.fromkeys(labels, 0)
    matches = []
    for key, entry in journals.items():
        section = main.find(id=key, recursive=False)
        if section is None:
            continue
        groups = {"period": [card for card in section.find_all("article", recursive=False)
                             if not has_only_index_date(card)],
                  "index": indexed_cards(section), "rss": section.select(".rss-entries article")}
        if pending := pending_container(doc, section, key):
            groups["pending"] = pending.select("article")
        for group, cards in groups.items():
            for card in cards:
                title = unescape(card.h3.get_text(" ", strip=True))
                authors = card.select_one(".authors").get_text(" ", strip=True)
                words = unicodedata.normalize("NFKC", " ".join((title, authors, card.get("data-doi", "")))).lower()
                if not all(term in words for term in terms):
                    continue
                metadata = card.select_one(".metadata")
                basis = "".join(metadata.find_all(string=True, recursive=False)).strip(" ·")
                day = re.search(r"\b\d{4}-\d{2}-\d{2}\b", basis)
                matches.append((day.group() if day else "", title, key, entry.title, group, basis, article_id(card, group), card))
                counts[group] += 1
    results = doc.new_tag("section", id="journal-search-results",
                          attrs={"class": "journal-search-results", "aria-labelledby": "journal-search-title"})
    heading_ = doc.new_tag("h2", id="journal-search-title", lang="zh-CN", translate="no")
    heading_.string = "跨刊搜索结果"
    summary = doc.new_tag("p", attrs={"class": "journal-search-summary", "role": "status",
                                      "lang": "zh-CN", "translate": "no"})
    summary.string = " · ".join(f'{label} {counts[group]} {"篇" if group == "period" else "条"}'
                               for group, label in labels.items() if group == "period" or counts[group])
    results.extend([heading_, summary])
    if not matches:
        empty = doc.new_tag("p", attrs={"class": "empty-section", "lang": "zh-CN", "translate": "no"})
        empty.string = "当前时段没有匹配的记录。可以调整关键词或切换时间范围。"
        results.append(empty)
        return results

    listing = doc.new_tag("ol", attrs={"class": "journal-search-list", "aria-label": "按日期排列的匹配记录"})
    for day, title, key, name, group, basis, ident, card in sorted(matches, key=lambda match: match[0], reverse=True):
        row = doc.new_tag("li", id=f"result-{key}-{ident}", attrs={"data-sort-date": day})
        record = reading.article_record(card, key, name)
        if marks:
            marks.decorate(row, record)
        params = urlencode({"from_search": query, "match": ident})
        anchor = doc.new_tag("a", href=f"{journal_path(issue_path, key)}?{params}#{ident}")
        anchor.string = title
        details = doc.new_tag("p", attrs={"class": "journal-search-metadata"})
        tag = doc.new_tag("span", attrs={"class": "result-group", "data-group": group,
                                         "lang": "zh-CN", "translate": "no"})
        tag.string = labels[group]
        details.extend([tag, " ", name, " · ", basis])
        row.extend([anchor, details])
        if badge := article_access_badge(doc, record, marks):
            anchor.insert_after(badge)
        listing.append(row)
    results.append(listing)
    return results


def coverage_notes(entry):
    notes = []
    if entry.coverage_gaps:
        notes.append(f"部分来源尚未查询 {entry.coverage_gaps}")
    if entry.coverage_unverified:
        notes.append(f"已查询，完整覆盖尚未核实 {entry.coverage_unverified}")
    if entry.coverage == "limited" and not notes:
        notes.append("来源仅覆盖滚动订阅或单期")
    return notes


def coverage_notice(doc, journals):
    gaps = [(entry.title, notes) for entry in journals.values() if (notes := coverage_notes(entry))]
    if not gaps:
        return None
    notice = doc.new_tag("details", attrs={"class": "range-coverage", "lang": "zh-CN", "translate": "no"})
    summary = doc.new_tag("summary")
    summary.string = f"{len(gaps)} 本期刊的时段覆盖待核实 · 查看详情"
    listing = doc.new_tag("ul")
    for title, notes in gaps:
        item = doc.new_tag("li")
        item.string = " · ".join((title, *notes))
        listing.append(item)
    notice.extend([summary, listing])
    return notice


def schedule_time(value):
    return f"{value.month:02d} 月 {value.day:02d} 日 {value.hour:02d}:{value.minute:02d}"


def schedule_panel(doc, state):
    status = weekly.schedule_overview(state, datetime.now(weekly.BEIJING))
    shown = status["events"]
    panel = doc.new_tag("details", id="schedule", attrs={"class": "schedule-panel", "lang": "zh-CN", "translate": "no"})
    summary = doc.new_tag("summary")
    planned = schedule_time(status["weekly_next"])
    summary.string = (f"待补正式周报 · 截至 {status['missing'][-1]}"
                      if status["missing"] else "部分周报来源待补查" if status["partial"]
                      else f"定时收集与发布 · 下次周报 {planned}")
    panel.append(summary)
    facts = doc.new_tag("ul")
    last = shown.get("published")
    complete = shown.get("complete")
    reused = status["daily_status"]["reused"]
    reused_label = ""
    if reused:
        first = datetime.fromisoformat(reused[0]).strftime("%m-%d %H:%M")
        last_reused = datetime.fromisoformat(reused[-1]).strftime("%m-%d %H:%M")
        span = first if first == last_reused else f"{first} 至 {last_reused}"
        reused_label = f"最近日采集沿用 {len(reused)} 个来源 · 原检查时间 {span}"
    for text_ in (
        daily_caption(status["daily_status"]),
        reused_label,
        f"下次日采集 {schedule_time(status['daily_next'])}（北京时间）",
        f"下次正式周报 {planned}（北京时间）",
        "本机需开机并保持 Windows 登录。休眠时能否准点运行取决于 Windows 唤醒设置。",
        (f"上次出报 {last['stamp'][:16].replace('T', ' ')} · 截至 {last['end']}"
         + (" · 部分来源失败" if last["status"] == "partial" else "")) if last else "尚未记录新版自动出报",
        (f"上次来源检查无报错的出报 {complete['stamp'][:16].replace('T', ' ')}" if complete
         else "尚未记录来源检查无报错的出报"),
        ("待补周报 " + "、".join(end.isoformat() for end in status["missing"][-5:])) if status["missing"] else "应发布的周报已生成",
        ("仍有来源待补查的周报 " + "、".join(map(str, status["partial"][-5:]))) if status["partial"] else "",
    ):
        if not text_:
            continue
        row = doc.new_tag("li")
        row.string = text_
        facts.append(row)
    panel.append(facts)
    issues = [f"日采集 · {error}" for error in shown.get("daily", {}).get("errors", [])]
    for end, event in sorted(status["issue_attempts"].items(), reverse=True)[:5]:
        issues.extend(f"截至 {end} 的周报 · {error}" for error in event["errors"])
    if issues:
        failures = doc.new_tag("ul", attrs={"aria-label": "最近采集或发布错误"})
        for error in issues:
            item = doc.new_tag("li")
            item.string = error
            failures.append(item)
        panel.append(failures)
    return panel


def daily_caption(status):
    labels = {"waiting": "等待首次运行", "pending": "等待启动", "running": "进行中",
              "missed": "未记录本期任务", "complete": "完成", "partial": "部分完成", "failed": "失败或中断"}
    phase = status["status"]
    stamp = status["expected"] if phase in {"pending", "missed"} else status["date"]
    text = f"定时日采集{f' {stamp[5:]}' if stamp else ''} · {labels[phase]}"
    if status["total"] and phase in {"complete", "partial", "failed", "missed"}:
        caption = "上次 " if phase == "missed" else ""
        text += f" · {caption}{status['ok']}/{status['total']} 个来源成功"
    return text


def background_line(doc, state, refresh_token, *, overview):
    node = doc.new_tag("div", attrs={"class": "collection-line", "lang": "zh-CN", "translate": "no"})
    if overview:
        daily = doc.new_tag("a", href="#schedule", attrs={"class": "status-pill", "data-daily-collection": ""})
        daily.string = daily_caption(weekly.daily_status(state, datetime.now(weekly.BEIJING)))
        node.append(daily)
    if refresh_token:
        live = doc.new_tag("span", attrs={"class": "status-pill live-pill", "data-background-status": refresh_token,
                                          "role": "status", "hidden": ""})
        node.append(live)
    return node


def run_problem_notice(doc, problem):
    message, href, label = problem
    notice = doc.new_tag("section", id="collection-result", attrs={
        "class": "latest-collection", "lang": "zh-CN", "translate": "no", "aria-label": "采集记录提示",
    })
    status = doc.new_tag("p", attrs={"role": "status"})
    status.string = message
    link = doc.new_tag("a", href=href, attrs={"class": "collection-result-link"})
    link.string = label
    notice.extend([status, link])
    return notice


def latest_run_notice(doc, run, *, follow, return_path="", report_available=False, load_results=False):
    running = run["status"] == "running"
    notice = doc.new_tag("section", id="collection-result",
                         attrs={"class": "latest-collection", "lang": "zh-CN", "translate": "no",
                                           "aria-label": "手动采集记录"})
    status = doc.new_tag("p", attrs={"role": "status"})
    count = len(run["journals"])
    title = run["journals"][0] if count == 1 else f"{count} 本期刊"
    status.string = f'手动采集 {title} · {manual.RUN_LABELS[run["status"]]}'
    notice.append(status)
    if running and follow:
        notice["data-manual-status"] = f'/collect/{run["id"]}/status'
    if load_results and run["status"] in {"complete", "partial"}:
        load = doc.new_tag("button", type="button", attrs={"class": "manage-button", "data-load-collection": ""})
        load.string = "加载本次结果"
        notice.append(load)
    if run["status"] == "partial":
        status.string += " · 有可用结果" if load_results else " · 可用结果已更新"
        if report_available:
            snapshot = doc.new_tag("a", href=f'/collect/{run["id"]}#audit')
            snapshot.string = "查看本次采集明细"
            notice.append(snapshot)
        if errors := run.get("source_errors"):
            details = doc.new_tag("details")
            summary = doc.new_tag("summary")
            summary.string = f"未完成来源（{len(errors)}）"
            listing = doc.new_tag("ul")
            for error in errors:
                item = doc.new_tag("li")
                item.string = error
                listing.append(item)
            details.extend([summary, listing])
            notice.append(details)
        if return_path:
            dismiss = doc.new_tag("a", href=return_path, attrs={"data-article-range": ""})
            dismiss.string = "关闭提示"
            notice.append(dismiss)
    elif run["status"] not in {"running", "complete"}:
        if run.get("message"):
            status.string += f' · {run["message"]}'
        link = doc.new_tag("a", href="/history?manual_page=1#manual-history")
        link.string = "查看手动采集记录"
        notice.append(link)
    return notice


def article_tools(doc):
    tools = BeautifulSoup("""<section class="article-tools" id="article-tools" lang="zh-CN" translate="no" hidden
aria-label="筛选本刊文章">
<form>
<label for="article-search">搜索本刊文章</label>
<input type="search" id="article-search" placeholder="输入题名、作者或 DOI" autocomplete="off" maxlength="160">
<label class="article-check"><input type="checkbox" id="article-has-abstract">仅有原文摘要</label>
<label class="article-check" hidden id="oa-filter-label">开放获取
<select id="article-access-filter">
<option value="">全部</option><option value="oa">OA（含仓储版）</option>
<option value="bronze">免费全文</option><option value="closed">非 OA</option>
<option value="pending">有线索或待核实</option></select></label>
</form><div class="article-tool-actions">
<button type="button" id="article-titles" aria-pressed="false">只看题名</button>
<button type="button" id="article-expand" aria-pressed="false">展开全部摘要</button>
<button type="button" id="article-clear" hidden>清除筛选</button>
<span id="article-summary" role="status"></span>
</div><p id="article-no-results" class="empty-section" hidden>没有符合当前筛选的文章。请调整关键词或摘要筛选。</p></section>""", "lxml").section
    return tools


def edition_title(issue_path, intro):
    if RECENT_PATH.fullmatch(issue_path):
        return RECENT_TITLE
    if issue_path.startswith("/collect/"):
        return MANUAL_TITLE
    label = intro.get_text(" ", strip=True)
    if "历史补采" in label:
        return "历史补采周报"
    if "样例" in label:
        return SAMPLE_TITLE
    if issue_path == "/preview" or "预览" in label:
        return PREVIEW_TITLE
    return WEEKLY_TITLE


def journal_title(state, key):
    journal = next((entry for entry in catalog.read_catalog(state) if entry.key == key), None)
    if journal is None:
        raise FileNotFoundError(key)
    return catalog.with_chinese_title(journal).title


def page_number(params, key):
    value = params.get(key, ["1"])[0]
    return max(1, int(value)) if re.fullmatch(r"[0-9]{1,6}", value) else 1


def add_pager(doc, parent, page, has_next, address):
    if page == 1 and not has_next:
        return
    nav = doc.new_tag("nav", attrs={"class": "range-switcher", "aria-label": "记录翻页",
                                   "lang": "zh-CN", "translate": "no"})
    for enabled, target, label in ((page > 1, page - 1, "返回上一页"), (has_next, page + 1, "查看更早记录")):
        if enabled:
            link = doc.new_tag("a", href=address(target))
            link.string = label
            nav.append(link)
    parent.append(nav)


def build_rss_snapshot_page(state, journal, return_path, *, history=False, page=1, marks=None, search_return=("", "")):
    title = journal_title(state, journal)
    stamp, rows = None, []
    path = state / store.DB_NAME
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='feed_observations'").fetchone():
                stamp, rows = store.latest_feed_snapshot(db, journal)
                if history:
                    rows = store.feed_history(db, journal)
    doc = BeautifulSoup("""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title></title></head>
<body><main class="journal-main"><header class="issue-head"><h1></h1>
<div class="issue-meta"><p class="issue-period" lang="zh-CN" translate="no">
<span class="edition-label">RSS 订阅快照</span><span class="edition-dates"></span></p></div></header></main></body></html>""",
                         "lxml")
    label = "历次 RSS 订阅记录" if history else "RSS 订阅快照"
    doc.title.string = f"{title} · {label}"
    doc.h1.string = title
    doc.select_one(".edition-label").string = label
    doc.select_one(".edition-dates").string = (
        f"已保存 {len(rows)} 条" if history else "最近读取 " + stamp[:16].replace("T", " ") if stamp else "暂无采集记录"
    )
    doc.main.insert(0, masthead(doc, "/", return_path + "/rss"))
    navigation = doc.new_tag("nav", attrs={"class": "issue-return", "aria-label": "返回分刊",
                                           "lang": "zh-CN", "translate": "no"})
    back = doc.new_tag("a", href=carry_search(return_path, search_return))
    back.string = "← 返回分刊"
    navigation.append(back)
    if search_return[0]:
        issue_path = return_path.rsplit("/journal/", 1)[0]
        back_to_search = doc.new_tag("a", href=journal_search_url(issue_path, *search_return))
        back_to_search.string = "← 返回搜索结果"
        navigation.append(back_to_search)
    doc.main.header.insert_before(navigation)
    rss_path = return_path + "/rss"
    switch = doc.new_tag("nav", attrs={"class": "range-switcher", "aria-label": "RSS 订阅视图",
                                      "lang": "zh-CN", "translate": "no"})
    for key, target, name in ((False, rss_path, "最新订阅快照"),
                              (True, rss_path + "?view=history", "历次订阅记录")):
        link = doc.new_tag("a", href=carry_search(target, search_return))
        link.string = name
        if key == history:
            link["aria-current"] = "page"
        switch.append(link)
    doc.main.append(switch)
    size = 30
    page = min(page, max(1, (len(rows) + size - 1) // size))
    first = (page - 1) * size
    displayed = rows[first:first + size] if history else rows
    cards = BeautifulSoup("".join(papers.card(paper) for paper in displayed), "lxml").select("article")
    section = doc.new_tag("section", id="rss-snapshot")
    section.extend(cards)
    prepare_articles(doc, section, rss_mode="snapshot", marks=marks, journal=journal, name=title)
    note = ("按最近读取顺序列出已保存的订阅条目，包含发表日期待核的记录。" if history else
            "这里显示最近一次读取到的订阅目录，范围由订阅源决定。日期和摘要可随补录更新。")
    section_layout(doc, section, f"订阅条目（{len(displayed)} 条）", note,
                   empty_text="暂无可查看的 RSS 条目。")
    doc.main.append(section)
    if history:
        add_pager(doc, doc.main, page, first + size < len(rows),
                  lambda target: carry_search(f"{rss_path}?view=history&page={target}", search_return))
    apply_editorial_style(doc, marks)
    return str(doc).encode("utf-8")


def build_reading_page(report, issue_path="/", journal=None, *, runs=None, run_notice=None,
                       run_problem=None, follow_run=False, snapshot_run=None, editions=None, query="",
                       search_return=("", ""), marks=None, rolling=False, refresh_token=""):
    raw = report.read_text(encoding="utf-8") if isinstance(report, Path) else report
    doc = BeautifulSoup(raw, "lxml")
    main = doc.main
    header = main.find("header", recursive=False) if main else None
    if header is None or not header.select_one("p > strong"):
        raise ValueError("The source HTML does not match the journal report.")

    doc.html["lang"] = "en"
    period_title = edition_title(issue_path, header.find("p", recursive=False))
    journals = report_journals(doc)
    if snapshot_run and (status := header.select_one("#run-status")):
        verified = sum(int(entry.articles) for entry in journals.values() if entry.articles.isdigit())
        indexed = sum(entry.index_count for entry in journals.values())
        rss = sum(entry.rss_count for entry in journals.values())
        facts = [manual.RUN_LABELS[snapshot_run["status"]], f"已核实 {verified} 篇"]
        if indexed:
            facts.append(f"索引日期待核 {indexed} 条")
        if rss:
            facts.append(f"RSS 候选 {rss} 条")
        status.string = " · ".join(facts)
    if issue_path == "/weekly" and runs is not None:
        order = [entry.key for entry in catalog.read_catalog(runs.state) if entry.active]
        journals = {key: journals[key] for key in dict.fromkeys([*order, *journals]) if key in journals}
    recent_scope = RECENT_PATH.fullmatch(issue_path)
    uses_ranges = issue_path in {"/weekly", "/preview"} or recent_scope
    if uses_ranges and editions is None:
        editions = weekly_editions(runs.state) if runs is not None else (None, None)
    content = []
    bg_line = None
    if uses_ranges:
        ranges = range_switcher(doc, issue_path, journal, editions, query, search_return)
        if recent_scope and journal is None:
            bar = doc.new_tag("div", attrs={"class": "recent-actions"})
            bar.extend([ranges, journal_search_form(doc, issue_path, query)])
            content.append(bar)
            if notice := coverage_notice(doc, journals):
                content.append(notice)
        else:
            content.append(ranges)
        if runs is not None and rolling and (journal is None or refresh_token and journal in journals):
            bg_line = background_line(doc, runs.state, refresh_token, overview=journal is None)
    current_path = journal_path(issue_path, journal) if journal else issue_path
    if snapshot_run and (recent_path := manual_recent_path(snapshot_run)):
        nav = doc.new_tag("nav", attrs={"class": "range-switcher", "aria-label": "采集快照导航",
                                       "lang": "zh-CN", "translate": "no"})
        target = journal_path(recent_path, journal) if journal else f"{recent_path}#journals-title"
        link = doc.new_tag("a", href=target)
        link.string = "查看该时段实时汇总"
        nav.append(link)
        content.append(nav)
    if run_problem is not None:
        content.append(run_problem_notice(doc, run_problem))
    elif run_notice is not None and run_notice["status"] != "complete":
        clean_url = carry_search(current_path, search_return) if journal else (
            journal_search_url(issue_path, query) if query else issue_path + "#journals-title")
        content.append(latest_run_notice(doc, run_notice, follow=follow_run, return_path=clean_url,
                                         report_available=runs is not None and runs.report_path(run_notice["id"]).is_file()))
    if journal is None:
        audit = main.select_one("#audit")
        if query and recent_scope:
            content.append(search_journal_articles(doc, main, journals, issue_path, query, marks))
        if issue_path == "/preview":
            note = doc.new_tag("p", attrs={"class": "edition-message", "lang": "zh-CN", "translate": "no"})
            note.string = "预览采用截至昨天的最近 7 个完整自然日，随文献库更新。"
            content.append(note)
            if notice := coverage_notice(doc, journals):
                content.append(notice)
        elif issue_path == "/weekly" and runs is not None:
            status = weekly.schedule_overview(runs.state, datetime.now(weekly.BEIJING))
            published_period = header.select_one("p > strong").get_text(" ", strip=True)
            if status["missing"] and str(status["missing"][-1]) > published_period[-10:]:
                note = doc.new_tag("p", attrs={"class": "edition-message", "lang": "zh-CN", "translate": "no"})
                note.string = f"截至 {status['missing'][-1]} 的周报尚不可读，当前显示上一次可读的正式周报。"
                content.append(note)
        content.append(journal_index(doc, journals, issue_path))
        if runs is not None:
            content.append(schedule_panel(doc, runs.state))
        if audit is not None:
            content.append(source_panel(doc, audit))
        title = period_title
        main["class"] = ["issue-overview"]
    elif journal not in journals:
        if runs is None or not uses_ranges:
            raise FileNotFoundError(journal)
        title = journal_title(runs.state, journal)
        missing = doc.new_tag("p", attrs={"class": "edition-message", "lang": "zh-CN", "translate": "no"})
        missing.string = ("此刊当前未在监测名录中。" if RECENT_PATH.fullmatch(issue_path) else
                          "本期尚未收录此刊。可切换到近期发文继续查看。")
        content.append(missing)
        main["class"] = ["journal-main"]
    else:
        entry = journals[journal]
        title = entry.title
        section = main.select_one(f"#{journal}")
        if section is None:
            raise ValueError("The journal is missing from the source report.")
        prepare_articles(doc, section, rss_mode=entry.rss_mode, marks=marks, journal=journal, name=title)
        empty = ("当前可用来源没有取得可核验的期内记录。" if entry.coverage and entry.coverage not in {"complete", "empty"}
                 else "本期暂无文章记录。")
        supplements = []
        separate_feed = section.select_one(".rss-entries")
        rss_title, rss_note = "", ""
        if entry.rss_mode == "snapshot":
            suffix = " 待核候选" if journal == "cities" else " 当前订阅快照"
            rss_title = entry.rss_name + suffix
            rss_note = "滚动订阅可能包含较早条目。发表日待核的条目不计入期内篇数。"
        elif entry.rss_mode == "discovery":
            rss_title = entry.rss_name + " 首次发现"
            rss_note = "按工具首次看到条目的日期归档，条目日期由订阅源提供。"
        elif entry.rss_mode == "dated":
            rss_title = entry.rss_name + " · 期内待核"
            rss_note = "按订阅条目日期筛入本时段。期内发文统计采用发表日期。"
        if separate_feed is not None:
            supplements.append(supplement(doc, "rss-records", separate_feed.find_all("article", recursive=False),
                                          rss_title or "RSS 条目", rss_note or "由期刊订阅源发现的条目。",
                                          search_label="RSS 候选"))
            separate_feed.decompose()
        if entry.pending_count:
            pending = pending_container(doc, section, journal)
            if pending.get("id") == "pending":
                prepare_articles(doc, pending, marks=marks, journal=journal, name=title)
            supplements.append(supplement(doc, "pending", pending.select("article"), "发表日期待核",
                                          "这些记录有 DOI 登记日期，在线发表日待核实。",
                                          search_label="发表日期待核"))
            pending.decompose()
        if candidates := indexed_cards(section):
            supplements.insert(0, supplement(
                doc, "index-records", candidates, "索引日期待核",
                f"已取得原文摘要 {entry.index_abstracts}/{entry.index_count}。按索引日期筛入当前时段，发表日待核实。",
                search_label="索引日期待核", opened=entry.articles == "0"))
            if wrapper := section.select_one(".index-entries"):
                wrapper.decompose()
        if section.find("article", recursive=False) or supplements:
            content.append(article_tools(doc))
        section["data-period-articles"] = ""
        section_layout(doc, section, "期内文章", entry.note, empty_text=empty,
                       navigation=journal_switcher(doc, issue_path, journal, journals, search_return))
        section.select_one(".section-heading h2").attrs.update(lang="zh-CN", translate="no")
        if entry.coverage in store.STATUS_LABELS:
            coverage = doc.new_tag("p", attrs={"class": "collection-state", "data-state": entry.coverage,
                                               "lang": "zh-CN", "translate": "no"})
            coverage.string = coverage_label(entry, with_span=True)
            if entry.coverage in {"untried", "unsupported", "failed", "incomplete", "unverified"} and runs is not None:
                configure = doc.new_tag("a", href=source_address(source=journal))
                configure.string = "采集来源"
                coverage.extend([" · ", configure])
            section.select_one(".section-heading").append(coverage)
        if entry.last_range:
            previous = doc.new_tag("p", attrs={"lang": "zh-CN", "translate": "no"})
            previous.string = "上次可用查询 " + entry.last_range
            section.select_one(".section-heading").append(previous)
        for note in coverage_notes(entry):
            gap = doc.new_tag("p", attrs={"lang": "zh-CN", "translate": "no"})
            gap.string = note
            section.select_one(".section-heading").append(gap)
        section_head = section.select_one(".section-heading")
        notes = doc.new_tag("details", attrs={"class": "journal-scope"})
        notes_title = doc.new_tag("summary", lang="zh-CN", translate="no")
        notes_title.string = "日期与采集说明"
        notes.append(notes_title)
        notes.extend(p.extract() for p in section_head.find_all("p", recursive=False))
        section_head.insert(1, notes)
        if entry.rss_available and RECENT_PATH.fullmatch(issue_path):
            source = doc.new_tag("p", lang="zh-CN", translate="no")
            link = doc.new_tag("a", href=carry_search(current_path + "/rss", search_return))
            link.string = "查看最新 RSS 订阅快照"
            source.append(link)
            section.select_one(".section-heading").append(source)
        if supplements:
            panels = doc.new_tag("div", attrs={"class": "article-supplements"})
            panels.extend(supplements)
            section.find("div", class_="article-list", recursive=False).insert(0, panels)
        content.append(section.extract())
        main["class"] = ["journal-main"]

    header.extract()
    main.clear()
    main.append(header)
    issue_header(doc, header, title, issue_path, current_path, period_title,
                 journal if journal in journals else None, search_return)
    if bg_line is not None and bg_line.contents:
        header.select_one(".issue-meta").append(bg_line)
    if journal is None:
        header.h1.attrs.update(lang="zh-CN", translate="no")
        counts = [int(entry.articles) for entry in journals.values() if entry.articles.isdecimal()]
        if counts:
            figure = doc.new_tag("div", attrs={"class": "issue-figure", "lang": "zh-CN", "translate": "no"})
            caption = doc.new_tag("span")
            caption.string = "本期已核实"
            number = doc.new_tag("strong")
            number.string = str(sum(counts))
            unit = doc.new_tag("small")
            unit.string = "篇"
            number.append(unit)
            figure.extend([caption, number])
            header.append(figure)
    main.extend(content)
    heading(doc.title, period_title if journal is None else f"{title} | {period_title}")
    doc.body.append(doc.new_tag("script", src="/assets/journal-reader.js", defer=""))
    apply_editorial_style(doc, marks)
    return str(doc).encode("utf-8")


def weekly_editions(state):
    """Resolve a published issue and a preview independently."""
    folder = state / "reports"
    current = weekly.read_pointer(state)
    published = weekly.latest_formal_report(state)
    preview = folder / current["file"] if current.get("mode") == "preview" else None
    if preview is None:
        preview = max((path for path in folder.glob("preview-*.html")
                       if REPORT_NAME.fullmatch(path.name) and path.is_file()), default=None)
    return published, preview


def edition_status_page(state, issue_path, journal, editions):
    edition = WEEKLY_TITLE if issue_path == "/weekly" else PREVIEW_TITLE
    title = journal_title(state, journal) if journal else edition
    doc = BeautifulSoup("""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title></title></head>
<body><main class="issue-overview"><header class="issue-head"><h1></h1></header></main></body></html>""", "lxml")
    doc.title.string = title
    doc.h1.string = title
    current_path = journal_path(issue_path, journal) if journal else issue_path
    doc.main.insert(0, masthead(doc, "/", current_path))
    if journal:
        doc.main.header.insert_before(issue_return(doc, issue_path))
    doc.main.append(range_switcher(doc, issue_path, journal, editions))
    notice = doc.new_tag("p", attrs={"class": "edition-message"})
    notice.string = "尚未发布正式周报。" if issue_path == "/weekly" else "暂无周报预览。"
    doc.main.append(notice)
    if issue_path == "/weekly":
        doc.main.append(schedule_panel(doc, state))
    apply_editorial_style(doc)
    return str(doc).encode("utf-8")


def archive_report(state, week_end):
    end = date.fromisoformat(week_end)
    if end.weekday() != 5:
        raise FileNotFoundError(week_end)
    path = weekly.archive_path(state, end)
    if not weekly.valid_report(path):
        raise FileNotFoundError(path)
    return path


@lru_cache(maxsize=128)
def archive_summary(path, _fingerprint):
    try:
        doc = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    except (OSError, ValueError):
        return 0, 0, False
    rows = doc.select('section[aria-label="两周统计"] tbody tr')
    articles = 0
    partial = False
    for row in rows:
        cells = row.find_all("td", recursive=False)
        if len(cells) >= 2 and (text := cells[1].get_text(strip=True)).isdigit():
            articles += int(text)
        if row.get("data-coverage-status") in {"partial", "failed", "incomplete"}:
            partial = True
    return articles, len(rows), partial


def build_history_page(state, runs=None, *, manual_page=None):
    reports = []
    published, _ = weekly_editions(state)
    for item in (state / "reports").glob("weekly-*.html"):
        match = REPORT_NAME.fullmatch(item.name)
        if match and weekly.valid_report(item):
            info = item.stat()
            summary = archive_summary(item, (info.st_size, info.st_mtime_ns))
            reports.append((date.fromisoformat(match.group(2)), date.fromisoformat(match.group(1)),
                            item == published, summary))

    doc = BeautifulSoup("""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>往期档案 · 期刊周报</title></head><body><main class="archive-main">
<header class="issue-head"><h1>往期档案</h1></header></main></body></html>""", "lxml")
    doc.main.insert(0, masthead(doc, "/history", "/history"))
    doc.main.append(schedule_panel(doc, state))
    if reports:
        listing = doc.new_tag("ul", attrs={"class": "archive-list", "aria-label": "往期周报"})
        for end, start, latest, (articles, n_journals, has_partial) in sorted(reports, reverse=True):
            row = doc.new_tag("li", id=f"week-{end.isoformat()}")
            anchor = doc.new_tag("a", href=f"/week/{end.isoformat()}")
            year = doc.new_tag("span", attrs={"class": "archive-year"})
            year.string = f"{start.year} 年" + (" · 最新正式周报" if latest else "")
            period = doc.new_tag("span", attrs={"class": "archive-date"})
            start_date = doc.new_tag("time", datetime=start.isoformat())
            end_date = doc.new_tag("time", datetime=end.isoformat())
            start_date.string = f"{start.month} 月 {start.day} 日"
            end_date.string = (f"{end.year} 年 " if start.year != end.year else "") + f"{end.month} 月 {end.day} 日"
            period.append(start_date)
            period.append(" – ")
            period.append(end_date)
            stats_parts = [f"{articles} 篇", f"{n_journals} 本期刊"]
            if has_partial:
                stats_parts.append("部分待补")
            stats = doc.new_tag("span", attrs={"class": "archive-stats"})
            stats.string = " · ".join(stats_parts)
            arrow = doc.new_tag("span", attrs={"class": "row-arrow", "aria-hidden": "true"})
            arrow.string = "→"
            anchor.extend([year, period, stats, arrow])
            row.append(anchor)
            listing.append(row)
        doc.main.append(listing)
    else:
        doc.main.append(empty_state(doc, "正式周报发布后，可以在这里查看更早的期次。",
                                    css="archive-empty", href="/recent/7", link_label="查看近期发文"))
    if runs is not None:
        history = doc.new_tag("details", id="manual-history",
                              attrs={"class": "manual-history", "lang": "zh-CN", "translate": "no"})
        if manual_page is not None:
            history["open"] = ""
        title = doc.new_tag("summary")
        title.string = "手动采集记录"
        history.append(title)
        listing = doc.new_tag("ul")
        page = manual_page or 1
        first = (page - 1) * 10
        finished = (run for run in runs.newest_first() if run["status"] != "running")
        entries = list(islice(finished, first, first + 11))
        for run in entries[:10]:
            item = doc.new_tag("li")
            stamp = run.get("started_at", "")[:16].replace("T", " ")
            label = (f'{stamp} · {"、".join(run["journals"])} · 范围 {run["begin"]} 至 {run["end"]}'
                     f' · {manual.RUN_LABELS[run["status"]]}')
            if run["status"] in {"complete", "partial"} and runs.report_path(run["id"]).is_file():
                link = doc.new_tag("a", href=f'/collect/{run["id"]}')
                link.string = label
                item.append(link)
            else:
                item.string = label
                message = run.get("message")
                if message or run.get("source_errors"):
                    details = doc.new_tag("details")
                    summary = doc.new_tag("summary")
                    summary.string = "查看失败或中断原因"
                    details.append(summary)
                    for text_ in filter(None, (message, *run.get("source_errors", ()))):
                        line = doc.new_tag("p")
                        line.string = text_
                        details.append(line)
                    item.append(details)
            listing.append(item)
        if listing.contents or manual_page is not None:
            if listing.contents:
                history.append(listing)
            else:
                empty = doc.new_tag("p")
                empty.string = "这一页没有手动采集记录。"
                history.append(empty)
            add_pager(doc, history, page, len(entries) > 10,
                      lambda target: f"/history?manual_page={target}#manual-history")
            doc.main.append(history)
    apply_editorial_style(doc)
    return str(doc).encode("utf-8")


CATALOG_NOTICES = {
    "added": "已加入监测名录。",
    "removed": "已移出后续监测，已发布周报仍可查看。",
    "restored": "已恢复监测。",
    "source-saved": "已核对并保存来源，下次采集起生效。",
    "source-removed": "来源已移出后续采集。",
}


def catalog_action(token, action, field, value, label, style="", *, extra_fields=None):
    hidden = "".join(
        f'<input type="hidden" name="{escape(k, quote=True)}" value="{escape(v, quote=True)}">'
        for k, v in (extra_fields or {}).items() if v
    )
    return (
        '<form method="post" action="/journals">'
        f'<input type="hidden" name="token" value="{escape(token, quote=True)}">'
        f'<input type="hidden" name="action" value="{action}">'
        f'<input type="hidden" name="{field}" value="{escape(value, quote=True)}">'
        f'{hidden}<button class="manage-button {style}" type="submit">{label}</button></form>'
    )


def catalog_row(journal, control, status="", *, sortable=False):
    title = escape(journal.title)
    metadata = " · ".join(filter(None, ("ISSN " + " / ".join(journal.issns), journal.publisher,
                                          catalog.LOCAL_SOURCE_LABELS.get(journal.key))))
    feed_link = (f' · <a href="{cnki_rss.feed_url(journal.rss_code)}">知网公开 RSS</a>' if journal.rss_code else "")
    directory = catalog.directory_proof(journal) if journal.directory_source else None
    if directory:
        metadata_link = (f' · <a href="{escape(directory["url"], quote=True)}">'
                         f'{escape(directory["label"])}</a>')
    else:
        metadata_link = ""
    key = f' data-watch-key="{escape(journal.key, quote=True)}"' if sortable else ""
    last_run = f'<div class="watch-last-run">{status}</div>' if sortable else ""
    move = ""
    if sortable:
        label = escape(journal.title, quote=True)
        move = (f'<div class="watch-order-controls" hidden>'
                f'<span class="watch-order-handle" draggable="true" title="拖动排序" aria-hidden="true">⋮⋮</span>'
                f'<input class="watch-order-position" type="text" inputmode="numeric" autocomplete="off" '
                f'aria-label="{label} 的排序位置" aria-describedby="watch-order-help">'
                f'<button type="button" data-offset="-1" aria-label="上移 {label}" title="上移">↑</button>'
                f'<button type="button" data-offset="1" aria-label="下移 {label}" title="下移">↓</button></div>')
    return (
        f'<li class="manage-row"{key}><div><h3 translate="no"><span>{title}</span></h3>'
        f'<p class="manage-meta" translate="no">{escape(metadata)}{feed_link}{metadata_link}</p></div>{last_run}{control}{move}</li>'
    )


def order_editor(journals, token):
    if len(journals) < 2:
        return ""
    keys = tuple(journal.key for journal in journals)
    return f"""<form id="watch-order-form" method="post" action="/journals" hidden>
<input type="hidden" name="token" value="{escape(token, quote=True)}">
<input type="hidden" name="action" value="save-order">
<input type="hidden" name="revision" value="{catalog.order_revision(keys)}">
<input type="hidden" name="order" value="{','.join(keys)}">
<p class="manage-meta" id="watch-order-help">输入目标位置（1–{len(keys)}）并按回车。也可使用箭头或拖动。</p>
<div class="watch-order-actions">
<button class="manage-button" type="submit" disabled>保存顺序</button>
<button type="button" class="manage-button manage-secondary" id="watch-order-cancel">取消</button>
</div><p class="manage-meta" id="watch-order-feedback" role="status"></p></form>"""


def collection_form(journals, token, selected, days, error):
    unavailable = selected not in (None, "all") and all(journal.key != selected for journal in journals)
    if unavailable:
        error = "该刊当前未在监测中。请重新选择采集对象。" if selected else "请选择采集对象。"
    warning = " data-collection-unavailable" if unavailable else ""
    feedback = f'<p class="manage-feedback manage-error" role="alert"{warning}>{escape(error)}</p>' if error else ""
    opened = " open" if selected or error else ""
    heading = f'<details id="collect-now" class="manage-tool"{opened}><summary>立即采集</summary>'
    if not journals:
        return heading + '<p class="manage-meta">添加期刊后即可发起采集。</p>' + feedback + '</details>'
    options = ['<option value="all">全部监测期刊</option>']
    if unavailable:
        options.insert(0, '<option value="" selected>请选择采集对象</option>')
    target = "全部监测期刊"
    for journal in journals:
        chosen = " selected" if selected == journal.key else ""
        if chosen:
            target = journal.title
        options.append(f'<option value="{escape(journal.key, quote=True)}"{chosen}>{escape(journal.title)}</option>')
    extended = " selected" if days == "21" else ""
    submit = "请选择采集对象" if unavailable else f'采集 {target} · 最近 {21 if extended else 7} 天'
    disabled = " disabled" if unavailable else ""
    return heading + f"""<form method="post" action="/journals#collect-now" class="collect-form">
<input type="hidden" name="token" value="{escape(token, quote=True)}">
<input type="hidden" name="action" value="collect">
<div><label for="collect-journal">期刊</label>
<select id="collect-journal" name="journal" required>{"".join(options)}</select></div>
<div><label for="collect-days">日期范围</label><select id="collect-days" name="days">
<option value="7">最近 1 周（7 天）</option><option value="21"{extended}>最近 3 周（21 天）</option></select></div>
<button type="submit" class="manage-button"{disabled}>{escape(submit)}</button></form>
<p class="manage-meta">按北京时间计算，含今天。结果会更新到近期发文。</p>{feedback}</details>"""


def source_address(**values):
    return "/journals?" + urlencode(values) + "#journal-sources"


def source_status(health):
    status = health["status"]
    text = store.STATUS_LABELS[status]
    if health["span"]:
        start, end = health["span"]
        text += f" · 查询 {start} 至 {end}"
    if health["last_success"]:
        text += " · 上次成功 " + health["last_success"][:16].replace("T", " ")
    return f'<p class="manage-meta collection-state" data-state="{status}">{escape(text)}</p>'


def article_queue_panel(state, journal):
    path = state / store.DB_NAME
    if not path.is_file():
        return ""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='abstract_jobs'").fetchone():
            return ""
        status = abstract_queue.summary(db, journal)
    number = [f"缺原文摘要 {status['abstract']} 篇", f"日期待核 {status['dates']} 篇",
              f"作者待补 {status['authors']} 篇"]
    if status["next_due"]:
        due = datetime.fromisoformat(status["next_due"]).astimezone(weekly.BEIJING)
        number.append(f"最早可补查 {due:%m-%d %H:%M}" if due > datetime.now(weekly.BEIJING) else "已进入待补查队列")
    if status["last_check"]:
        last = datetime.fromisoformat(status["last_check"]).astimezone(weekly.BEIJING)
        number.append(f"最近补查 {last:%m-%d %H:%M}")
    return f'<p class="manage-meta">{" · ".join(number)}</p>'


def source_form(token, journal, health, values, tested, error, *, opened, queue_panel=""):
    status = rows = ""
    if journal and health:
        status = source_status(health)
        configured = {config.key: config for config in journal.web_sources}
        for name, item in health["sources"].items():
            tail = name.split(".", 1)[1]
            config = configured.get(tail)
            label = escape(item["label"])
            description = "尚未采集"
            if item.get("checked_at"):
                description = (item["error"] if item["error"] else
                               f'返回 {item["count"]} 条 · {"时间窗口" if item["coverage"] == "window" else "滚动订阅或单期"}')
                description += f' · {item["begin"]} 至 {item["end"]}'
            if item.get("last_success"):
                description += " · 上次成功 " + item["last_success"][:16].replace("T", " ")
            if item.get("retry_at"):
                retry = datetime.fromisoformat(item["retry_at"]).astimezone(weekly.BEIJING)
                description += f" · 暂缓至 {retry:%m-%d %H:%M}"
            href = f'<a href="{escape(config.url, quote=True)}">{label}</a>' if config else label
            remove = ""
            if config:
                remove = catalog_action(token, "remove-source", "binding",
                                        journal.key + "/" + config.key, "移除", "manage-secondary")
            rows += f'<li><div><strong>{href}</strong><p class="manage-meta">{escape(description)}</p></div>{remove}</li>'
        status += queue_panel
        if rows:
            status += f'<ul class="source-list" role="list">{rows}</ul>'
        if health["failed"]:
            status += catalog_action(token, "retry-source", "key", journal.key, "重试失败来源", "manage-secondary")
    preview = ""
    if tested:
        sample, _, check = tested
        records = sorted(check.records.values(), key=lambda row: row.date or row.rss_date, reverse=True)
        sample_rows = ""
        for row in records[:3]:
            label = ("可取得原文摘要" if papers.abstract_rank(row) >= 3 else
                     "仅有来源简介" if row.abstract else "样本暂无摘要")
            date_label = row.date or ("RSS " + row.rss_date if row.rss_date else "日期未提供")
            item = " · ".join((row.authors or "作者未提供", date_label, label))
            sample_rows += f'<li><strong>{escape(row.title)}</strong><p class="manage-meta">{escape(item)}</p></li>'
        identity = f'{sample.title} · ISSN {" / ".join(sample.issns)} · {check.identity} · 样本 {len(records)} 条'
        preview = (f'<div class="source-preview" id="source-preview" role="status"><p>{escape(identity)}</p>'
                   f'<ul role="list">{sample_rows}</ul></div>')
    feedback = f'<p class="manage-feedback manage-error" role="alert">{escape(error)}</p>' if error else ""
    options = "".join(f'<option value="{key}"{" selected" if values.get("kind") == key else ""}>{label}</option>'
                      for key, label in web.SOURCE_TYPES.items())
    issn = escape(values.get("issn", "")[:40], quote=True)
    title = escape(values.get("title", "")[:160], quote=True)
    url = escape(values.get("url", "")[:1500], quote=True)
    save = ('<button class="manage-button" type="submit" name="action" value="save-source">保存来源</button>'
            if tested else "")
    opened_attribute = " open" if opened else ""
    return f"""<details id="journal-sources" class="manage-inactive source-config"{opened_attribute}>
<summary>配置采集来源</summary>
<div id="add-rss">
{status}
<p class="manage-meta">可填期刊官网、卷期页或 RSS。先核对样本，再将来源加入采集。</p>
<form class="collect-form" method="post" action="/journals#journal-sources">
<input type="hidden" name="token" value="{escape(token, quote=True)}">
<label for="source-issn">ISSN</label>
<input id="source-issn" name="issn" value="{issn}" placeholder="例如 1000-0585" maxlength="40" required>
<label for="source-title">期刊全称（名录中没有时填写）</label>
<input id="source-title" name="title" value="{title}" maxlength="160">
<label for="source-kind">来源类型</label>
<select id="source-kind" name="kind">{options}</select>
<label for="source-url">来源链接</label>
<input id="source-url" name="url" type="url" value="{url}" placeholder="https://" maxlength="1500" required>
<div class="source-actions"><button class="manage-button manage-secondary" type="submit" name="action"
value="test-source">测试来源</button>{save}</div>
</form>{feedback}{preview}</div></details>"""


def watch_status_html(current):
    indicator = journal_indicator(current["status"], last_success=current["last_success"],
                                  verified_span=current["verified_span"], scope="上次采集")
    failed = len(current.get("failed") or ())
    if failed:
        label = f"{failed} 源失败"
    elif current["last_success"]:
        try:
            stamp = datetime.fromisoformat(current["last_success"]).astimezone(weekly.BEIJING)
            label = stamp.strftime("%m-%d %H:%M")
        except ValueError:
            label = current["last_success"][5:16].replace("T", " ")
    else:
        label = store.STATUS_LABELS.get(current["status"], "尚未采集")
    return f'<span class="watch-status-wrap">{indicator}<span class="watch-status-text">{escape(label)}</span></span>'


def build_catalog_page(state, token, *, query="", saved="", error="", rss_issn="",
                       selected=None, days="7", collect_error="", source_key="", source_values=None,
                       source_test=None, source_error="", order_error=""):
    journals = catalog.read_catalog(state)
    health = weekly.catalog_health(state, journals)
    source_journal = next((journal for journal in journals if journal.key == source_key), None)
    if source_journal is None and source_values:
        source_journal = next((journal for journal in journals if source_values.get("issn") in journal.issns), None)
    values = source_values or ({"issn": source_journal.issns[0], "title": source_journal.title} if source_journal
                               else {"issn": rss_issn, "kind": "rss"} if rss_issn else {})
    source_panel_html = source_form(token, source_journal, health.get(source_journal.key) if source_journal else None,
                                    values, source_test, source_error,
                                    opened=bool(source_key or rss_issn or source_values or source_test or source_error),
                                    queue_panel=article_queue_panel(state, source_journal.key) if source_journal else "")
    active_rows, inactive_rows, active_journals = [], [], []
    for entry in journals:
        journal = catalog.with_chinese_title(entry)
        if journal.active:
            active_journals.append(journal)
            control = catalog_action(token, "remove", "key", journal.key, "移出监测", "manage-secondary")
            shortcut = f'<a href="/journals?journal={escape(journal.key, quote=True)}#collect-now">采集此刊…</a>'
            settings = f'<a href="{escape(source_address(source=journal.key), quote=True)}">采集来源</a>'
            current = health[journal.key]
            active_rows.append(catalog_row(journal, f'<div class="manage-actions">{shortcut}{settings}{control}</div>',
                                           watch_status_html(current), sortable=True))
        else:
            control = catalog_action(token, "restore", "key", journal.key, "恢复监测", "manage-secondary")
            inactive_rows.append(catalog_row(journal, control))

    results = ""
    if query:
        matches = []
        try:
            matches = catalog.search_journals(query, journals)
        except catalog.UnknownCNKILinkError as exc:
            error = str(exc)
            source_panel_html = source_form(
                token, None, None,
                {"title": exc.title, "kind": "rss", "url": exc.url},
                None, "", opened=True,
            )
        except catalog.CatalogError as exc:
            error = str(exc)
        except (OSError, ValueError, KeyError, TypeError, HTTPException):
            error = "期刊索引查询暂时失败，请稍后重试。"

        rows = []
        for candidate in matches:
            journal = catalog.find_issns(journals, candidate.issns)
            source_link = source_address(source=journal.key) if journal else source_address(issn=candidate.issns[0])
            configure = f'<a href="{escape(source_link, quote=True)}">配置采集来源</a>'
            if journal and journal.active:
                control = f'<div class="manage-actions"><span class="manage-meta">已在监测</span>{configure}</div>'
            elif journal and not (candidate.rss_code and journal.rss_code != candidate.rss_code):
                control = catalog_action(token, "restore", "key", journal.key, "恢复监测")
            elif candidate.availability in {"lookup", "unverified"}:
                caption = "国内目录已收录" if candidate.availability == "lookup" else "索引暂时无法核验"
                control = f'<div class="manage-actions"><span class="manage-meta">{caption}</span>{configure}</div>'
            elif candidate.availability == "unavailable":
                control = f'<div class="manage-actions"><span class="manage-meta">尚无可用来源</span>{configure}</div>'
            else:
                issn = (catalog.normalize_issn(query) if catalog.ISSN_FORMAT.fullmatch(catalog.issn_text(query))
                        else candidate.issns[0])
                add_button = catalog_action(
                    token, "add", "issn", issn, "加入监测",
                    extra_fields={"rss_code": candidate.rss_code} if candidate.rss_code else None,
                )
                caption = "知网 RSS 订阅" if candidate.rss_code else (
                    "官网采集" if candidate.key in catalog.LOCAL_SOURCE_LABELS else "已匹配索引期刊记录"
                )
                control = f'<div class="manage-actions">{add_button}<span class="manage-meta">{caption}</span>{configure}</div>'
            rows.append(catalog_row(candidate, control))
        if rows:
            result_body = f'<ul class="manage-list" role="list">{"".join(rows)}</ul>'
        elif error:
            result_body = ""
        else:
            result_body = '<p class="manage-meta">未找到匹配的期刊。可以试试刊名全称或 ISSN。</p>'
        results = f'<section class="manage-results"><h3>搜索结果</h3>{result_body}</section>'

    notice = CATALOG_NOTICES.get(saved)
    feedback = (f'<p class="manage-feedback manage-error" role="alert">{escape(error)}</p>' if error else
                f'<p class="manage-feedback" role="status">{notice}</p>' if notice else "")
    active_list = ('<div class="watchlist-labels" aria-hidden="true"><span>期刊</span><span>上次采集</span></div>'
                   f'<ul class="manage-list" id="journal-watchlist" role="list">{"".join(active_rows)}</ul>' if active_rows
                   else '<p class="manage-meta">目前没有监测中的期刊。</p>')
    sorting = order_editor(active_journals, token)
    sort_button = ('<button type="button" id="watch-order-toggle" class="manage-button manage-secondary" '
                   'aria-controls="watch-order-form" aria-expanded="false" hidden>调整顺序</button>' if sorting else "")
    order_notice = (f'<p class="manage-feedback manage-error" role="alert">{escape(order_error)}</p>' if order_error else
                    '<p id="watch-order-notice" class="manage-feedback" role="status">期刊顺序已保存。</p>'
                    if saved == "order-saved" else "")
    inactive = (f'<details class="manage-inactive"><summary>已移出监测（{len(inactive_rows)}）</summary>'
                f'<ul class="manage-list" role="list">{"".join(inactive_rows)}</ul></details>' if inactive_rows else "")
    search_open = " open" if query else ""
    doc = BeautifulSoup(f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>管理期刊 · 期刊周报</title></head><body><main class="manage-main">
<header class="issue-head"><h1>管理期刊</h1></header>
<section id="watch-ordering" aria-labelledby="active-journals-title" data-order-error="{str(bool(order_error)).lower()}">
<div class="watchlist-heading"><h2 id="active-journals-title">监测中（{len(active_rows)}）</h2>{sort_button}</div>
{feedback if not query else ""}
<div class="manage-tools">
<details id="add-journal" class="manage-tool"{search_open}>
<summary>添加期刊</summary>
<form method="get" action="/journals#add-journal" class="manage-search-form">
<label for="journal-query">期刊名、ISSN 或知网期刊链接</label>
<div><input type="search" id="journal-query" name="q" value="{escape(query[:160], quote=True)}"
placeholder="例如 中国工业经济、1006-480X 或知网链接" maxlength="160" required>
<button class="manage-button" type="submit">搜索</button></div>
</form>
<p class="manage-meta">可按中文刊名、英文刊名、ISSN 搜索，或直接粘贴知网期刊链接自动识别。</p>
{feedback if query else ""}{results}</details>
{collection_form(active_journals, token, selected, days, collect_error)}
</div>
{source_panel_html}
{order_notice}{sorting}{active_list}{inactive}
</section>
</main></body></html>""", "lxml")
    doc.main.insert(0, masthead(doc, "/journals", "/journals"))
    if active_journals:
        doc.body.append(doc.new_tag("script", src="/assets/journal-reader.js", defer=""))
    apply_editorial_style(doc)
    return str(doc).encode("utf-8")


def reading_list_url(view="saved", journal="", page=1, *, query="", download=False):
    params = {}
    if view == "hidden" and not download:
        params["view"] = view
    if journal:
        params["journal"] = journal
    if query:
        params["q"] = query
    if page > 1 and not download:
        params["page"] = page
    path = "/reading-list.csv" if download else "/reading-list"
    return path + ("?" + urlencode(params) if params else "")


def reading_list_csv(marks, journal, query=""):
    _, records, _, _, _ = marks.shelf("saved", 1, size=None, journal_filter=journal, terms=search_terms(query))
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("题名", "作者", "期刊", "DOI", "文章链接", "日期依据"))
    for record in records:
        key = record["key"]
        cells = (record["title"], record["authors"], record["name"], key if web.DOI.fullmatch(key) else "",
                 record["url"], record["basis"])
        writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in cells)
    return output.getvalue().encode("utf-8-sig")


def build_reading_list(marks, view, requested_page, journal="", query=""):
    counts, records, page, more, journals = marks.shelf(view, requested_page, journal_filter=journal,
                                                        terms=search_terms(query))
    doc = BeautifulSoup("""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>待精读 · 期刊周报</title></head>
<body><main class="reading-main"><header class="issue-head"><h1 lang="zh-CN" translate="no">阅读清单</h1>
</header></main></body></html>""", "lxml")
    doc.main["data-reading-view"] = view
    doc.main.insert(0, masthead(doc, "/reading-list", "/reading-list"))
    nav = doc.new_tag("nav", attrs={"class": "range-switcher", "aria-label": "阅读清单分组",
                                    "lang": "zh-CN", "translate": "no"})
    for key, title in (("saved", "待精读"), ("hidden", "已隐藏")):
        link = doc.new_tag("a", href=reading_list_url(key, journal, query=query))
        link.string = f"{title}（{counts[key]}）"
        if key == view:
            link["aria-current"] = "page"
        nav.append(link)
    doc.main.append(nav)
    if journals or journal or query:
        toolbar = doc.new_tag("div", attrs={"class": "reading-list-tools", "lang": "zh-CN", "translate": "no"})
        form = doc.new_tag("form", action="/reading-list", method="get")
        if view == "hidden":
            form.append(doc.new_tag("input", type="hidden", attrs={"name": "view", "value": view}))
        label = doc.new_tag("label", attrs={"for": "reading-journal-filter"})
        label.string = "按期刊筛选"
        select = doc.new_tag("select", id="reading-journal-filter", attrs={"name": "journal"})
        if journal and journal not in journals:
            journals[journal] = journal
        for key, name in [("", "全部期刊"), *sorted(journals.items(), key=lambda item: item[1].casefold())]:
            option = doc.new_tag("option", value=key)
            option.string = name
            if key == journal:
                option["selected"] = ""
            select.append(option)
        search_box = doc.new_tag("input", type="search", id="reading-search", attrs={
            "name": "q", "value": query, "placeholder": "搜索题名、作者或 DOI", "maxlength": "160",
            "autocomplete": "off", "aria-label": "搜索阅读清单",
        })
        button = doc.new_tag("button", type="submit", attrs={"class": "manage-button manage-secondary"})
        button.string = "搜索"
        form.extend([label, select, search_box, button])
        toolbar.append(form)
        if query:
            clear = doc.new_tag("a", href=reading_list_url(view, journal))
            clear.string = "清除关键词"
            toolbar.append(clear)
        if view == "saved" and counts["saved"]:
            export = doc.new_tag("a", href=reading_list_url(journal=journal, query=query, download=True))
            export.string = "导出匹配结果 CSV" if query else "导出待精读 CSV"
            toolbar.append(export)
        doc.main.append(toolbar)
    if not records:
        if query and counts[view]:
            doc.main.append(empty_state(doc, "此清单中没有匹配当前关键词的文章。"))
        elif journal:
            doc.main.append(empty_state(doc, "所选期刊在此清单中暂无文章。"))
        elif view == "saved":
            doc.main.append(empty_state(doc, "在文章旁点击“待精读”，就能在这里继续阅读。",
                                        href="/recent/7", link_label="浏览近期发文"))
        else:
            doc.main.append(empty_state(doc, "还没有隐藏的文章。"))
    listing = doc.new_tag("div", attrs={"class": "article-list"})
    for record in records:
        card = doc.new_tag("article")
        is_chinese = bool(catalog.HAN.search(record["title"]))
        heading_ = doc.new_tag("h3")
        if record["url"]:
            link = doc.new_tag("a", href=record["url"])
            link.string = record["title"]
            if is_chinese:
                link["lang"] = "zh-CN"
                link["translate"] = "no"
            heading_.append(link)
        else:
            heading_.string = record["title"]
            if is_chinese:
                heading_["lang"] = "zh-CN"
                heading_["translate"] = "no"
        card.append(heading_)
        if badge := article_access_badge(doc, record, marks):
            card.append(badge)
        for css, value in (("authors", record["authors"]), ("metadata", " · ".join(filter(None, (record["name"], record["basis"]))))):
            if value:
                line = doc.new_tag("p", attrs={"class": css, "translate": "no"})
                line.string = value
                card.append(line)
        if record["abstract"]:
            details = doc.new_tag("details", attrs={"class": "article-abstract"})
            summary = doc.new_tag("summary", lang="zh-CN", translate="no")
            summary.string = record["abstract_label"] or "摘要"
            paragraph = doc.new_tag("p", attrs={"class": "abstract"})
            paragraph.string = record["abstract"]
            if is_chinese or (catalog.HAN.search(record["abstract"]) and not access.english(record["title"], record.get("language", ""))):
                details["lang"] = "zh-CN"
                details["translate"] = "no"
            details.extend([summary, paragraph])
            card.append(details)
        marks.decorate(card, {k: v for k, v in record.items() if k not in {"abstract", "abstract_label"}})
        listing.append(card)
    doc.main.append(listing)
    add_pager(doc, doc.main, page, more, lambda n: reading_list_url(view, journal, n, query=query))
    apply_editorial_style(doc, marks)
    return str(doc).encode("utf-8")


def parse_query(query_string, *, keep_blank_values=False):
    return parse_qs(query_string, keep_blank_values=keep_blank_values, max_num_fields=32)


class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def serve(report, port, state=DEFAULT_STATE_DIR, *, marks_path=None, auto_refresh=True):
    expected_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    token = secrets.token_urlsafe(32)
    marks_path = marks_path or state / reading.DB_NAME
    runs = manual.ManualRuns(state)
    background = refresh.ReaderRefresh(state, runs) if auto_refresh and report is None else None

    class ReportHandler(BaseHTTPRequestHandler):
        def log_message(self, format_string, *args):
            pass

        def send_page(self, body_expected):
            if self.path == "/health":
                if self.headers.get("Host", "").lower() not in expected_hosts:
                    self.send_error(400)
                    return
                self.send_response(204)
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Journal-Digest", "chrome-reading")
                self.end_headers()
                return
            manual_status = MANUAL_STATUS_PATH.fullmatch(self.path)
            if manual_status or self.path == "/background-refresh":
                if self.headers.get("Host", "").lower() not in expected_hosts:
                    self.send_error(400)
                elif manual_status:
                    self.send_manual_status(manual_status["id"], body_expected)
                elif background is None:
                    self.send_error(404)
                else:
                    self.send_progress(body_expected=body_expected)
                return
            with reading.ReadingMarks(state, marks_path, token) as marks:
                self.render_page(body_expected, marks)

        def send_progress(self, *, body_expected=True):
            progress = background.status()
            progress["daily"] = daily_caption(weekly.daily_status(state, datetime.now(weekly.BEIJING)))
            self.send_json(progress, body_expected)

        def send_manual_status(self, run_id, body_expected):
            try:
                run = runs.get(run_id)
            except FileNotFoundError:
                self.send_error(404)
                return
            except (OSError, ValueError):
                self.send_error(503)
                return
            data = {"status": run["status"]}
            if run["status"] != "running":
                doc = BeautifulSoup("", "lxml")
                data["notice"] = str(latest_run_notice(doc, run, follow=False, load_results=True,
                                                      report_available=runs.report_path(run_id).is_file()))
            self.send_json(data, body_expected)

        def send_json(self, data, body_expected):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body_expected:
                self.wfile.write(body)

        def render_page(self, body_expected, marks):
            if self.headers.get("Host", "").lower() not in expected_hosts:
                self.send_error(400)
                return
            if self.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            request_path, _, query_string = self.path.partition("?")
            path = request_path.rstrip("/") or "/"
            issue_route = ISSUE_PATH.fullmatch(path)
            manual_route = MANUAL_PATH.fullmatch(path)
            scoped_route = RECENT_PATH.fullmatch(path)
            rss_route = RECENT_PATH.fullmatch(path.removesuffix("/rss")) if path.endswith("/rss") else None
            edition_route = EDITION_PATH.fullmatch(path)
            management = path == "/journals"
            try:
                if path in READER_ASSETS:
                    asset_path, content_type = READER_ASSETS[path]
                    body = asset_path.read_bytes().removeprefix(b"\xef\xbb\xbf")
                    self.send_response(200)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    cache_control = ("public, max-age=31536000, immutable"
                                     if path.endswith(".css") and query_string.startswith("v=") else "no-store")
                    self.send_header("Cache-Control", cache_control)
                    self.end_headers()
                    if body_expected:
                        self.wfile.write(body)
                    return
                elif path in {"/reading-list", "/reading-list.csv"}:
                    try:
                        params = parse_query(query_string)
                    except ValueError:
                        self.send_error(400)
                        return
                    journal_filter = params.get("journal", [""])[0]
                    query = " ".join(params.get("q", [""])[0][:160].split())
                    if journal_filter and not re.fullmatch(catalog.JOURNAL_KEY, journal_filter):
                        self.send_error(400)
                        return
                    if path == "/reading-list.csv":
                        exported = reading_list_csv(marks, journal_filter, query)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/csv; charset=utf-8")
                        self.send_header("Content-Disposition", 'attachment; filename="reading-list.csv"')
                        self.send_header("Content-Length", str(len(exported)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        if body_expected:
                            self.wfile.write(exported)
                        return
                    view = "hidden" if params.get("view") == ["hidden"] else "saved"
                    body = build_reading_list(marks, view, page_number(params, "page"), journal_filter, query)
                elif path == "/journals":
                    try:
                        params = parse_query(query_string, keep_blank_values=True)
                    except ValueError:
                        self.send_error(400)
                        return
                    source_issn = params.get("issn", [""])[0]
                    body = build_catalog_page(state, token, query=params.get("q", [""])[0],
                                              saved=params.get("saved", [""])[0], rss_issn=params.get("rss", [""])[0],
                                              selected=params.get("journal", [None])[0],
                                              source_key=params.get("source", [""])[0],
                                              source_values={"issn": source_issn} if source_issn else None)
                elif path == "/collect":
                    try:
                        params = parse_query(query_string, keep_blank_values=True)
                    except ValueError:
                        self.send_error(400)
                        return
                    key = params.get("journal", ["all"])[0]
                    self.redirect(f'/journals?{urlencode({"journal": key})}#collect-now')
                    return
                elif manual_route:
                    run_id, journal = manual_route.groups()
                    run = runs.get(run_id)
                    if run["status"] in {"complete", "partial"}:
                        body = build_reading_page(runs.report_path(run_id), f"/collect/{run_id}", journal,
                                                  snapshot_run=run, marks=marks)
                    elif journal:
                        raise FileNotFoundError(journal)
                    else:
                        self.redirect(run_location(run))
                        return
                elif path == "/history":
                    try:
                        params = parse_query(query_string)
                    except ValueError:
                        self.send_error(400)
                        return
                    manual_page = page_number(params, "manual_page") if "manual_page" in params else None
                    body = build_history_page(state, runs, manual_page=manual_page)
                elif rss_route and rss_route["journal"]:
                    cutoff = rss_route["end"]
                    if cutoff and (not papers.calendar_date(cutoff) or cutoff > datetime.now(weekly.BEIJING).date().isoformat()):
                        raise FileNotFoundError(path)
                    try:
                        params = parse_query(query_string)
                    except ValueError:
                        self.send_error(400)
                        return
                    body = build_rss_snapshot_page(state, rss_route["journal"], path.removesuffix("/rss"),
                                                  history=params.get("view") == ["history"],
                                                  page=page_number(params, "page"), marks=marks,
                                                  search_return=search_context(params, rss_route["journal"]))
                elif edition_route:
                    edition, journal = edition_route.groups()
                    editions = weekly_editions(state)
                    source_report = editions[0]
                    if edition == "/preview":
                        end = datetime.now(weekly.BEIJING).date() - timedelta(days=1)
                        source_report, _ = weekly.render_recent(state, end, 7)
                    body = (build_reading_page(source_report, edition, journal, runs=runs, editions=editions, marks=marks)
                            if source_report else edition_status_page(state, edition, journal, editions))
                elif scoped_route or (report is None and (path == "/" or issue_route and issue_route["end"] is None)):
                    today = datetime.now(weekly.BEIJING).date()
                    days = int(scoped_route["days"]) if scoped_route else 7
                    requested_end = scoped_route["end"] if scoped_route else None
                    try:
                        end = date.fromisoformat(requested_end) if requested_end else today
                    except ValueError:
                        self.send_error(404)
                        return
                    if end > today:
                        self.send_error(404)
                        return
                    route = scoped_route or issue_route
                    journal = route["journal"] if route else None
                    issue_path = f"/recent/{days}" + (f"/{requested_end}" if requested_end else "")
                    recent, (begin, finish) = weekly.render_recent(state, end, days)
                    try:
                        params = parse_query(query_string, keep_blank_values=True)
                    except ValueError:
                        self.send_error(400)
                        return
                    requested = params.get("run", [None])[0]
                    query = " ".join(params.get("q", [""])[0][:160].split()) if journal is None else ""
                    return_context = search_context(params, journal) if journal else ("", "")
                    notice, problem = (run_for_window(runs, begin, finish, requested)
                                       if requested is not None else (None, None))
                    if notice is not None and notice["status"] == "complete" and not query and not return_context[0]:
                        if journal:
                            retained = {key: params[key][0] for key in ("article_q", "oa", "full_abstract", "titles")
                                        if params.get(key, [""])[0]}
                            target = journal_path(issue_path, journal)
                            self.redirect(target + ("?" + urlencode(retained) if retained else ""))
                        else:
                            self.redirect(issue_path + "#journals-title")
                        return
                    body = build_reading_page(recent, issue_path, journal, runs=runs, run_notice=notice,
                                              run_problem=problem, follow_run=notice is not None,
                                              query=query, search_return=return_context, marks=marks,
                                              rolling=requested_end is None,
                                              refresh_token=token if background and requested_end is None else "")
                elif path == "/" or issue_route:
                    end, journal = issue_route.groups() if issue_route else (None, None)
                    issue_path = "/" if end is None else f"/week/{end}"
                    if end is None:
                        source_report = report
                    else:
                        try:
                            source_report = archive_report(state, end)
                        except ValueError:
                            self.send_error(404)
                            return
                    body = build_reading_page(source_report, issue_path, journal, marks=marks)
                else:
                    self.send_error(404)
                    return
            except FileNotFoundError:
                self.send_error(404)
                return
            except (OSError, sqlite3.Error, ValueError, KeyError):
                self.send_error(503, "Journal report not available")
                return
            self.send_html(body, body_expected, management=management)

        def send_html(self, body, body_expected=True, *, management=False, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Language", "zh-CN" if management else "en")
            if management:
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Journal-Digest", "chrome-reading")
            self.end_headers()
            if body_expected:
                self.wfile.write(body)

        def do_GET(self):
            self.send_page(True)

        def do_HEAD(self):
            self.send_page(False)

        def do_POST(self):
            host = self.headers.get("Host", "").lower()
            if host not in expected_hosts:
                self.send_error(400)
                return
            if self.path not in {"/journals", "/reading-mark", "/background-refresh"}:
                self.send_error(404)
                return
            origin = self.headers.get("Origin")
            if (origin is not None and origin != f"http://{host}") or self.headers.get("Sec-Fetch-Site") == "cross-site":
                self.send_error(403)
                return
            if self.headers.get_content_type() != "application/x-www-form-urlencoded":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                limit = 3_000_000 if self.path == "/reading-mark" else 65536
                if not 0 < length <= limit:
                    raise ValueError("Invalid form size.")
                form = parse_qs(self.rfile.read(length).decode("utf-8"), max_num_fields=8,
                                 keep_blank_values=self.path == "/reading-mark")
            except ValueError:
                self.send_error(400)
                return
            if not secrets.compare_digest(form.get("token", [""])[0].encode(), token.encode()):
                self.send_error(403)
                return
            if self.path == "/background-refresh":
                if background is None:
                    self.send_error(404)
                else:
                    background.start()
                    self.send_progress()
                return
            if self.path == "/reading-mark":
                try:
                    with reading.ReadingMarks(state, marks_path, token) as marks:
                        marks.change(json.loads(form["record"][0]), form["previous"][0], form["status"][0])
                except (ValueError, KeyError):
                    self.send_error(400, "Invalid reading mark")
                except reading.MarkConflict:
                    self.send_error(409, "Reading mark has changed")
                except (OSError, sqlite3.Error):
                    self.send_error(503, "Reading marks unavailable")
                else:
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                return
            action = form.get("action", [""])[0]
            if action == "save-order":
                try:
                    catalog.save_watchlist_order(state, form.get("order", [""])[0].split(","),
                                                 form.get("revision", [""])[0])
                except catalog.CatalogError as exc:
                    body = build_catalog_page(state, token, order_error=str(exc))
                    self.send_html(body, management=True, status=400)
                except (OSError, sqlite3.Error, ValueError):
                    self.send_error(503, "Journal order unavailable")
                else:
                    self.redirect("/journals?saved=order-saved#watch-ordering")
                return
            if length > 16384:
                self.send_error(400)
                return
            if action in {"collect", "retry-source"}:
                key = form.get("journal" if action == "collect" else "key", [""])[0]
                days = form.get("days", [""])[0]
                try:
                    if action == "collect":
                        run_id = runs.start(key, days)
                    else:
                        run_id = runs.retry(key)
                except catalog.CatalogError as exc:
                    if action == "collect":
                        body = build_catalog_page(state, token, selected=key, days=days, collect_error=str(exc))
                    else:
                        body = build_catalog_page(state, token, source_key=key, source_error=str(exc))
                    self.send_html(body, management=True, status=400)
                except (OSError, sqlite3.Error, ValueError):
                    self.send_error(503, "Manual collection unavailable")
                else:
                    self.redirect(run_location(runs.get(run_id)))
                return

            if action in {"test-source", "save-source", "remove-source"}:
                values = {name: form.get(name, [""])[0] for name in ("issn", "title", "kind", "url")}
                key = ""
                try:
                    if action == "remove-source":
                        key, _, entry = form.get("binding", [""])[0].partition("/")
                        catalog.remove_web_source(state, key, entry)
                        self.redirect(source_address(source=key, saved="source-removed"))
                        return
                    tested = catalog.inspect_web_source(
                        state, values["issn"], values["title"], values["kind"], values["url"],
                        today=datetime.now(weekly.BEIJING).date(),
                    )
                    if action == "save-source":
                        key = catalog.save_web_source(state, tested[0], tested[1])
                        self.redirect(source_address(source=key, saved="source-saved"))
                        return
                    body = build_catalog_page(state, token, source_values=values, source_test=tested)
                except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, HTTPException) as exc:
                    message = re.sub(r"\s+", " ", str(exc))[:180] or "来源暂不可访问。"
                    body = build_catalog_page(state, token, source_key=key, source_values=values, source_error=message)
                    self.send_html(body, management=True, status=400)
                    return
                self.send_html(body, management=True)
                return

            error = ""
            try:
                if action == "add":
                    catalog.add_journal(state, form.get("issn", [""])[0], rss_code=form.get("rss_code", [""])[0])
                    saved = "added"
                elif action == "add-rss":
                    catalog.add_rss_journal(state, form.get("issn", [""])[0], form.get("rss_url", [""])[0])
                    saved = "added"
                elif action in {"remove", "restore"}:
                    catalog.set_active(state, form.get("key", [""])[0], active=action == "restore")
                    saved = "removed" if action == "remove" else "restored"
                else:
                    self.send_error(400)
                    return
            except catalog.CatalogError as exc:
                error = str(exc)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                error = "本次修改未能保存，请稍后重试。"
            if error:
                try:
                    rss_issn = form.get("issn", [""])[0] if action == "add-rss" else ""
                    body = build_catalog_page(state, token, error=error, rss_issn=rss_issn)
                except (OSError, sqlite3.Error, ValueError, KeyError):
                    self.send_error(503, "Journal catalog not available")
                    return
                self.send_html(body, management=True, status=400)
                return
            self.redirect(f"/journals?saved={saved}")

        def redirect(self, path):
            self.send_response(303)
            self.send_header("Location", path)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with LocalHTTPServer(("127.0.0.1", port), ReportHandler) as server:
        server.serve_forever()


def is_running(url):
    client = build_opener(ProxyHandler({}))
    target = url.rstrip("/") + "/health"
    try:
        with client.open(Request(target, method="HEAD"), timeout=1.5) as response:
            return response.getheader("X-Journal-Digest") == "chrome-reading"
    except (URLError, TimeoutError):
        return False


def open_in_chrome(report, port, state=DEFAULT_STATE_DIR, *, auto_refresh=True):
    url = f"http://127.0.0.1:{port}/"
    if not is_running(url):
        command = [sys.executable, "-B", __file__, "--port", str(port), "--state-dir", str(state)]
        if report:
            command += ["--report", str(report)]
        if not auto_refresh:
            command.append("--no-auto-refresh")
        proc = subprocess.Popen(
            command,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(50):
            if is_running(url) or proc.poll() is not None:
                break
            time.sleep(0.2)
        if not is_running(url):
            raise SystemExit(f"The journal report could not start at {url}.")
    chrome_paths = []
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        folder = os.environ.get(var)
        if folder:
            chrome_paths.append(Path(folder) / "Google" / "Chrome" / "Application" / "chrome.exe")
    chrome = next((path for path in chrome_paths if path.is_file()), None)
    if chrome is None:
        raise SystemExit(f"Chrome was not found in its standard locations. The server is running; open {url} in your browser.")
    subprocess.Popen([str(chrome), url])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, help="Open a particular report instead of the latest edition.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--no-auto-refresh", action="store_true", help="Keep the reader's on-open collection disabled.")
    parser.add_argument("--open", action="store_true", help="Start the server as needed and open Chrome.")
    args = parser.parse_args()
    report = args.report.resolve() if args.report else None
    if args.open:
        open_in_chrome(report, args.port, args.state_dir.resolve(), auto_refresh=not args.no_auto_refresh)
    else:
        serve(report, args.port, args.state_dir.resolve(), auto_refresh=not args.no_auto_refresh)


if __name__ == "__main__":
    main()
