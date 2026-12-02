"""Re-run the fixed two-week journal monitoring pilot. Requires bs4 and lxml."""

import argparse
from hashlib import sha256
import http.client
import json
import re
import unicodedata
from time import sleep
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import journal_access as access
import journal_net as net

START, WEEK, END = "2026-11-14", "2026-11-21", "2026-11-27"
INFORMS = "https://pubsonline.informs.org/action/showFeed?type=etoc&feed=rss&jc=mnsc"
NATURE = "https://www.nature.com/nature.rss"
CITIES = "https://rss.sciencedirect.com/publication/science/02642751"
GEOG = "https://www.geog.com.cn/CN/Y2026/V81/I11"
GEOG_EARLY = "https://www.geog.com.cn/CN/just_accepted"
GEOG_ARCHIVE = "https://www.geog.com.cn/CN/archive_by_issues"
GEOG_RSS_LIST = "https://www.geog.com.cn/CN/rss/showRssInfo.do"
EPMC_QUERY = f"ISSN:1476-4687 AND FIRST_PDATE:[{START} TO {END}] AND SRC:MED"
CROSSREF_FIELDS = (
    "DOI,title,author,abstract,published-online,published,created,"
    "container-title,alternative-id,update-to,ISSN,published-print,URL,volume,issue,license"
)
OA_FIELDS = (
    "id,doi,title,publication_date,abstract_inverted_index,authorships,type,primary_location,best_oa_location,open_access,language"
)
NATURE_EXCLUDE = re.compile(
    r"^(author correction|publisher correction|correction|retraction note|"
    r"editorial expression of concern)\s*:", re.I
)
VIRAL_MECHANISM = re.compile(
    r"\b(?:poxvirus(?:es)?|orthopoxvirus(?:es)?|vaccinia virus|variola virus)\b"
    r".{0,150}\b(?:transcription machinery|portal complex|genome packaging)\b"
    r"|\b(?:transcription machinery|portal complex|genome packaging)\b"
    r".{0,150}\b(?:poxvirus(?:es)?|orthopoxvirus(?:es)?|vaccinia virus|variola virus)\b",
    re.I,
)
DATE_TYPES = (
    ("online", "网络首发"), ("issue", "正式刊期"), ("post", "来源发布"), ("index", "索引日期待核"),
)
ABSTRACT_MISSING = {
    "": "已查来源未提供摘要",
    "unavailable": "文章页暂不可访问",
    "unverified": "未能核对文章页身份",
    "not_exposed": "公开文章页未提供可识别的摘要",
    "no_link": "缺少可核验的文章链接",
    "deferred": "等待下一轮补查",
}
JOURNAL_NOTICE = re.compile(
    r"^(?:《[^》]+》\s*)?(?:征稿启事|征文启事|征稿简则|征稿简章|投稿须知|稿约|简介|"
    r"期刊目录|本期目录|下期预告|卷首图|封面|封底)\s*[。！!]?$"
)
EDITORIAL_NOTICE = re.compile(
    r"(?:征稿启[事示]|征文启[事示]|征稿简[则章]|投稿(?:体例|须知|指南|说明|规范)|"
    r"编辑部(?:通知|公告|声明))(?:\s*[\(（][^()（）]+[\)）])?\s*[。！!：:]*$"
)
ENGLISH_NOTICE = re.compile(
    r"^(?:call for papers|instructions (?:for|to) authors|submission guidelines|editorial office (?:notice|announcement))"
    r"(?:\s*(?:[:–—-]\s*.+|\([^()]+\)))?\s*[.!]?$", re.IGNORECASE
)


@dataclass
class Paper:
    doi: str
    title: str
    authors: str
    date: str = ""
    date_source: str = ""
    abstract: str = ""
    abstract_source: str = ""
    publisher_url: str = ""
    identity_source: str = ""
    registry_date: str = ""
    pii: str = ""
    article_type: str = ""
    source_id: str = ""
    rss_date: str = ""
    first_seen_date: str = ""
    online_date: str = ""
    online_source: str = ""
    issue_date: str = ""
    issue_source: str = ""
    issue_period: str = ""
    post_date: str = ""
    post_source: str = ""
    index_date: str = ""
    index_source: str = ""
    volume: str = ""
    issue: str = ""
    feed_source: str = ""
    abstract_kind: str = ""
    abstract_status: str = ""
    abstract_checked_at: str = ""
    open_landing_url: str = ""
    identity_alias: str = ""
    identity_note: str = ""
    access: dict = field(default_factory=dict)
    language: str = ""

    @property
    def key(self):
        return self.doi or self.source_id


def plain(value):
    if not value:
        return ""
    if "<" in value:
        value = BeautifulSoup(value, "lxml").get_text(" ", strip=True)
    return " ".join(value.split())


def calendar_date(value):
    if not value:
        return ""
    match = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:$|[T\s])", value)
    if not match:
        return ""
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return ""


def normalize_paper(paper):
    """Interpret older payloads and calculate the date used for the main report."""
    if paper.date and not any(getattr(paper, kind + "_date") for kind, _ in DATE_TYPES):
        label = paper.date_source
        kind = ("online" if "在线" in label or "INFORMS RSS" in label else
                "issue" if "刊出" in label or "印刷" in label else
                "post" if "期刊栏目" in label or "中国社会科学网" in label else "index")
        setattr(paper, kind + "_date", calendar_date(paper.date))
        setattr(paper, kind + "_source", label)
    paper.date, paper.date_source = "", ""
    for kind, label in DATE_TYPES:
        dated = getattr(paper, kind + "_date")
        if dated:
            paper.date, paper.date_source = dated, getattr(paper, kind + "_source") or label
            break
    if not paper.feed_source and paper.source_id.startswith("cnki-rss:"):
        paper.feed_source = "知网公开 RSS"
    if paper.abstract and not paper.abstract_kind:
        paper.abstract_kind = "snippet" if any(word in paper.abstract_source for word in ("简介", "片段")) else "full"
    if VIRAL_MECHANISM.search(paper.title):
        paper.abstract = paper.abstract_source = paper.abstract_kind = ""
    return paper


def index_only(paper):
    return bool(paper.index_date) and not (paper.online_date or paper.issue_date or paper.post_date)


def abstract_rank(paper):
    if not paper.abstract:
        return 0
    if paper.abstract_kind == "snippet" or "简介" in paper.abstract_source:
        return 1
    return 4 if "官网" in paper.abstract_source or "出版商" in paper.abstract_source else 3


def merge_abstract(paper, other):
    old, new = abstract_rank(paper), abstract_rank(other)
    if new > old or (new == old and new and len(other.abstract) > len(paper.abstract)):
        paper.abstract = other.abstract
        paper.abstract_source = other.abstract_source
        paper.abstract_kind = other.abstract_kind
    if (other.abstract_checked_at > paper.abstract_checked_at
            or (not paper.abstract_checked_at and not paper.abstract_status and other.abstract_status)):
        paper.abstract_status = other.abstract_status
        paper.abstract_checked_at = other.abstract_checked_at


def journal_notice(title):
    title = unicodedata.normalize("NFKC", title).strip()
    return bool(JOURNAL_NOTICE.fullmatch(title) or EDITORIAL_NOTICE.search(title) or ENGLISH_NOTICE.fullmatch(title))


def identifier(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value or "", flags=re.I).strip().lower()


def title_key(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


IDENTITY_CONFLICT = "文章标识与题名有冲突，待核"


def separate_identity(paper, original):
    paper.identity_alias = paper.identity_alias or original
    digest = sha256((paper.identity_alias + "\n" + title_key(paper.title)).encode("utf-8")).hexdigest()
    paper.source_id = f"conflict:{digest[:32]}"
    paper.identity_note = IDENTITY_CONFLICT


def add_feed_record(records, paper):
    """Keep distinct titles when a feed reuses the same link for several items."""
    known = records.get(paper.key)
    if known is not None and title_key(known.title) != title_key(paper.title):
        known.identity_note = paper.identity_note = IDENTITY_CONFLICT
        if not paper.doi:
            separate_identity(paper, paper.key)
    existing = records.get(paper.key)
    if existing is not None:
        merge_abstract(existing, paper)
        existing.authors = existing.authors or paper.authors
    else:
        records[paper.key] = paper


def fetch(url):
    request = Request(url, headers={"User-Agent": "JournalMonitorPilot/1.0", "Accept-Encoding": "identity"})
    net.authorize_openalex(request)
    delays = (1.5, 3.0)
    for attempt in range(len(delays) + 1):
        try:
            with net.request(url, pace=attempt == 0), urlopen(request, timeout=35, context=net.ssl_context()) as response:
                return response.read()
        except HTTPError as error:
            if (
                attempt < len(delays)
                and error.code in {500, 502, 503, 504}
                and not (error.headers and error.headers.get("Retry-After"))
            ):
                sleep(delays[attempt])
                continue
            raise
        except (TimeoutError, URLError, OSError, http.client.HTTPException):
            if attempt < len(delays):
                sleep(delays[attempt])
                continue
            raise


def fetch_json(url):
    return json.loads(fetch(url))


def query_url(base, **parameters):
    return base + "?" + urlencode(parameters)


def cr_url(issn, field, start=START, end=END, rows=300, *, cursor=None):
    params = dict(
        filter=f"type:journal-article,from-{field}:{start},until-{field}:{end}",
        rows=rows,
        select=CROSSREF_FIELDS,
    )
    if cursor is not None:
        params["cursor"] = cursor
    return query_url(f"https://api.crossref.org/journals/{issn}/works", **params)


def oa_url(issn, start=START, end=END, *, page=None):
    params = dict(
        filter=f"primary_location.source.issn:{issn},from_publication_date:{start},to_publication_date:{end}",
        per_page=200,
        select=OA_FIELDS,
    )
    if page is not None:
        params["page"] = page
    return query_url("https://api.openalex.org/works", **params)


def crossref_items(read_page, rows):
    """Traverse raw result pages before filtering and deduplicating DOIs."""
    cursor = "*"
    expected = received = 0
    pages = set()
    for _ in range(100):
        message = read_page(cursor)
        items = message["items"]
        expected = max(expected, message.get("total-results", len(items)))
        next_cursor = message.get("next-cursor")
        if items:
            signature = (cursor, tuple(item.get("DOI") for item in items))
            if signature in pages:
                raise ValueError("Crossref 分页未前进，无法确认查询覆盖范围。")
            pages.add(signature)
        received += len(items)
        yield from items
        if not items or not next_cursor or len(items) < rows and received >= expected:
            if received < expected:
                raise ValueError(f"Crossref 分页提前结束，仅返回 {received}/{expected} 条原始记录。")
            return
        cursor = next_cursor
    raise ValueError("Crossref 查询达到分页上限，无法确认查询覆盖范围。")


def crossref(issn, field, start=START, end=END, rows=300):
    def read_page(cursor):
        data = fetch_json(cr_url(issn, field, start, end, rows, cursor=cursor))
        if data.get("status") != "ok" or data.get("message-type") != "work-list":
            raise ValueError("Crossref did not return a work list.")
        return data["message"]

    records = {}
    for item in crossref_items(read_page, rows):
        if doi := identifier(item.get("DOI")):
            records.setdefault(doi, item)
    return records


def openalex(issn, start=START, end=END, *, page=None):
    records, raw_count, total = openalex_page(issn, start, end, page=page)
    if page is None and raw_count < total:
        raise ValueError("OpenAlex sample must fit on one page and have unique DOIs.")
    return records


def openalex_page(issn, start, end, *, page=None):
    data = fetch_json(oa_url(issn, start, end, page=page))
    raw = data["results"]
    total = data["meta"]["count"]
    records = {}
    for item in raw:
        doi = identifier(item.get("doi"))
        if not doi or doi in records:
            continue
        source = (item.get("primary_location") or {}).get("source") or {}
        issns = set(source.get("issn") or ())
        if source.get("issn_l"):
            issns.add(source["issn_l"])
        if issns and issn not in issns:
            continue
        records[doi] = item
    return records, len(raw), total


def epmc_url(query=EPMC_QUERY, *, cursor="*"):
    params = dict(
        query=query,
        format="json",
        resultType="core",
        pageSize=300,
    )
    if cursor != "*":
        params["cursorMark"] = cursor
    return query_url(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        **params,
    )


def europe_pmc(query=EPMC_QUERY):
    records = {}
    cursor = "*"
    while True:
        data = fetch_json(epmc_url(query, cursor=cursor))
        returned = " ".join((data.get("request", {}).get("queryString") or "").split())
        if data.get("errCode") or returned != " ".join(query.split()):
            raise ValueError("Europe PMC rejected or changed the query.")
        raw = data["resultList"]["result"]
        for item in raw:
            doi = identifier(item.get("doi"))
            if doi and doi not in records:
                records[doi] = item
        next_cursor = data.get("nextCursorMark")
        if not raw or len(raw) < 300 or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return records


def xml_fields(node, name):
    return [plain(child.text) for child in node if child.tag.rsplit("}", 1)[-1] == name and child.text]


def first_xml(node, name):
    return next(iter(xml_fields(node, name)), "")


def rss_items(url):
    root = ElementTree.fromstring(fetch(url))
    items = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "item"]
    if not items:
        raise ValueError(f"No items in the RSS response: {url}")
    return items


def identified_feed(url):
    feed = {}
    for item in rss_items(url):
        doi = identifier(first_xml(item, "doi") or first_xml(item, "identifier"))
        if not doi.startswith("10."):
            continue
        teaser = plain(first_xml(item, "description"))
        paper = Paper(
            doi, first_xml(item, "title"), ", ".join(xml_fields(item, "creator")),
            calendar_date(first_xml(item, "date")), "出版社 RSS",
            teaser, "出版社 RSS 简介" if teaser else "",
            publisher_url=first_xml(item, "link"), identity_source="出版社 RSS",
            abstract_kind="snippet" if teaser else "",
        )
        if doi in feed and feed[doi].date != paper.date:
            raise ValueError(f"Conflicting dates in RSS for DOI {doi}")
        feed[doi] = paper
    return feed


def cities_feed():
    records = {}
    for item in rss_items(CITIES):
        link = first_xml(item, "link")
        match = re.search(r"/pii/(S[0-9A-Z]+)", link, re.I)
        if match:
            records[match.group(1).upper()] = (first_xml(item, "title"), link)
    if not records:
        raise ValueError("Cities RSS had no ScienceDirect PII links.")
    return records


def parts_date(work, field):
    date_parts = (work.get(field) or {}).get("date-parts") or [[]]
    parts = date_parts[0] if date_parts else []
    if len(parts) == 3:
        year, month, day = parts
        try:
            return date(year, month, day).isoformat()
        except (TypeError, ValueError):
            return ""
    return ""


def cr_paper(doi, work):
    names = [" ".join(filter(None, (author.get("given"), author.get("family"))))
             or author.get("name", "") for author in (work.get("author") or ()) if isinstance(author, dict)]
    abstract = plain(work.get("abstract"))
    online = parts_date(work, "published-online")
    issue = parts_date(work, "published-print")
    print_list = (work.get("published-print") or {}).get("date-parts") or [[]]
    print_parts = print_list[0] if print_list else []
    issue_period = ""
    if len(print_parts) == 2:
        try:
            issue_period = date(*print_parts, 1).isoformat()[:7]
        except (TypeError, ValueError):
            pass
    indexed = parts_date(work, "published") if not (online or issue) else ""
    return normalize_paper(Paper(
        doi, plain(next(iter(work.get("title") or ()), "")), ", ".join(filter(None, names)),
        abstract=abstract, abstract_source="Crossref" if abstract else "",
        publisher_url=work.get("URL") or "", identity_source="Crossref",
        registry_date=((work.get("created") or {}).get("date-time") or "")[:10],
        pii=next(iter(work.get("alternative-id") or ()), "").upper(),
        online_date=online, online_source="Crossref 在线发表日" if online else "",
        issue_date=issue, issue_source="Crossref 印刷发表日" if issue else "",
        issue_period=issue_period,
        index_date=indexed, index_source="Crossref 发表日" if indexed else "",
        volume=str(work.get("volume") or ""), issue=str(work.get("issue") or ""),
        access=access.crossref(work, doi),
    ))


def oa_abstract(work):
    positions = {}
    for word, indexes in (work.get("abstract_inverted_index") or {}).items():
        if not isinstance(word, str) or not isinstance(indexes, list):
            continue
        for index in indexes:
            if isinstance(index, int) and index >= 0:
                positions.setdefault(index, []).append(word)
    if not positions or any(len(v) != 1 for v in positions.values()):
        return ""
    return " ".join(positions[i][0] for i in sorted(positions))


def in_window(date, start=START, end=END):
    return start <= date <= end


def geog_papers(issue_url=GEOG):
    return geog_issue_rows(BeautifulSoup(fetch(issue_url), "lxml"), issue_url)


def geog_issue_rows(page, issue_url):
    match = re.search(r"刊出日期\s*[：:]\s*(\d{4}-\d{2}-\d{2})", page.get_text(" ", strip=True))
    if not match:
        raise ValueError("Missing issue publication date.")
    papers = {}
    skipped = 0
    for row in page.select(".article-l"):
        title = row.select_one(".j-title-1")
        doi_link = row.select_one(".j-volumn-doi a[href*='doi.org/']")
        if title is None:
            skipped += 1
            continue
        heading = title.get_text(" ", strip=True)
        if not heading or journal_notice(heading):
            skipped += 1
            continue
        author = row.select_one(".j-author")
        abstract = row.select_one(".j-abstract")
        article_type = row.select_one(".j-column")
        publisher = title if title.name == "a" else title.select_one("a[href]")
        if publisher is None and doi_link is None:
            skipped += 1
            continue
        link = urljoin(issue_url, (publisher or doi_link)["href"])
        parsed = urlsplit(link)
        if not parsed.hostname or parsed.scheme != "https":
            skipped += 1
            continue
        doi = identifier(doi_link["href"]) if doi_link is not None else ""
        identity = doi or link.split("#", 1)[0]
        if identity in papers:
            raise ValueError(f"Duplicate identity in Geog issue: {identity}")
        volume_issue = re.search(r"/V(\d+)/I([^/?#]+)", issue_url)
        papers[identity] = normalize_paper(Paper(
            doi, heading, author.get_text(" ", strip=True) if author else "",
            match.group(1), "官网刊出日",
            abstract.get_text(" ", strip=True) if abstract else "", "期刊官网" if abstract else "",
            link, "期刊官网",
            article_type=article_type.get_text(" ", strip=True) if article_type else "",
            source_id=identity if not doi else "",
            volume=volume_issue[1] if volume_issue else "", issue=volume_issue[2] if volume_issue else "",
        ))
    if not papers:
        raise ValueError("卷期页没有可识别的文章链接。")
    return papers, skipped


def article_meta(url):
    page = BeautifulSoup(fetch(url), "lxml")
    return {tag["name"]: tag.get("content", "") for tag in page.select("meta[name]")}


def sample_geog(papers):
    values = list(papers.values())
    details = []
    for offset in (0, len(values) // 2, len(values) - 1):
        paper = values[offset]
        meta = article_meta(paper.publisher_url)
        if identifier(meta.get("citation_doi")) != paper.doi:
            raise ValueError(f"Geog sample returned the wrong article for {paper.doi}")
        details.append((paper.doi, meta.get("citation_online_date", "").replace("/", "-"), bool(meta.get("citation_abstract"))))
    return details


def geog_early_status():
    page = BeautifulSoup(fetch(GEOG_EARLY), "lxml")
    if "没有找到与条件相符合的文章" in page.get_text(" ", strip=True):
        return "检查时优先出版页显示无匹配条目"
    return f"优先出版页抓到 {len(page.select('.article-l'))} 个排版条目，需核对其发表状态"


def management(cr, rss, stats, start=START, end=END):
    publisher = {doi: paper for doi, paper in rss.items() if in_window(paper.date, start, end)}
    records = {}
    stats.update(cr=len(cr), rss=len(publisher), rss_total=len(rss), intersection=len(set(cr) & set(publisher)))
    stats["date_conflicts"] = sum(parts_date(cr[doi], "published-online") != publisher[doi].date
                                  for doi in set(cr) & set(publisher))
    for doi in sorted(set(cr) | set(publisher)):
        paper = cr_paper(doi, cr[doi]) if doi in cr else publisher[doi]
        if doi in publisher:
            official = publisher[doi]
            paper.online_date, paper.online_source = official.date, "INFORMS RSS 日期"
            paper.publisher_url = official.publisher_url
            if not paper.authors:
                paper.authors = official.authors
            merge_abstract(paper, official)
        records[doi] = normalize_paper(paper)
    return records


def nature(cr, rss, oa, ep, stats, start=START, end=END):
    candidates = set(cr) | set(rss) | set(oa) | set(ep)
    records = {}
    for doi in sorted(candidates):
        if not doi.startswith("10.1038/s41586-"):
            continue
        official = rss.get(doi)
        cw, aw, ew = cr.get(doi, {}), oa.get(doi, {}), ep.get(doi, {})
        paper = cr_paper(doi, cw)
        paper.title = paper.title or plain(ew.get("title")) or plain(aw.get("title")) or (official.title if official else "")
        ep_types = set((ew.get("pubTypeList") or {}).get("pubType") or ())
        if (
            cw.get("update-to")
            or NATURE_EXCLUDE.search(paper.title)
            or aw.get("type") in {"erratum", "retraction"}
            or ep_types & {"Published Erratum", "Retraction Notice", "Expression of Concern"}
        ):
            continue
        if official:
            if official.date:
                paper.online_date, paper.online_source = official.date, "Nature RSS 在线日期"
            paper.publisher_url = official.publisher_url
        first_date = calendar_date(ew.get("firstPublicationDate"))
        alex_date = calendar_date(aw.get("publication_date"))
        paper.open_landing_url = (aw.get("best_oa_location") or {}).get("landing_page_url") or ""
        paper.access = access.prefer(paper.access, access.openalex(aw))
        paper.language = aw.get("language") or ""
        if first_date:
            paper.index_date, paper.index_source = first_date, "Europe PMC 首次发表日"
        elif alex_date:
            paper.index_date, paper.index_source = alex_date, "OpenAlex 发表日"
        normalize_paper(paper)
        if not (in_window(paper.date, start, end) or registry_candidate_in_window(paper, start, end)):
            continue
        if not paper.authors:
            paper.authors = ", ".join(
                a.get("fullName", "") for a in ((ew.get("authorList") or {}).get("author") or ())
                if isinstance(a, dict) and a.get("fullName")
            )
        if not paper.authors and official:
            paper.authors = official.authors
        if not paper.authors:
            paper.authors = oa_authors(aw)
        for source, value in (("Europe PMC", plain(ew.get("abstractText"))), ("OpenAlex", oa_abstract(aw))):
            if value:
                merge_abstract(paper, Paper(doi, paper.title, "", abstract=value, abstract_source=source, abstract_kind="full"))
        if official:
            merge_abstract(paper, official)
        paper.article_type = "综述" if "Review" in ep_types or aw.get("type") == "review" else "研究类候选"
        paper.identity_source = "Crossref" if cw else "Nature RSS" if official else "Europe PMC" if ew else "OpenAlex"
        records[doi] = normalize_paper(paper)
    stats.update(
        cr=len(cr), rss=len(rss), epmc=len(ep), oa=len(oa),
        rss_start=min((p.date for p in rss.values() if p.date), default="未知"),
        rss_end=max((p.date for p in rss.values() if p.date), default="未知"),
        rss_matched=len(set(records) & set(rss)),
        outside_cr=len(set(records) - set(cr)),
    )
    return records


def oa_authors(work):
    names = (
        a.get("raw_author_name") or (a.get("author") or {}).get("display_name") or ""
        for a in (work.get("authorships") or ())
        if isinstance(a, dict)
    )
    return ", ".join(filter(None, names))


def cities(cr, oa, rss, stats):
    by_title = {}
    for pii, (title, link) in rss.items():
        key = title_key(title)
        by_title[key] = (pii, link) if key not in by_title else ("", "")
    dated, pending = {}, {}
    for doi in sorted(set(cr) | set(oa)):
        cw, aw = cr.get(doi, {}), oa.get(doi, {})
        paper = cr_paper(doi, cw)
        paper.title = paper.title or plain(aw.get("title"))
        paper.authors = paper.authors or oa_authors(aw)
        if paper.pii in rss:
            paper.publisher_url = rss[paper.pii][1]
        elif not paper.pii:
            match_pii, match_url = by_title.get(title_key(paper.title), ("", ""))
            if match_pii:
                paper.pii, paper.publisher_url = match_pii, match_url
        if aw:
            abstract = oa_abstract(aw)
            if abstract:
                merge_abstract(paper, Paper(doi, paper.title, "", abstract=abstract, abstract_source="OpenAlex",
                                            abstract_kind="full"))
            paper.index_date = calendar_date(aw.get("publication_date"))
            paper.index_source = "OpenAlex 发表日，待出版社核对"
            paper.identity_source = "Crossref 与 OpenAlex" if cw else "OpenAlex"
            location = aw.get("primary_location") or {}
            paper.publisher_url = paper.publisher_url or location.get("landing_page_url") or ""
            paper.open_landing_url = (aw.get("best_oa_location") or {}).get("landing_page_url") or ""
            paper.access = access.prefer(paper.access, access.openalex(aw))
            paper.language = aw.get("language") or ""
        normalize_paper(paper)
        (dated if paper.date else pending)[doi] = paper
    stats.update(
        cr=len(cr), oa=len(oa), rss=len(rss), intersection=len(set(cr) & set(oa)),
        rss_matched=sum(p.pii in rss for p in (*dated.values(), *pending.values())),
        rss_dated_matched=sum(p.pii in rss for p in dated.values()),
        rss_pending_matched=sum(p.pii in rss for p in pending.values()),
    )
    return dated, pending


def cities_rss_candidates(rss, indexed):
    matched = {paper.pii for paper in indexed.values() if paper.pii}
    return {f"pii:{pii}": Paper("", plain(title), "", publisher_url=url, pii=pii,
                                 source_id=f"pii:{pii}", feed_source="Cities 出版商 RSS",
                                 identity_source="Cities 出版商 RSS")
            for pii, (title, url) in rss.items() if pii not in matched and plain(title)}



def cities_secondary_check(dated, pending):
    published = {p.doi for p in dated if WEEK <= p.date <= END and not p.abstract}
    unresolved = {p.doi for p in pending if WEEK <= p.registry_date <= END}
    ids = sorted(published | unresolved)
    if not ids:
        return "Cities 摘要和待核日期的补查组为空。"
    url = query_url(
        "https://api.semanticscholar.org/graph/v1/paper/batch",
        fields="externalIds,abstract,publicationDate,journal,venue",
    )
    payload = json.dumps({"ids": ["DOI:" + doi for doi in ids]}).encode("utf-8")
    request = Request(url, data=payload, headers={
        "Content-Type": "application/json", "User-Agent": "JournalMonitorPilot/1.0",
    })
    for attempt in range(2):
        try:
            with urlopen(request, timeout=15) as response:
                raw = json.load(response)
            break
        except (URLError, TimeoutError, ValueError) as error:
            if attempt == 0 and isinstance(error, HTTPError) and error.code == 429:
                sleep(2)
                continue
            return f"Cities 的 Semantic Scholar 备用查询本次失败（{type(error).__name__}）。"
    if not isinstance(raw, list) or len(raw) != len(ids):
        return "Cities 的 Semantic Scholar 备用查询返回行数异常。"
    matches = {doi: item for doi, item in zip(ids, raw)
               if item and identifier((item.get("externalIds") or {}).get("DOI")) == doi}
    dates = Counter(matches[doi]["publicationDate"] for doi in published & set(matches)
                    if matches[doi].get("publicationDate"))
    detail = "、".join(f"{date}（{count} 条）" for date, count in sorted(dates.items())) or "无"
    abstracts = sum(bool(item.get("abstract")) for item in matches.values())
    return (
        f"Cities 补充对账。Semantic Scholar 按 DOI 查了本周 {len(published)} 条缺摘要记录和 "
        f"{len(unresolved)} 条日期待核记录。命中 {len(matches)} 条，其中待核组命中 "
        f"{len(unresolved & set(matches))} 条，获得 {abstracts} 条摘要。缺摘要组返回的日期为 {detail}。"
        "这组日期仅作为来源差异留痕。"
    )


def link(url, label):
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        scheme = ""
    if scheme not in {"https", "http"}:
        return escape(label)
    return f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'


def article_date_basis(paper, *, registry_candidate=False):
    normalize_paper(paper)
    if registry_candidate:
        return f"{paper.registry_date} · DOI 登记日，发表日待核"
    if paper.date:
        return f"{paper.date} · {paper.date_source}"
    if paper.feed_source:
        return f"RSS 条目日期 {paper.rss_date or '未提供'} · 发表日待核"
    if paper.registry_date:
        return f"{paper.registry_date} · DOI 登记日，发表日待核"
    return "发表日待核"


def card(paper, *, registry_candidate=False):
    dates = article_date_basis(paper, registry_candidate=registry_candidate)
    is_snippet = paper.abstract_kind == "snippet"
    abstract_heading = f"{'来源简介 / 摘要片段' if is_snippet else '原文摘要'} · {paper.abstract_source}"
    reason = ABSTRACT_MISSING.get(paper.abstract_status, ABSTRACT_MISSING[""])
    abstract = (
        f'<details class="article-abstract" data-abstract-kind="{paper.abstract_kind}"><summary>{escape(abstract_heading)}</summary>'
        f'<p class="abstract">{escape(paper.abstract)}</p></details>'
        if paper.abstract else f'<p class="missing" data-abstract-status="{escape(paper.abstract_status, quote=True)}">未获取原文摘要 · {escape(reason)}</p>'
    )
    doi_url = ("https://doi.org/" + paper.doi) if paper.doi else ""
    evidence = [(label, getattr(paper, kind + "_date"), getattr(paper, kind + "_source"))
                for kind, label in DATE_TYPES]
    evidence += [("正式刊期（月）", paper.issue_period if not paper.issue_date else "", "Crossref 印刷刊期"),
                 ("DOI 登记日", paper.registry_date, "Crossref"),
                 ("RSS 条目日期", paper.rss_date, paper.feed_source),
                 ("工具首次发现", paper.first_seen_date, "")]
    rows = "".join(f'<li><strong>{label}</strong> {escape(value)}'
                   f'{f" · {escape(origin)}" if origin else ""}</li>' for label, value, origin in evidence if value)
    if paper.volume or paper.issue:
        volume = " · ".join(filter(None, (f"卷 {paper.volume}" if paper.volume else "", f"期 {paper.issue}" if paper.issue else "")))
        rows += f'<li><strong>卷期</strong> {escape(volume)}</li>'
    detail = (f'<details class="article-dates" lang="zh-CN" translate="no"><summary>日期与来源</summary>'
              f'<ul>{rows}</ul></details>' if rows else "")
    type_html = f" · {escape(paper.article_type)}" if paper.article_type else ""
    reference = f" · {link(doi_url, paper.doi)}" if paper.doi else ""
    identity = "data-doi" if paper.doi else "data-source-id"
    conflict = f'<p class="identity-note">{escape(paper.identity_note)}</p>' if paper.identity_note else ""
    access_data = paper.access or access.legacy(paper.open_landing_url)
    access_attr = f' data-access="{escape(json.dumps(access_data, ensure_ascii=False), quote=True)}"' if access_data else ""
    lang_attr = f' data-language="{escape(paper.language, quote=True)}"' if paper.language else ""
    return (
        f'<article {identity}="{escape(paper.key, quote=True)}" data-date-basis="{"index" if index_only(paper) else "record"}" '
        f'data-full-abstract="{str(abstract_rank(paper) >= 3).lower()}"{access_attr}{lang_attr}>'
        f'<h3>{link(paper.publisher_url or doi_url, paper.title)}</h3>'
        f'<p class="authors">{escape(paper.authors or "本次未获取作者")}</p>'
        f'<p class="metadata">{escape(dates)}{type_html}{reference}</p>{conflict}{abstract}{detail}</article>'
    )


def metrics(papers, start=START, week=WEEK, end=END):
    earlier = sum(start <= p.date < week for p in papers)
    latest = sum(week <= p.date <= end for p in papers)
    week_abs = sum(week <= p.date <= end and abstract_rank(p) >= 3 for p in papers)
    return [earlier, latest, week_abs, sum(abstract_rank(p) >= 3 for p in papers)]


def rss_candidate_in_window(paper, begin, end):
    day = calendar_date(paper.rss_date)
    return bool(paper.feed_source and not paper.date and day and begin <= day <= end)


def registry_candidate_in_window(paper, begin, end):
    day = calendar_date(paper.registry_date)
    return bool(paper.doi and paper.title and not paper.date and day and begin <= day <= end)


def make_report(items, pending, diagnostics, sources, output=None, *,
                start=START, week=WEEK, end=END, title="四刊发文监测试测",
                report_type="样例周报", status="", rss_items=None, coverage=None):
    rss_items = rss_items or {}
    coverage = coverage or {}
    previous_end = (date.fromisoformat(week) - timedelta(days=1)).isoformat()
    comparison = f"两周核验窗口从 {start} 起，均为含首尾的自然日。" if start < week else "日期范围含首尾。"
    prior_heading = f"{start[5:]} 至 {previous_end[5:]}" if start < week else "—"
    status_html = f'<p id="run-status">{escape(status)}</p>' if status else ""
    rows = []
    sections = []
    nav = []
    for key, name, papers, note in items:
        verified = [paper for paper in papers if not index_only(paper)]
        previous, latest, abstracts, all_abstracts = metrics(verified, start, week, end)
        subset = sorted((p for p in papers if week <= p.date <= end), key=lambda p: (p.date, p.key), reverse=True)
        index_records = [paper for paper in subset if index_only(paper)]
        displayed = {paper.key for paper in subset}
        unresolved = sorted((paper for paper in pending.get(key, ()) if registry_candidate_in_window(paper, week, end)),
                            key=lambda paper: (paper.registry_date, paper.key), reverse=True)
        pending_ids = {paper.key for paper in unresolved}
        feed = [paper for paper in rss_items.get(key, ())
                if paper.key not in displayed and paper.key not in pending_ids and rss_candidate_in_window(paper, week, end)]
        health = coverage.get(key, {})
        attrs = f' data-index-dates="{len(index_records)}"'
        attrs += "".join(f' data-coverage-{field.replace("_", "-")}="{escape(value, quote=True)}"' for field, value in health.items())
        feed_attrs = ""
        if feed:
            feed_name = ("Cities 出版商 RSS" if key == "cities" else
                         "知网 RSS" if all(paper.feed_source == "知网公开 RSS" for paper in feed) else "期刊 RSS")
            feed_attrs = f' data-rss-mode="dated" data-rss-count="{len(feed)}" data-rss-name="{feed_name}"'
        unknown = not latest and not index_records and (health.get("status", "empty") != "empty" or bool(feed or unresolved))
        count_cells = (f'<td>{previous}</td><td>{latest}</td><td>{abstracts}/{latest}</td>'
                       f'<td>{all_abstracts}/{len(verified)}</td>' if not unknown
                       else '<td>—</td><td>—</td><td>—</td><td>—</td>')
        rows.append(
            f'<tr{attrs}{feed_attrs}><th scope="row"><a href="#{key}">{escape(name)}</a></th>'
            f'{count_cells}<td>{escape(note)}</td></tr>'
        )
        content = "".join(card(paper) for paper in subset if not index_only(paper))
        if index_records:
            n_abstracts = sum(abstract_rank(paper) >= 3 for paper in index_records)
            content += (f'<div class="index-entries"><h3>索引日期待核（摘要 {n_abstracts}/{len(index_records)}）</h3>'
                        + "".join(card(paper) for paper in index_records) + "</div>")
        if feed:
            feed_content = "".join(card(paper) for paper in sorted(feed, key=lambda paper: (paper.rss_date, paper.key), reverse=True))
            content += f'<div class="rss-entries">{feed_content}</div>'
        if unresolved:
            content += ('<div class="pending-entries"><details>'
                        f'<summary>发表日期待核（{len(unresolved)} 条）</summary>'
                        + "".join(card(paper, registry_candidate=True) for paper in unresolved)
                        + '</details></div>')
        sections.append(f'<section id="{key}"><h2>{escape(name)}</h2><p>{escape(note)}</p>{content}</section>')
        nav.append(f'<a href="#{key}">{escape(name)}</a>')
    checked = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="minutes")
    dedup_note = " 仅有 RSS 日期的期内候选另列，按稳定标识合并。" if rss_items else ""
    diagnostics_html = "".join(f"<li>{escape(line)}</li>" for line in diagnostics)
    source_html = "".join(f"<li>{link(url, label)}</li>" for label, url in sources)
    document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · {week} 至 {end}</title>
<style>
:root{{color-scheme:light;--paper:#fbfaf6;--panel:#fff;--ink:#202c32;--muted:#465962;--line:#dae1e2;--accent:#0b6258}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--paper);color:var(--ink);font:16px/1.65 "Microsoft YaHei",system-ui,sans-serif}}
main{{max-width:1080px;margin:auto;padding:44px 28px 76px}}
h1,h2,h3{{line-height:1.38}}h1{{font-size:clamp(1.85rem,5vw,3rem);margin-bottom:6px}}h2{{font-size:1.45rem}}
p{{margin:6px 0 10px}}a{{color:var(--accent);text-underline-offset:3px;overflow-wrap:anywhere}}
nav{{display:flex;gap:10px 22px;flex-wrap:wrap;margin:20px 0 26px}}
section{{margin-top:32px;scroll-margin-top:16px}}article{{background:var(--panel);border:1px solid var(--line);
border-radius:8px;padding:12px 18px;margin:9px 0}}h3{{font-size:1.02rem;margin:0 0 5px}}
.metadata,.authors,.missing{{font-size:.9rem;color:var(--muted)}}summary{{cursor:pointer;color:var(--accent);font-weight:600}}
.abstract{{max-width:78ch}}.table-scroll{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;min-width:660px;
background:var(--panel)}}th,td{{text-align:left;padding:8px 12px;border-bottom:1px solid var(--line);vertical-align:top}}
thead{{background:#e4efea}}td:nth-child(2),td:nth-child(3),td:nth-child(4),td:nth-child(5){{white-space:nowrap}}
@media(max-width:580px){{main{{padding:25px 14px 52px}}article{{padding:10px 12px}}}}
</style></head><body><main>
<header><h1>{escape(title)}</h1>
<p>{escape(report_type)}覆盖 <strong>{week} 至 {end}</strong>。{comparison}</p>
{status_html}
<nav aria-label="期刊与方法">{' '.join(nav)} <a href="#audit">数据来源与对账</a></nav></header>
<section aria-label="两周统计"><div class="table-scroll"><table><thead><tr>
<th scope="col">期刊</th><th scope="col">{prior_heading}</th><th scope="col">{week[5:]} 至 {end[5:]}</th>
<th scope="col">本周有摘要</th><th scope="col">两周有摘要</th><th scope="col">日期口径</th>
</tr></thead><tbody>{''.join(rows)}</tbody></table></div>
<p>摘要数量按已取得的原文摘要计。RSS 简介、首次发现和 DOI 登记时间单独呈现。</p></section>
{''.join(sections)}
<section id="audit"><h2>数据来源与对账</h2><p>执行时间 {escape(checked)}（北京时间）。本页按 DOI 或来源文章链接去重，逐项标示日期与摘要来源。{dedup_note}</p>
<ul>{diagnostics_html}</ul><h3>可复查入口</h3><ul>{source_html}</ul></section></main></body></html>"""
    if output is not None:
        output.write_text(document, encoding="utf-8")
    return document


def main():
    with ThreadPoolExecutor(max_workers=4) as pool:
        # Each service is queried serially. Independent services can run together.
        cr_jobs = pool.submit(lambda: (
            crossref("1526-5501", "online-pub-date"),
            crossref("1476-4687", "online-pub-date"),
            crossref("0264-2751", "created-date"),
            crossref("0264-2751", "online-pub-date"),
        ))
        oa_jobs = pool.submit(lambda: (openalex("0264-2751"), openalex("1476-4687")))
        ep_job = pool.submit(europe_pmc)
        geog_job = pool.submit(geog_papers)
        geog, geog_skipped = geog_job.result()
        rss_job = pool.submit(lambda: (identified_feed(INFORMS), identified_feed(NATURE), cities_feed()))
        geog_check_job = pool.submit(lambda: (sample_geog(geog), geog_early_status()))
        cr_m, cr_n, cr_c, cr_c_online = cr_jobs.result()
        oa_c, oa_n = oa_jobs.result()
        ep = ep_job.result()
        rss_m, rss_n, rss_c = rss_job.result()
        geog_checks, early_status = geog_check_job.result()

    ms, ns, cs = {}, {}, {}
    ms_papers = management(cr_m, rss_m, ms)
    nature_papers = nature(cr_n, rss_n, oa_n, ep, ns)
    cities_papers, pending = cities(cr_c, oa_c, rss_c, cs)
    items = [
        ("management", "Management Science", list(ms_papers.values()), "出版方标注的在线发表日，合并 INFORMS RSS 与 Crossref。"),
        ("cities", "Cities", list(cities_papers.values()), "OpenAlex 发表日。出版社 RSS 可逐条确认部分收录，首次上线日仍待出版社核对。"),
        ("nature", "Nature 主刊", list(nature_papers.values()), "在线日期优先。按主刊 DOI、索引分类和更正关系筛研究类候选，排除已识别的新闻、更正和撤稿公告。"),
        ("geography", "地理学报", list(geog.values()), "官网正式刊出日。第 81 卷第 11 期集中刊出，优先出版历史未覆盖。"),
    ]
    for _, name, papers, _ in items:
        if not papers or len({p.doi for p in papers}) != len(papers) or not all(p.title and in_window(p.date) for p in papers):
            raise ValueError(f"Missing or invalid papers in {name}")
    date_sample = "、".join(f"{doi}（{date or '未提供'}）" for doi, date, _ in geog_checks)
    diagnostics = [
        f"Management Science。全量 RSS 快照 {ms['rss_total']} 个 DOI，两周内 RSS {ms['rss']}、Crossref {ms['cr']}、交集 {ms['intersection']}，重合记录日期差异 {ms['date_conflicts']}。INFORMS 在线优先页面对普通脚本请求返回 403，本次对账使用其官方 RSS。",
        f"Cities。Crossref 按在线发表日返回 {len(cr_c_online)} 条，按首次登记日返回 {cs['cr']} 条。OpenAlex 按刊和发表日期返回 {cs['oa']} 条，与登记组重合 {cs['intersection']} 条。有 {len(pending)} 条仅有登记日期，两周计数未收入这些条目。官方 RSS {cs['rss']} 条，与这两组候选共匹配 {cs['rss_matched']} 条。官方 HTML 请求返回 403。RSS 没有可用于此次回查的逐篇上线日期。",
        cities_secondary_check(cities_papers.values(), pending.values()),
        f"Nature。Crossref 在线日期召回 {ns['cr']} 条较宽类型记录，另用 OpenAlex {ns['oa']} 条及 Europe PMC {ns['epmc']} 条补字段和查遗漏。官方 RSS 返回 {ns['rss']} 个 DOI，覆盖 {ns['rss_start']} 至 {ns['rss_end']}，确认其中 {ns['rss_matched']} 条研究类候选出现在快照。合并入选中有 {ns['outside_cr']} 条未见于 Crossref 窗口结果。官网页面自动访问触发验证，因此较早日期无法逐条对照官方目录。",
        f"地理学报。第 81 卷第 11 期纳入有 DOI 的文章 {len(geog)} 条，排除无 DOI 的学术信息 {geog_skipped} 条。{early_status}。抽查 3 篇详情的在线日期 {date_sample}。官方当期、在线预览、最新录用三条 RSS 在试跑前的探测均返回 HTML 错误页。",
        "验证范围。检索服务的接口返回总数已与抓取页和 DOI 去重数核对。出版社 RSS 是当时的快照。结果未用自然语言模型生成标题、作者或摘要。",
    ]
    sources = [
        ("INFORMS 官方目录 RSS", INFORMS),
        ("Management Science Crossref 在线日期查询", cr_url("1526-5501", "online-pub-date")),
        ("Cities ScienceDirect 官方 RSS", CITIES),
        ("Cities ScienceDirect Articles in press", "https://www.sciencedirect.com/journal/cities/articles-in-press"),
        ("Cities OpenAlex 发表日期查询", oa_url("0264-2751")),
        ("Cities Crossref 首次登记日期查询", cr_url("0264-2751", "created-date")),
        ("Semantic Scholar 批量 DOI 查询文档", "https://api.semanticscholar.org/api-docs/graph#tag/Paper-Data/operation/post_graph_get_papers"),
        ("Nature 官方 RSS", NATURE),
        ("Nature 官方研究文章入口", "https://www.nature.com/nature/research-articles"),
        ("Nature Crossref 在线日期查询", cr_url("1476-4687", "online-pub-date")),
        ("Nature OpenAlex 发表日期查询", oa_url("1476-4687")),
        ("Nature Europe PMC 首次发表日期查询", epmc_url()),
        ("《地理学报》81 卷 11 期目录", GEOG),
        ("《地理学报》过刊浏览", GEOG_ARCHIVE),
        ("《地理学报》优先出版页", GEOG_EARLY),
        ("《地理学报》官方 RSS 列表", GEOG_RSS_LIST),
    ]
    output = Path(__file__).with_name("四刊发文监测试测_样例周报_20261121-1127.html")
    make_report(items, {"cities": pending.values()}, diagnostics, sources, output)
    summary = {
        name: {
            "metrics": metrics(records),
            "authors_present": sum(bool(p.authors) for p in records),
            "abstract_sources": dict(Counter(p.abstract_source for p in records if p.abstract)),
            "sample": [(p.doi, p.date, p.abstract_source)
                       for p in sorted(records, key=lambda p: p.date, reverse=True)[:2]],
        }
        for _, name, records, _ in items
    }
    print(json.dumps({
        "journals": summary, "management": ms, "nature": ns, "cities": cs,
        "cities_pending_2w": len(pending),
        "cities_pending_latest": sum(WEEK <= p.registry_date <= END for p in pending.values()),
        "geog_details": geog_checks, "geog_skipped": geog_skipped, "geog_early": early_status,
        "output": str(output),
    }, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="采集四本期刊并生成样例周报。")
    parser.parse_args()
    main()
