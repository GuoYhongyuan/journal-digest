"""Published NBER Working Papers metadata, independent of journal-article indexes."""

import csv
import gzip
import io
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from time import time
from urllib.request import Request, urlopen

import journal_monitor_pilot as papers
import journal_net as net
from journal_web_sources import SourceResult, doi_value

ISSN = "0898-2937"
INFO = "https://www.nber.org/research/data/nber-working-papers-and-chapters-metadata"
DATA = "https://data.nber.org/nber_paper_chapter_metadata/tsv/"
LABEL = "NBER 官方工作论文元数据"
NUMBER = re.compile(r"w\d{4,6}")


@contextmanager
def official_text(filename):
    request = Request(DATA + filename, headers={
        "User-Agent": "JournalDigest/1.0", "Accept-Encoding": "gzip",
    })
    with net.request(request.full_url), urlopen(request, timeout=35, context=net.ssl_context()) as response:
        stream = gzip.GzipFile(fileobj=response) if response.headers.get("Content-Encoding") == "gzip" else response
        with io.TextIOWrapper(stream, encoding="utf-8-sig", newline="") as text:
            yield text


@lru_cache(maxsize=1)
def references(_refresh_bucket):
    with official_text("ref.tsv") as stream:
        rows = csv.DictReader(stream, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not {"paper", "author", "title", "issue_date", "doi"}.issubset(rows.fieldnames or ()):
            raise ValueError("NBER 参考表表头已变化。")
        result = []
        for number, row in enumerate(rows, 1):
            if number > 150_000:
                raise ValueError("NBER 参考表行数超过预期上限。")
            ident = row["paper"] or ""
            if NUMBER.fullmatch(ident):
                issue = papers.calendar_date(row["issue_date"])
                title = papers.plain(row["title"])
                if title and issue:
                    result.append((ident, issue, title, row["author"], row["doi"]))
    if not result:
        raise ValueError("NBER 参考表中没有带完整日期的工作论文。")
    return result


def official_abstracts(wanted):
    found = {}
    with official_text("abs.tsv") as stream:
        if stream.readline().rstrip("\r\n").split("\t")[:2] != ["paper", "abstract"]:
            raise ValueError("NBER 摘要表表头已变化。")
        for number, line in enumerate(stream, 1):
            if number > 150_000 or len(line) > 600_000:
                raise ValueError("NBER 摘要表超出预期上限。")
            ident, _, abstract = line.rstrip("\r\n").partition("\t")
            if ident in wanted and abstract not in {"NULL", ""}:
                found[ident] = papers.plain(abstract)
                if found.keys() >= wanted:
                    break
    return found


def collect(start, end):
    first, last = start.isoformat(), end.isoformat()
    rows = references(int(time() // 1800))
    selected = [row for row in rows if first <= row[1] <= last]
    abstracts = {}
    if selected:
        try:
            abstracts = official_abstracts({row[0] for row in selected if not papers.VIRAL_MECHANISM.search(row[2])})
        except (OSError, ValueError, EOFError):
            # Titles and dates remain usable if the separate abstracts table is unavailable.
            pass
    records = {}
    for ident, issue, title, author, doi in selected:
        abstract = abstracts.get(ident, "")
        doi = doi_value(doi)
        record = papers.normalize_paper(papers.Paper(
            doi, title, papers.plain(author) if author != "NULL" else "",
            abstract=abstract, abstract_source=LABEL if abstract else "",
            publisher_url=f"https://www.nber.org/papers/{ident}", identity_source=LABEL,
            article_type="Working paper", source_id=f"nber:{ident}",
            post_date=issue, post_source="NBER 官方工作论文发布日",
            abstract_kind="full" if abstract else "",
        ))
        papers.add_feed_record(records, record)
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    earliest = min(row[1] for row in rows)
    latest = max((row[1] for row in rows if row[1] <= today), default="")
    expected = (end - timedelta(days=end.weekday())).isoformat()
    coverage = "window" if earliest <= first and latest >= expected else "snapshot"
    return SourceResult(records, LABEL, coverage)
