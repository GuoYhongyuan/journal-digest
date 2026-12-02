"""Read public journal sources and verify article metadata against the expected record."""

import base64
import hashlib
import http.client
import ipaddress
import json
import re
import socket
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import sleep
from urllib.error import HTTPError
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass
from xml.etree import ElementTree

from bs4 import BeautifulSoup

import journal_monitor_pilot as papers
import journal_net as net

DOI = re.compile(r"^10\.\d{4,9}/[^\s<>]+$", re.I)
ISSN = re.compile(r"\b\d{4}-\d{3}[\dX]\b", re.I)
BEIJING = timezone(timedelta(hours=8))
SOURCE_TYPES = {"website": "官网 / 卷期", "rss": "RSS"}


def public_url(value):
    if not value or len(value) > 1500 or re.search(r"[\s\\]", value):
        raise ValueError("请填写有效的公开 HTTPS 链接。")
    try:
        target = urlsplit(value)
    except ValueError as error:
        raise ValueError("请填写有效的公开 HTTPS 链接。") from error
    if (target.scheme != "https" or not target.hostname or target.username is not None
            or target.password is not None or target.port not in {None, 443}):
        raise ValueError("请填写无需登录的公开 HTTPS 链接。")
    try:
        host = target.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as error:
        raise ValueError("请填写可公开解析的期刊域名。") from error
    if "." not in host or not all(re.fullmatch(r"[a-z0-9-]+", piece) for piece in host.split(".")):
        raise ValueError("请填写可公开解析的期刊域名。")
    return urlunsplit(("https", host, target.path or "/", target.query, ""))


def article_url(value):
    """Canonical identity for public article links, preserving parameters that identify articles."""
    try:
        clean = public_url(value)
    except (TypeError, ValueError, UnicodeError):
        return ""
    parts = urlsplit(clean)
    host = parts.hostname
    tracking = {"dgcid"} if host in {"www.sciencedirect.com", "sciencedirect.com"} else set()
    query = [(key, val) for key, val in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in tracking]
    if host in {"kns.cnki.net", "kns8.cnki.net"}:
        ids = {key.lower(): val.casefold() for key, val in query if key.lower() in {"dbname", "filename"}}
        if ids.keys() >= {"dbname", "filename"}:
            return "cnki:" + ids["dbname"] + ":" + ids["filename"]
    if len({key for key, _ in query}) == len(query):
        query.sort()
    return urlunsplit(("https", host, parts.path, urlencode(query), ""))


def cnki_rss_identity(paper):
    if not paper.feed_source or not (day := papers.calendar_date(paper.rss_date)):
        return ""
    url = urlsplit(article_url(paper.publisher_url))
    if (url.hostname not in {"kns.cnki.net", "kns8.cnki.net"}
            or url.path.casefold() != "/kcms2/article/abstract"
            or [key for key, _ in parse_qsl(url.query)] != ["v"]):
        return ""
    title, authors = papers.title_key(paper.title), papers.title_key(paper.authors)
    abstract = papers.plain(paper.abstract)
    if not title or (not authors and len(abstract) < 30):
        return ""
    material = json.dumps([title, day, authors, "" if authors else abstract], ensure_ascii=False)
    return "cnki-rss:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _validate_public_host(host):
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("期刊来源必须指向公网地址。")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if not ip.is_global or ip.is_multicast:
        raise ValueError("期刊来源必须指向公网地址。")


def _public_ips(host):
    _validate_public_host(host)
    addresses = {info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    checked = [ipaddress.ip_address(ip) for ip in addresses]
    if not checked or any(not ((ip.is_global and not ip.is_multicast) or (ip in _FAKE_IP_NET)) for ip in checked):
        raise ValueError("期刊来源必须指向公网地址。")
    return sorted(addresses, key=lambda ip: (":" in ip, ip))


def _proxy_for(host):
    proxies = getproxies()
    raw = proxies.get("https") or proxies.get("all")
    if not raw or proxy_bypass(host):
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlsplit(raw)
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        return parsed
    return None


def _connect_addresses(addresses, timeout, source_address):
    last_error = None
    for address in addresses:
        try:
            return socket.create_connection((address, 443), timeout, source_address)
        except OSError as error:
            last_error = error
    raise last_error


def fetch_public(value):
    """Bound downloads and validate the address actually connected to, including redirects."""
    url = public_url(value)
    for hop in range(8):
        for attempt in range(2):
            try:
                with net.request(url, pace=(hop == 0 and attempt == 0)):
                    destination, content = fetch_public_page(url)
                break
            except HTTPError:
                raise
            except (TimeoutError, OSError, http.client.HTTPException):
                if attempt == 0:
                    sleep(1.0)
                    continue
                raise
        if content is not None:
            return destination, content
        url = destination
    raise ValueError("期刊来源重定向次数过多。")


def fetch_public_page(url):
    target = urlsplit(url)
    _validate_public_host(target.hostname)
    proxy = _proxy_for(target.hostname)
    context = net.ssl_context()
    if proxy is not None:
        port = proxy.port or (443 if proxy.scheme == "https" else 80)
        with_connection = http.client.HTTPSConnection(proxy.hostname, port, timeout=15, context=context)
        tunnel_headers = {}
        if proxy.username is not None:
            creds = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}".encode("utf-8")
            tunnel_headers["Proxy-Authorization"] = "Basic " + base64.b64encode(creds).decode("ascii")
        with_connection.set_tunnel(target.hostname, 443, headers=tunnel_headers or None)
    else:
        addresses = _public_ips(target.hostname)
        with_connection = http.client.HTTPSConnection(target.hostname, timeout=15, context=context)
        # Keep the hostname for TLS checks while connecting to a validated address.
        with_connection._create_connection = lambda _address, timeout, source_address: _connect_addresses(
            addresses, timeout, source_address
        )
    try:
        destination = target.path + ("?" + target.query if target.query else "")
        with_connection.request("GET", destination, headers={
            "User-Agent": "JournalDigest/1.0",
            "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/atom+xml,application/xml,text/xml",
            "Accept-Encoding": "identity",
        })
        response = with_connection.getresponse()
        if response.status in {301, 302, 303, 307, 308} and response.getheader("Location"):
            return public_url(urljoin(url, response.getheader("Location"))), None
        if response.status != 200:
            raise HTTPError(url, response.status, response.reason, response.headers, None)
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].lower()
        if content_type and not ("html" in content_type or "xml" in content_type or content_type == "text/plain"):
            raise ValueError("来源没有返回网页或订阅内容。")
        limit = 3_000_000
        content = response.read(limit + 1)
        if len(content) > limit:
            raise ValueError("来源页面超过 3 MB，建议填写期刊卷期页或 RSS。")
        return url, content
    finally:
        with_connection.close()


@dataclass(frozen=True)
class Source:
    kind: str
    url: str

    @property
    def key(self):
        digest = hashlib.sha256(f"{self.kind}\n{self.url}".encode("utf-8")).hexdigest()[:16]
        return "custom-" + digest


@dataclass(frozen=True)
class SourceResult:
    records: dict
    identity: str
    coverage: str


def page_meta(page):
    result = {}
    for meta in page.select("head meta[content]"):
        key = (meta.get("name") or meta.get("property") or "").lower()
        result.setdefault(key, []).append(meta["content"])
    return result


def first(meta, *keys):
    return next((value for key in keys for value in meta.get(key, ()) if value.strip()), "")


def match_journal(title_candidates, issn_candidates, journal):
    ids = {code.upper() for value in issn_candidates for code in ISSN.findall(value)}
    expected = set(journal.issns)
    if ids:
        if expected & ids:
            return "页面 ISSN 匹配"
        raise ValueError("页面标示的 ISSN 与所选期刊不一致。")
    names = {papers.title_key(value) for value in (journal.title, *journal.aliases)}
    titles = [re.sub(r"[\s\-–—|]+(?:CNKI|最新一期|当期目录|过刊浏览|期刊官网|中国社会科学网)$", "", value, flags=re.I)
              for value in title_candidates]
    if names.intersection(papers.title_key(title) for title in titles if title):
        return "页面刊名匹配"
    raise ValueError("页面上的刊名或 ISSN 无法与名录核对。可改用期刊卷期页或 RSS。")


def doi_value(*values):
    for value in values:
        doi = papers.identifier(value)
        if DOI.fullmatch(doi):
            return doi
    return ""


def channel_items(data):
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise ValueError("链接没有返回可解析的 RSS 或 Atom。") from error
    if root.tag.rsplit("}", 1)[-1] == "rss":
        channel = root.find("channel")
        if channel is not None:
            return channel, channel.findall("item")
    if root.tag.rsplit("}", 1)[-1] == "feed":
        return root, [node for node in root if node.tag.rsplit("}", 1)[-1] == "entry"]
    raise ValueError("链接没有返回 RSS 或 Atom 订阅。")


def feed_date(value):
    if not value:
        return ""
    try:
        stamp = parsedate_to_datetime(value)
        return stamp.astimezone(BEIJING).date().isoformat() if stamp.tzinfo else ""
    except (ValueError, TypeError):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo:
                return stamp.astimezone(BEIJING).date().isoformat()
        except ValueError:
            pass
        return papers.calendar_date(value)


def read_feed(data, base, journal):
    channel, articles = channel_items(data)
    identity = match_journal(papers.xml_fields(channel, "title"), papers.xml_fields(channel, "issn"), journal)
    records = {}
    for node in articles:
        text = lambda name: papers.first_xml(node, name)
        title = papers.plain(text("title"))
        url = text("link") or next((item.get("href", "") for item in node
                                    if item.tag.rsplit("}", 1)[-1] == "link" and item.get("rel", "alternate") == "alternate"), "")
        url = urljoin(base, url) if url else ""
        ident = article_url(url)
        doi = doi_value(text("doi"), text("identifier"), url)
        if not title or papers.journal_notice(title) or not (ident or doi):
            continue
        explicit = papers.plain(text("abstract"))
        teaser = papers.plain(text("description") or text("summary")) if not explicit else ""
        authors = papers.xml_fields(node, "creator") or papers.xml_fields(node, "author")
        if not authors:
            authors = [child.text for item in node if item.tag.rsplit("}", 1)[-1] == "author"
                       for child in item if child.tag.rsplit("}", 1)[-1] == "name" and child.text]
        published = text("pubDate") or text("published") or text("date")
        record = papers.Paper(doi, title, ", ".join(papers.plain(author) for author in authors),
                              abstract=explicit or teaser,
                              abstract_source="期刊 RSS" if explicit else "期刊 RSS 简介" if teaser else "",
                              publisher_url=url if ident else "", identity_source="期刊 RSS",
                              source_id=ident, rss_date=feed_date(published), feed_source="期刊 RSS",
                              abstract_kind="full" if explicit else "snippet" if teaser else "")
        papers.add_feed_record(records, papers.normalize_paper(record))
    if not records:
        raise ValueError("订阅没有可核验的文章条目。")
    return SourceResult(records, identity, "snapshot")


def article_metadata(page, url):
    """Extract explicit citation fields. Generic page descriptions are not counted as abstracts."""
    meta = page_meta(page)
    data = {}
    for node in page.select('script[type="application/ld+json"]'):
        try:
            raw = json.loads(node.string or "")
        except (ValueError, TypeError):
            continue
        entries = raw if isinstance(raw, list) else raw.get("@graph", [raw]) if isinstance(raw, dict) else []
        recognized = {"ScholarlyArticle", "MedicalScholarlyArticle", "Article", "NewsArticle"}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kinds = entry.get("@type") or []
            if isinstance(kinds, str):
                kinds = [kinds]
            elif not isinstance(kinds, list):
                kinds = []
            if recognized.intersection(kind for kind in kinds if isinstance(kind, str)):
                data = entry
                break
        if data:
            break
    def string(value):
        return value if isinstance(value, str) else ""
    heading = page.select_one("main h1, article h1, .article-title, .article_title, h1.c-article-title, h1#activity-name")
    title = first(meta, "citation_title", "dc.title") or string(data.get("headline") or data.get("name"))
    title = papers.plain(title or (heading.get_text(" ", strip=True) if heading else ""))
    ident = data.get("identifier")
    data_doi = string(ident.get("value")) if isinstance(ident, dict) else string(ident)
    doi = doi_value(first(meta, "citation_doi", "dc.identifier", "dc.identifier.doi"), data_doi, url)
    author = data.get("author") or []
    authors = meta.get("citation_author") or meta.get("dc.creator") or [
        string(a.get("name")) if isinstance(a, dict) else string(a) for a in (author if isinstance(author, list) else [author])
    ]
    if not any(authors) and urlsplit(url).hostname in {"www.cssn.cn", "cssn.cn", "sscp.cssn.cn"}:
        authors = meta.get("author", [])
    abstract = first(meta, "citation_abstract", "bepress_citation_abstract", "prism.abstract") or string(data.get("abstract"))
    if not abstract:
        block = page.select_one(
            "#Abs1-content, #abstract-content, #abstracts .abstract.author, #abstracts .abstract, "
            "#abstract, #abstract1, .abstractSection, .abstractSectionText, .j-abstract, "
            "section[aria-label='Abstract'], .article-section__abstract, section.abstract"
        )
        if block:
            abstract = block.get_text(" ", strip=True)
        elif urlsplit(url).hostname in {"www.cssn.cn", "cssn.cn", "sscp.cssn.cn"}:
            for para in page.select(".TRS_Editor p, .article-content p, article p"):
                text = para.get_text(" ", strip=True)
                if re.match(r"^(?:[【［\[]\s*)?(?:摘\s*要|内容提要)\s*(?:[】］\]:：])", text):
                    abstract = text
                    break
    abstract = re.sub(
        r"^(?:Abstract\b|[【［\[]?\s*(?:摘\s*要|内容提要))(?:\s*[】］\]])?\s*[:：]?\s*",
        "", papers.plain(abstract), flags=re.I,
    )
    online = papers.calendar_date(first(meta, "citation_online_date", "prism.onlinepublicationdate"))
    host = urlsplit(url).hostname
    if not online and (host == "www.nature.com" or host == "www.sciencedirect.com"):
        online = papers.calendar_date(first(meta, "article:published_time") or string(data.get("datePublished")))
    issue = papers.calendar_date(first(meta, "citation_print_date", "citation_issue_date"))
    published = papers.calendar_date(first(meta, "citation_publication_date", "prism.publicationdate",
                                           "dc.date.issued", "dcterms.issued") or string(data.get("datePublished")))
    source = "中国社会科学网文章页" if host in {"www.cssn.cn", "cssn.cn", "sscp.cssn.cn"} else "出版商文章页"
    detected = papers.access.publisher(data, first(meta, "dc.rights", "dcterms.license", "citation_license"), url)
    return papers.Paper(
        doi, title, ", ".join(dict.fromkeys(papers.plain(name) for name in authors if name)),
        abstract=abstract if len(abstract) >= 30 else "", abstract_source=source if len(abstract) >= 30 else "",
        publisher_url=url, identity_source=source, online_date=online,
        online_source=source + "在线发表日" if online else "", issue_date=issue,
        issue_source=source + "刊期" if issue else "",
        post_date=published, post_source=source + "发表日期" if published else "",
        volume=first(meta, "citation_volume"), issue=first(meta, "citation_issue"),
        abstract_kind=("snippet" if abstract.endswith(("…", "...")) else "full") if len(abstract) >= 30 else "",
        access=detected, language=first(meta, "citation_language", "dc.language"),
    )


def archive_covers(issue_dates, start, end):
    """Extend a dated public index only while its publication cadence is still plausible."""
    today = datetime.now(BEIJING).date()
    dates = sorted({day for day in issue_dates if day <= today})
    if not dates or dates[0] > start or end > today:
        return False
    latest = dates[-1]
    if latest >= end:
        return True
    if len(dates) < 2:
        return False
    cadence = latest - dates[-2]
    return cadence <= timedelta(days=62) and today - latest <= cadence


def read_website(data, base, journal, start, end, *, test=False):
    page = BeautifulSoup(data, "lxml")
    meta = page_meta(page)
    names = list(meta.get("citation_journal_title", ()))
    names += [node.get_text(" ", strip=True) for node in page.select("head title, h1, .journal-title")[:12]]
    names += [node["alt"] for node in page.select("header img[alt], .logo img[alt]")[:8]]
    identity = match_journal(names, meta.get("citation_issn", []) + meta.get("prism.issn", []), journal)
    records = {}
    coverage = "snapshot"
    window = []
    for node in page.select(".gk_qi"):
        day = re.search(r"\d{4}-\d{2}-\d{2}", node.get_text(" ", strip=True))
        anchor = node.select_one('a[href*="/CN/Y"][href*="/V"][href*="/I"]')
        if day and anchor:
            url = urljoin(base, anchor["href"])
            if urlsplit(url).hostname == urlsplit(base).hostname:
                try:
                    window.append((date.fromisoformat(day.group()), url))
                except ValueError:
                    continue
    if window:
        window.sort(reverse=True)
        if archive_covers((stamp for stamp, _ in window), start, end):
            coverage = "window"
        selected = window[:1] if test else [(stamp, url) for stamp, url in window if start <= stamp <= end]
        for stamp, url in selected:
            final, body = fetch_public(url)
            rows, _ = papers.geog_issue_rows(BeautifulSoup(body, "lxml"), final)
            if any(row.issue_date != stamp.isoformat() for row in rows.values()):
                raise ValueError("过刊目录与卷期页给出的日期不一致。")
            records.update(rows)
    elif page.select_one(".article-l .j-title-1") and "刊出日期" in page.get_text(" ", strip=True):
        records, _ = papers.geog_issue_rows(page, base)
    else:
        for link in page.select("link[rel='alternate'][type][href]"):
            if link["type"] in {"application/rss+xml", "application/atom+xml"}:
                url = urljoin(base, link["href"])
                final, body = fetch_public(url)
                return read_feed(body, final, journal)
        for anchor in page.select("a[href]"):
            if anchor.get_text(" ", strip=True) in {"当期目录", "当期", "最新一期", "当前期", "Current issue"}:
                url = urljoin(base, anchor["href"])
                if url != base and urlsplit(url).hostname == urlsplit(base).hostname:
                    final, body = fetch_public(url)
                    issue = BeautifulSoup(body, "lxml")
                    if issue.select_one(".article-l .j-title-1"):
                        records, _ = papers.geog_issue_rows(issue, final)
                        break
        if not records:
            raise ValueError("官网未公开可识别的卷期条目或 RSS。请填写具体卷期页或订阅链接。")
    return SourceResult(records, identity, coverage)


def read_source(config, journal, start, end, *, test=False):
    if config.kind == "website" and "1002-4921" in journal.issns:
        # The public Chinese Social Sciences Network journal section has its own issue index.
        import journal_chinese
        if config.url.rstrip("/") == journal_chinese.CSSN_ISSUES.rstrip("/"):
            records = journal_chinese.cssn_articles(start if not test else end - timedelta(days=120), end)
            return SourceResult(records, "中国社会科学网期刊栏目与刊号匹配", "snapshot")
    endpoint, data = fetch_public(config.url)
    if config.kind == "rss":
        return read_feed(data, endpoint, journal)
    return read_website(data, endpoint, journal, start, end, test=test)


def candidate_url(paper):
    doi = paper.doi
    if re.fullmatch(r"10\.1038/s\d+-[\w-]+", doi):
        return "https://www.nature.com/articles/" + doi.split("/", 1)[1]
    if doi.startswith("10.1287/mnsc"):
        return "https://pubsonline.informs.org/doi/abs/" + doi
    if re.fullmatch(r"S[0-9A-Z]{16,18}", paper.pii) and doi.startswith("10.1016/"):
        return "https://www.sciencedirect.com/science/article/pii/" + paper.pii
    return paper.publisher_url or ("https://doi.org/" + doi if DOI.fullmatch(doi) else "")


def verified_page(paper, url):
    endpoint, body = fetch_public(url)
    if urlsplit(endpoint).hostname == "idp.nature.com":
        return None, "unavailable"
    found = article_metadata(BeautifulSoup(body, "lxml"), endpoint)
    if found.doi and paper.doi:
        matched = found.doi == paper.doi
    else:
        matched = bool(found.title and papers.title_key(found.title) == papers.title_key(paper.title))
    return (found, "" if found.abstract else "not_exposed") if matched else (None, "unverified")


def article_candidates(paper):
    links = []
    for address in (candidate_url(paper), paper.open_landing_url):
        try:
            url = public_url(address)
        except (TypeError, ValueError):
            continue
        if url not in links:
            links.append(url)
    return links


def needs_date_check(paper):
    return (papers.index_only(paper) or bool(paper.issue_date and not paper.online_date)
            or bool(not paper.date and (paper.feed_source or paper.registry_date)))


def needs_article_check(paper):
    return (not papers.VIRAL_MECHANISM.search(paper.title) and not papers.journal_notice(paper.title)
            and (papers.abstract_rank(paper) < 3 or not paper.authors or needs_date_check(paper)))


def enrich(records, stamp, *, total=24, per_host=6, blocked_hosts=(), blockages=None, queue_managed=False):
    """Check article pages under a shared request and per-host budget."""
    attempted = Counter()
    blocked = set(blocked_hosts)
    enriched = 0
    cutoff = (datetime.fromisoformat(stamp) - timedelta(days=2)).isoformat()
    for paper in records:
        if not needs_article_check(paper):
            continue
        if not queue_managed and paper.abstract_checked_at > cutoff:
            continue
        links = article_candidates(paper)
        if not links:
            paper.abstract_status = "no_link"
            continue
        before = papers.abstract_rank(paper)
        for index, url in enumerate(links):
            host = urlsplit(url).hostname
            if host in blocked:
                paper.abstract_status = paper.abstract_status or "unavailable"
                continue
            if attempted[host] >= per_host or attempted.total() >= total:
                paper.abstract_status = paper.abstract_status or "deferred"
                continue
            attempted[host] += 1
            previous_check = paper.abstract_checked_at
            paper.abstract_checked_at = stamp
            try:
                found, reason = verified_page(paper, url)
            except net.Deferred:
                attempted[host] -= 1
                paper.abstract_checked_at = previous_check
                blocked.add(host)
                continue
            except HTTPError as exc:
                found, reason = None, "unavailable"
                if exc.code in {401, 403, 429}:
                    rejected = urlsplit(exc.url or url).hostname or host
                    blocked.add(rejected)
                    if blockages is not None:
                        blockages[rejected] = exc.code
            except (ValueError, TypeError, OSError, http.client.HTTPException):
                found, reason = None, "unavailable"
            paper.abstract_status = reason
            if found is None:
                continue
            if index and found.abstract:
                found.abstract_source = "公开馆藏文章页"
            papers.merge_abstract(paper, found)
            paper.access = papers.access.prefer(paper.access, found.access)
            paper.authors = paper.authors or found.authors
            paper.doi = paper.doi or found.doi
            for kind in ("online", "issue"):
                value = getattr(found, kind + "_date")
                if value:
                    setattr(paper, kind + "_date", value)
                    setattr(paper, kind + "_source", getattr(found, kind + "_source"))
            if index == 0 and not paper.post_date and found.post_date:
                paper.post_date, paper.post_source = found.post_date, found.post_source
            paper.volume = paper.volume or found.volume
            paper.issue = paper.issue or found.issue
            papers.normalize_paper(paper)
            if papers.abstract_rank(paper) >= 3:
                paper.abstract_status = ""
                if paper.authors and not needs_date_check(paper):
                    break
        enriched += before < 3 <= papers.abstract_rank(paper)
    return attempted.total(), enriched
