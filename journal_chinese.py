"""Official public issue sources for Chinese-language journals."""

import json
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

import journal_monitor_pilot as sources
from journal_web_sources import article_url


def _directory_archives():
    path = Path(__file__).with_name("journal_cn_directory.json")
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    archives = {}
    for item in payload.get("journals", ()):
        url = (item.get("archive_url") or "").strip()
        issn = (item.get("issn") or "").replace("-", "").strip().lower()
        if url and issn:
            archives[f"issn-{issn}"] = url
    return archives


ISSUE_ARCHIVES = {
    "issn-10000585": "https://www.dlyj.ac.cn/CN/archive_by_issues",
    "issn-10008462": "https://www.jjdl.com.cn/CN/archive_by_issues",
    "issn-10077588": "https://www.resci.cn/CN/archive_by_issues",
    "issn-10003037": "https://www.jnr.ac.cn/CN/archive_by_issues",
    **_directory_archives(),
}
CSSN_ISSUES = "https://www.cssn.cn/dkzgxp/zgxp_zgshkx/"
CSSN_LATEST = "https://ncpssd.cn/journal/details?gch=81908X&langType=1&nav=1"
CSSN_DATE_SOURCE = "中国社会科学网文章发布日"


def cssn_articles(start, end):
    """Track dated article posts in the journal's own section, including posts for earlier issues."""
    floor = start - timedelta(days=120)
    month = end.replace(day=1)
    papers = {}
    checked_issues = 0
    while month >= floor.replace(day=1):
        issue_url = urljoin(CSSN_ISSUES, f"sk{month:%Y%m}/")
        try:
            page = BeautifulSoup(sources.fetch(issue_url), "lxml")
        except HTTPError as error:
            if error.code != 404:
                raise
        else:
            listing = page.select_one(".list_text_content ol#div")
            label = f"{month.year}年第{month.month}期"
            if listing is None or not page.title or label not in page.title.get_text():
                raise ValueError("中国社会科学网期刊栏目结构或期号有变化。")
            checked_issues += 1
            for row in listing.find_all("li", recursive=False):
                stamp, anchor = row.find("span"), row.find("a", href=True)
                if stamp is None or anchor is None:
                    continue
                title = anchor.get_text(" ", strip=True)
                if not title or re.match(r"^《中国社会科学》\s*\d{4}年第\d+期目录", title):
                    continue
                raw_date = stamp.get_text(" ", strip=True)
                date_match = re.search(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", raw_date)
                iso = sources.calendar_date(date_match.group() if date_match else raw_date)
                if not iso:
                    continue
                published = date.fromisoformat(iso)
                if not start <= published <= end:
                    continue
                url = urljoin(issue_url, anchor["href"])
                target = urlsplit(url)
                if target.scheme != "https" or target.hostname not in {"www.cssn.cn", "cssn.cn", "mp.weixin.qq.com"}:
                    continue
                identity = article_url(url)
                if not identity:
                    continue
                paper = sources.Paper("", title, "", published.isoformat(), CSSN_DATE_SOURCE,
                                      publisher_url=url, identity_source="中国社会科学网",
                                      article_type=label, source_id=identity,
                                      post_date=published.isoformat(), post_source=CSSN_DATE_SOURCE,
                                      issue=str(month.month))
                previous = papers.get(identity)
                if previous is None or paper.date < previous.date:
                    papers[identity] = paper
        month = (month - timedelta(days=1)).replace(day=1)
    if not checked_issues:
        raise ValueError("在已探测月份内未找到可核验的《中国社会科学》期刊栏目。")
    return papers
