"""Collect journal metadata and publish a weekly digest without a model API."""

import argparse
import json
import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
from http.client import HTTPException
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import monotonic, sleep
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

import journal_catalog as catalog
import journal_abstract_queue as abstract_queue
import journal_access as access
import journal_chinese as chinese
import journal_cnki_rss as cnki_rss
import journal_monitor_pilot as sources
import journal_net as net
import journal_nber as nber
import journal_store as store
import journal_web_sources as web

BEIJING = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
DEFAULT_STATE = ROOT / "周报运行"
BUILT_IN_NOTES = {
    "management": "在线发表日，合并 INFORMS RSS 与 Crossref。",
    "cities": "优先采用网络首发日。索引日期待核，只有 DOI 登记日的条目另列。",
    "nature": "以在线发表日为优先口径，收录已识别的研究类候选和综述。",
    "geography": "官网正式卷期的刊出日期。",
    **dict.fromkeys(chinese.ISSUE_ARCHIVES, "按期刊官网卷期刊出日统计。"),
    "issn-10024921": "中国社会科学网公开文章的发布日，与纸刊日期可能不同。",
}
GENERIC_NOTE = "优先采用可核验的网络首发日，其次为正式刊期、来源发布日或标为待核的索引日期。"
PUBLISHED_SUNDAY = time(19, 0)
DAILY_AT = time(18, 30)
DAILY_WINDOW = 21
DAILY_REUSE_MAX_AGE = timedelta(hours=2)
DAY = timedelta(days=1)
LOG = logging.getLogger("journal.scheduler")
ISSUE_PATTERN = re.compile(r"/CN/Y\d{4}/V\d+/I[^/\s?]+$")
WEEK_NAME = re.compile(r"weekly-(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.html")
POINTER_NAME = re.compile(r"(weekly|preview)-(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.html")


class Check(NamedTuple):
    data: dict
    count: int
    error: str = ""
    coverage: str = "window"
    retry_at: str = ""
    attempted: bool = True


def dates_for_report(now, mode, manual_end):
    today = now.date()
    if mode == "preview":
        return today - timedelta(days=1)
    if manual_end:
        if manual_end >= today or manual_end.weekday() != 5:
            raise ValueError("手动周报的截止日必须是已结束的周六。")
        return manual_end
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    if sunday == today and now.time() < PUBLISHED_SUNDAY:
        sunday -= timedelta(days=7)
    return sunday - timedelta(days=1)


def openalex_range(issn, start, end):
    # The anonymous API serves one page. Divide at a calendar boundary if the result count exceeds it.
    try:
        return sources.openalex(issn, start.isoformat(), end.isoformat())
    except ValueError as error:
        if "one page" not in str(error):
            raise
        if start >= end:
            records = {}
            expected = received = 0
            for page in range(1, 51):
                part, raw_count, total = sources.openalex_page(issn, start.isoformat(), end.isoformat(), page=page)
                records.update(part)
                received += raw_count
                expected = max(expected, total)
                if received >= expected:
                    return records
                if raw_count < 200:
                    raise ValueError(f"OpenAlex 分页提前结束，仅返回 {received}/{expected} 条原始记录。") from error
            raise ValueError("OpenAlex 查询达到分页上限，无法确认查询覆盖范围。") from error
        middle = start + (end - start) // 2
        left = openalex_range(issn, start, middle)
        right = openalex_range(issn, middle + timedelta(days=1), end)
        return left | right


def generic_openalex(issns, start, end):
    papers = {}
    for issn in issns:
        rows = openalex_range(issn, start, end)
        for doi, work in rows.items():
            if doi in papers or work.get("type") not in {"article", "review"}:
                continue
            title = sources.plain(work.get("title"))
            published = work.get("publication_date") or ""
            if not title or not sources.in_window(published, start.isoformat(), end.isoformat()):
                continue
            abstract = sources.oa_abstract(work)
            location = work.get("primary_location") or {}
            papers[doi] = sources.normalize_paper(sources.Paper(
                doi, title, sources.oa_authors(work), published, "OpenAlex 发表日，待出版社核对",
                abstract, "OpenAlex" if abstract else "",
                publisher_url=location.get("landing_page_url") or "", identity_source="OpenAlex",
                open_landing_url=(work.get("best_oa_location") or {}).get("landing_page_url") or "",
                access=access.openalex(work), language=work.get("language") or "",
            ))
    return papers


def geog_issues(start, end, archive_url=sources.GEOG_ARCHIVE):
    page = BeautifulSoup(sources.fetch(archive_url), "lxml")
    archive_host = urlsplit(archive_url).hostname
    dated = {}
    for entry in page.select(".gk_qi"):
        publication = re.search(r"\b\d{4}-\d{2}-\d{2}\b", entry.get_text(" ", strip=True))
        link = next((a for a in entry.select("a[href]") if ISSUE_PATTERN.search(a["href"])), None)
        if publication and link:
            url = urljoin(archive_url, link["href"])
            if urlsplit(url).hostname != archive_host or urlsplit(url).scheme != "https":
                raise ValueError("期刊过刊目录返回了意外域名。")
            dated[url] = date.fromisoformat(publication.group())
    if not dated:
        raise ValueError("期刊过刊目录缺少带日期的卷期链接。")
    papers = {}
    for url, issue_date in dated.items():
        if start <= issue_date <= end:
            issue, _ = sources.geog_papers(url)
            if any(p.date != issue_date.isoformat() for p in issue.values()):
                raise ValueError("期刊过刊日期和当期日期不一致。")
            overlap = set(papers) & set(issue)
            if overlap:
                raise ValueError("期刊同一 DOI 出现在多个已收录卷期。")
            papers.update(issue)
    covered = web.archive_covers(dated.values(), start, end)
    return web.SourceResult(papers, "期刊官网卷期目录", "window" if covered else "snapshot")


def epmc_query(start, end):
    return f"ISSN:1476-4687 AND FIRST_PDATE:[{start} TO {end}] AND SRC:MED"


def europe_pmc_range(start, end):
    rows = {}
    cursor = start
    while cursor <= end:
        right = min(cursor + timedelta(days=3), end)
        part = sources.europe_pmc(epmc_query(cursor, right))
        rows.update(part)
        cursor = right + timedelta(days=1)
    return rows


def source_groups(start, end, journals):
    a, b = start.isoformat(), end.isoformat()
    keys = {journal.key for journal in journals}
    providers = [
        {
            "management.crossref": lambda: sources.crossref("1526-5501", "online-pub-date", a, b, 1000),
            "nature.crossref": lambda: sources.crossref("1476-4687", "online-pub-date", a, b, 1000),
            "cities.crossref": lambda: sources.crossref("0264-2751", "created-date", a, b, 1000),
        },
        {
            "cities.openalex": lambda: openalex_range("0264-2751", start, end),
            "nature.openalex": lambda: openalex_range("1476-4687", start, end),
        },
        {"nature.europepmc": lambda: europe_pmc_range(start, end)},
        {
            "management.rss": lambda: sources.identified_feed(sources.INFORMS),
            "nature.rss": lambda: sources.identified_feed(sources.NATURE),
            "cities.rss": sources.cities_feed,
        },
        {"geography.archive": lambda: geog_issues(start, end)},
        {f"{key}.archive": (lambda url=url: geog_issues(start, end, url))
         for key, url in chinese.ISSUE_ARCHIVES.items()},
        {"issn-10024921.archive": lambda: web.SourceResult(chinese.cssn_articles(start, end), "中国社会科学网", "snapshot")},
    ]

    providers = [{name: fetch for name, fetch in group.items() if name.split(".", 1)[0] in keys}
                 for group in providers]
    extra = {}
    for journal in journals:
        if nber.ISSN in journal.issns:
            extra[f"{journal.key}.nber"] = lambda: nber.collect(start, end)
        elif journal.rss_code:
            entry = catalog.with_chinese_title(journal)
            extra[f"{journal.key}.cnki_rss"] = (
                lambda entry=entry: cnki_rss.feed_papers(entry.rss_code, (entry.title, *entry.aliases))
            )
        elif journal.indexed and journal.key not in catalog.BUILT_IN_KEYS and journal.key not in catalog.LOCAL_SOURCE_LABELS:
            providers[0][f"{journal.key}.crossref"] = (
                lambda issns=journal.issns: catalog.crossref_papers(issns, start, end)
            )
            providers[0][f"{journal.key}.crossref_created"] = (
                lambda issns=journal.issns: catalog.crossref_registration(issns, start, end)
            )
            providers[1][f"{journal.key}.openalex"] = (
                lambda issns=journal.issns: generic_openalex(issns, start, end)
            )
        entry = catalog.with_chinese_title(journal)
        for config in entry.web_sources:
            extra[f"{journal.key}.{config.key}"] = (
                lambda config=config, entry=entry: web.read_source(config, entry, start, end)
            )

    if extra:
        providers.append(extra)
    return providers


def check_sources(start, end, journals, *, only=None, pacer, ignore_source_backoff=False):
    results = {}
    for group in source_groups(start, end, journals):
        for name, fetch in group.items():
            if only is not None and name not in only:
                continue
            coverage = store.source_coverage(name, {"policy": store.COVERAGE_POLICY})
            key = f"source:{name}"
            if not ignore_source_backoff and (retry_at := pacer.until(key)):
                results[name] = Check({}, 0, "来源暂缓，届期后可再检查", coverage, retry_at, False)
                continue
            try:
                data = fetch()
                if isinstance(data, web.SourceResult):
                    coverage = data.coverage
                    data = data.records
                results[name] = Check(data, len(data), coverage=coverage)
                pacer.clear(key)
            except net.Deferred as error:
                results[name] = Check({}, 0, str(error), coverage, error.until, False)
            except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
                retry_at = ""
                if isinstance(error, HTTPError):
                    retry_at = pacer.until(f"host:{urlsplit(error.url or '').hostname}")
                if not retry_at:
                    retry_at = pacer.failure(key, type(error).__name__)
                message = re.sub(r"\s+", " ", str(error))[:180]
                results[name] = Check({}, 0, f"{type(error).__name__}: {message}", coverage, retry_at)
    return results


def _compatible_title(first, second):
    left, right = sources.title_key(first.title), sources.title_key(second.title)
    return not left or not right or left == right


def normalized_papers(checks, start, end, journals):
    data = {key: result.data for key, result in checks.items()}
    def get(name):
        return data.get(name, {})
    a, b = start.isoformat(), end.isoformat()
    by_journal, counts = {}, {}
    for journal in journals:
        key = journal.key
        stats = {}
        if key == "management":
            papers = sources.management(get("management.crossref"), get("management.rss"), stats, a, b)
            counts["Management Science RSS 与 Crossref 共有 DOI"] = stats["intersection"]
        elif key == "nature":
            papers = sources.nature(get("nature.crossref"), get("nature.rss"), get("nature.openalex"),
                                   get("nature.europepmc"), stats, a, b)
            counts["Nature RSS 研究类候选匹配"] = stats["rss_matched"]
        elif key == "cities":
            dated, pending = sources.cities(get("cities.crossref"), get("cities.openalex"), get("cities.rss"), stats)
            counts["Cities 出版社 RSS 匹配"] = stats["rss_matched"]
            papers = pending | dated
            candidates = sources.cities_rss_candidates(get("cities.rss"), papers)
            counts["Cities 出版社 RSS 待核候选"] = len(candidates)
            papers.update(candidates)
        elif key == "geography" or key in catalog.LOCAL_SOURCE_LABELS:
            papers = dict(get(f"{key}.archive"))
        elif nber.ISSN in journal.issns:
            papers = dict(get(f"{key}.nber"))
        else:
            crossref = dict(get(f"{key}.crossref"))
            for doi, paper in get(f"{key}.crossref_created").items():
                if doi in crossref:
                    if _compatible_title(crossref[doi], paper):
                        store.merge(crossref[doi], paper)
                    else:
                        crossref[doi].identity_note = sources.IDENTITY_CONFLICT
                else:
                    crossref[doi] = paper
            indexed = get(f"{key}.openalex")
            for doi, paper in crossref.items():
                supplemental = indexed.get(doi)
                if supplemental is not None:
                    if _compatible_title(paper, supplemental):
                        store.merge(paper, supplemental)
                    else:
                        paper.identity_note = sources.IDENTITY_CONFLICT
            papers = indexed | crossref
        for extra in (get(f"{key}.cnki_rss"), *(get(f"{key}.{config.key}") for config in journal.web_sources)):
            for ident, paper in extra.items():
                if ident in papers and sources.title_key(papers[ident].title) == sources.title_key(paper.title):
                    store.merge(papers[ident], paper)
                else:
                    sources.add_feed_record(papers, paper)
        for identity, paper in papers.items():
            valid_identity = web.DOI.fullmatch(paper.doi) if paper.doi else paper.source_id
            if not valid_identity or identity != paper.key or not paper.title:
                raise ValueError(f"{key} 返回无效记录标识或空题名。")
            sources.normalize_paper(paper)
        by_journal[key] = papers
    return by_journal, counts


def checks_by_journal(checks, key):
    return {name: check for name, check in checks.items() if name.split(".", 1)[0] == key}


def rolling_checks(state, end):
    """Latest outcome per source for the rolling three-week collection."""
    path = state / store.DB_NAME
    if not path.is_file():
        return {}
    start = end - (DAILY_WINDOW - 1) * DAY
    checks = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
            return {}
        for (raw,) in db.execute("""SELECT checks FROM runs
            WHERE mode IN ('collect','refresh') AND date_start=? AND date_end=? ORDER BY id DESC""",
            (str(start), str(end))):
            for name, result in json.loads(raw).items():
                if not store.needs_coverage_recheck(name, result):
                    checks.setdefault(name, result)
    return checks


@contextmanager
def collection_lock(state, *, timeout=30 * 60):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "collection.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            def lock(acquire):
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def lock(acquire):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN)
        deadline = monotonic() + timeout
        waited = False
        while True:
            try:
                lock(True)
                break
            except OSError as error:
                if error.errno not in {11, 13, 35, 36}:
                    raise
                if monotonic() >= deadline:
                    raise TimeoutError("已有采集任务，等待共享采集队列超时。") from error
                waited = True
                sleep(.25)
        try:
            yield waited
        finally:
            lock(False)


def reusable_checks(state, mode, start, end, names, stamp, waited):
    rolling = mode in {"collect", "refresh"}
    if (not rolling and not waited) or not names or not (state / store.DB_NAME).is_file():
        return {}
    run_time = datetime.fromisoformat(stamp)
    overlap_start = (run_time - timedelta(minutes=10)).isoformat()
    fresh_since = (run_time - DAILY_REUSE_MAX_AGE).isoformat() if mode == "collect" else ""
    earliest = fresh_since if rolling else overlap_start
    cache = {}
    seen = set()
    with closing(sqlite3.connect((state / store.DB_NAME).resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
            return {}
        rows = db.execute("""SELECT started_at,mode,checks FROM runs
            WHERE date_start=? AND date_end=? AND started_at>=?
            ORDER BY id DESC""", (str(start), str(end), earliest))
        for checked_at, saved_mode, raw in rows:
            if rolling and saved_mode not in {"collect", "refresh"} and (not waited or checked_at < overlap_start):
                continue
            for name, check in json.loads(raw).items():
                if name not in names or name in seen:
                    continue
                # A newer failed check must be retried even if an earlier check succeeded.
                if rolling:
                    seen.add(name)
                observed = check.get("reused_from") or checked_at
                if (not check["error"] and not store.needs_coverage_recheck(name, check)
                        and (not fresh_since or observed >= fresh_since)):
                    cache.setdefault(name, (check, observed))
            if names <= (seen if rolling else cache.keys()):
                break
    return cache


def collect_window(state, mode, start, end, stamp, journals, *, only=None, lock_timeout=30 * 60, enrich=None):
    with collection_lock(state, timeout=lock_timeout) as waited:
        with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db:
            store.setup_db(db)
            pacer = net.Pacer(db)
            with net.activate(pacer):
                return collect_locked_window(state, mode, start, end, stamp, journals, only, waited, pacer, enrich=enrich)


def enrich_stored_window(state, start, end, stamp, journals, *, lock_timeout=30 * 60):
    counts = {}
    if not journals:
        return counts
    with collection_lock(state, timeout=lock_timeout):
        with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db:
            store.setup_db(db)
            pacer = net.Pacer(db)
            with net.activate(pacer):
                by_journal = {journal.key: {} for journal in journals}
                cached_access = {}
                if not pacer.until(f"host:{net.OPENALEX}"):
                    cached_access = cached_access_candidates(state, by_journal, start, end)
                    collect_access(state, cached_access, datetime.fromisoformat(stamp).date())
                start_text, end_text = start.isoformat(), end.isoformat()
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    for key, rows in cached_access.items():
                        for paper in rows.values():
                            if paper.access:
                                store.upsert(db, key, paper, stamp, observed=False)
                    abstract_queue.queue_unverified_dates(db, by_journal, start_text, end_text, stamp)
                queue_stamp = datetime.now(BEIJING).isoformat()
                checked, recovered = abstract_queue.work(db, by_journal, queue_stamp, limit=24)
                counts["公开文章页已检查"] = checked
                counts["从公开文章页补到摘要"] = recovered
    return counts


def collect_access(state, by_journal, day):
    """Try a bounded DOI lookup for records whose main sources supplied no access decision."""
    candidates = [paper for rows in by_journal.values() for paper in rows.values()
                  if paper.doi and not paper.access and access.english(paper.title, paper.language)]
    if not candidates:
        return
    known = set()
    database = state / store.DB_NAME
    if database.is_file():
        cutoff = (day - 14 * DAY).isoformat()
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            known = {key for (key,) in db.execute("""
                SELECT doi FROM papers WHERE json_extract(payload, '$.access.status') IS NOT NULL
                AND (json_extract(payload, '$.access.source') != 'OpenAlex'
                     OR json_extract(payload, '$.access.checked') >= ?)""", (cutoff,))}
    ordered = sorted(candidates, key=lambda paper: (paper.date or paper.registry_date, paper.doi), reverse=True)
    pending = list(dict.fromkeys(paper.doi for paper in ordered if paper.doi not in known))
    selected = pending[:40]
    older = pending[40:]
    if older:
        offset = (day.toordinal() * 40) % len(older)
        selected += (older[offset:] + older[:offset])[:40]
    evidence = {}
    try:
        for doi, item in access.doi_batch(sources.fetch_json, selected):
            evidence[doi] = item
    except (OSError, ValueError, TypeError, KeyError, AttributeError, HTTPException) as exc:
        LOG.info("OpenAlex OA 补查暂不可用：%s %s", type(exc).__name__, getattr(exc, "code", ""))
    for paper in candidates:
        if paper.doi in evidence:
            paper.access = evidence[paper.doi]


def cached_access_candidates(state, by_journal, start, end):
    with closing(sqlite3.connect((state / store.DB_NAME).resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=5)) as db:
        dated, pending = store.window_records(db, str(start), str(start), str(end), by_journal)
    return {key: {paper.key: paper for paper in (*dated[key], *pending.get(key, ()))
                  if paper.doi and not paper.access and paper.key not in rows}
            for key, rows in by_journal.items()}


def collect_locked_window(state, mode, start, end, stamp, journals, only, waited, pacer, *, enrich=None):
    should_enrich = (only is None and mode not in {"backfill", "catch-up"}) if enrich is None else bool(enrich)
    names = {name for group in source_groups(start, end, journals) for name in group}
    if only is not None:
        names &= set(only)
    reused = reusable_checks(state, mode, start, end, names, stamp, waited)
    needed = names - reused.keys()
    checks = (check_sources(start, end, journals, only=needed, pacer=pacer,
                            ignore_source_backoff=mode in {"manual", "manual-retry"})
              if needed else {})
    by_journal, counts = {}, {}
    for journal in journals:
        relevant = checks_by_journal(checks, journal.key)
        try:
            rows, notes = normalized_papers(relevant, start, end, (journal,))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            message = re.sub(r"\s+", " ", str(error))[:140]
            for name, check in relevant.items():
                if not check.error:
                    checks[name] = Check({}, 0, f"元数据核对失败：{message}", check.coverage)
            rows, notes = {journal.key: {}}, {}
        by_journal.update(rows)
        counts.update(notes)
    for key, rows in by_journal.items():
        by_journal[key] = {ident: paper for ident, paper in rows.items() if not sources.journal_notice(paper.title)}
        counts[key] = len(by_journal[key])
    cached_access = {}
    if should_enrich and mode != "refresh" and not pacer.until(f"host:{net.OPENALEX}"):
        # Batch fallback lookups in the daily/weekly collection, including papers gathered by the reader.
        cached_access = cached_access_candidates(state, by_journal, start, end) if (reused or only is not None) else {}
        access_candidates = {key: rows | cached_access.get(key, {}) for key, rows in by_journal.items()}
        collect_access(state, access_candidates, datetime.fromisoformat(stamp).date())
    summary = {name: {"count": check.count, "error": check.error, "coverage": check.coverage,
                      "policy": store.COVERAGE_POLICY,
                      "retry_at": check.retry_at, "attempted": check.attempted}
               for name, check in checks.items()}
    for name, (check, observed) in reused.items():
        summary[name] = {**check, "reused_from": observed}
    if reused:
        counts["沿用本窗口成功来源"] = len(reused)
    state.mkdir(parents=True, exist_ok=True)
    start_text, end_text = start.isoformat(), end.isoformat()
    with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db:
        store.setup_db(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            for key, rows in by_journal.items():
                for paper in rows.values():
                    observed_feed = bool(paper.feed_source)
                    stored = store.upsert(db, key, paper, stamp)
                    if observed_feed:
                        db.execute("INSERT OR IGNORE INTO feed_observations VALUES (?,?,?)", (key, stamp, stored.key))
            for key, rows in cached_access.items():
                for paper in rows.values():
                    if paper.access:
                        store.upsert(db, key, paper, stamp, observed=False)
            prior_feeds = {(name.split(".", 1)[0], observed) for name, (check, observed) in reused.items()
                           if store.source_coverage(name, check) != "window"}
            for key, observed in prior_feeds:
                db.execute("""INSERT OR IGNORE INTO feed_observations
                    SELECT journal,?,record_key FROM feed_observations WHERE journal=? AND started_at=?""",
                    (stamp, key, observed))
            saved = db.execute("""INSERT INTO runs(started_at,mode,date_start,date_end,checks,counts)
                          VALUES(?,?,?,?,?,?)""",
                       (stamp, mode, start_text, end_text, store.encode(summary), store.encode(counts)))
            store.save_health(db, stamp, start_text, end_text,
                              {name: summary[name] for name in checks})
            if should_enrich:
                abstract_queue.queue_unverified_dates(db, by_journal, start_text, end_text, stamp)
        if should_enrich and (mode != "refresh" or needed):
            queue_stamp = datetime.now(BEIJING).isoformat()
            checked, recovered = abstract_queue.work(db, by_journal, queue_stamp, limit=2 if mode == "refresh" else 24)
            counts["公开文章页已检查"] = checked
            counts["从公开文章页补到摘要"] = recovered
            with db:
                db.execute("UPDATE runs SET counts=? WHERE id=?", (store.encode(counts), saved.lastrowid))
    return summary, counts


def journal_note(journal):
    if nber.ISSN in journal.issns:
        return "工作论文按 NBER 官方元数据发布日期统计，独立于期刊论文。"
    if journal.rss_code and not journal.web_sources:
        return cnki_rss.NOTE
    return BUILT_IN_NOTES.get(journal.key, GENERIC_NOTE)


def records_in_window(db, start, week, end, journals):
    items, pending = store.window_records(db, start, week, end, (journal.key for journal in journals))
    return [
        (journal.key, journal.title, items[journal.key], journal_note(journal))
        for journal in journals
    ], pending


def catalog_health(state, journals):
    today = datetime.now(BEIJING).date()
    plans = source_groups(today, today, journals)
    names = {name for group in plans for name in group}
    path = state / store.DB_NAME
    history = {}
    retries = {}
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='source_health'").fetchone():
                history = store.source_health(db)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='source_retry'").fetchone():
                retries = dict(db.execute("SELECT name,until FROM source_retry WHERE until>?",
                                          (datetime.now(timezone.utc).isoformat(),)))
    output = {}
    for journal in journals:
        current = {}
        custom = {config.key: web.SOURCE_TYPES[config.kind] for config in journal.web_sources}
        custom_hosts = {config.key: urlsplit(config.url).hostname for config in journal.web_sources}
        for name in sorted(item for item in names if item.split(".", 1)[0] == journal.key):
            kind = name.split(".", 1)[1]
            host = custom_hosts.get(kind, {
                "openalex": net.OPENALEX, "crossref": "api.crossref.org", "crossref_created": "api.crossref.org",
                "nber": "data.nber.org", "cnki_rss": urlsplit(cnki_rss.feed_url(journal.rss_code)).hostname
                if journal.rss_code else "",
            }.get(kind, ""))
            current[name] = {"label": custom.get(kind, store.SOURCE_LABELS.get(kind, kind)),
                             "policy": store.COVERAGE_POLICY,
                             "retry_at": max(retries.get(f"source:{name}", ""), retries.get(f"host:{host}", "")),
                             **history.get(name, {})}
        latest = max((item for item in current.values() if item.get("checked_at")),
                     key=lambda item: (item["checked_at"], item["end"]), default=None)
        span = (latest["begin"], latest["end"]) if latest else None
        matched = {name: item for name, item in current.items()
                   if span and (item.get("begin"), item.get("end")) == span}
        count = sum(item["count"] for item in matched.values() if not item["error"] and item["coverage"] == "window")
        candidates = sum(item["count"] for item in matched.values() if not item["error"] and item["coverage"] != "window")
        verified_span = span if any(not item["error"] and item["coverage"] == "window" for item in matched.values()) else None
        status = store.coverage_status(matched, count, candidates=candidates) if matched else "untried" if current else "unsupported"
        if matched and len(matched) != len(current) and status in {"complete", "empty"}:
            status = "incomplete"
        output[journal.key] = {
            "status": status, "sources": current, "matched": matched, "span": span,
            "verified_span": verified_span,
            "checked_at": latest["checked_at"] if latest else "",
            "last_success": max((item.get("last_success", "") for item in current.values()), default=""),
            "failed": tuple(name for name, item in matched.items() if item["error"]),
        }
    return output


def report_coverage(checks, items, health, begin, end, *, rss=None, pending=None):
    rss = rss or {}
    pending = pending or {}
    checks = {name: {**item, "coverage": store.source_coverage(name, item)} for name, item in checks.items()}
    coverage = {}
    for key, _, papers, _ in items:
        selected = checks_by_journal(checks, key)
        period = [paper for paper in papers if begin <= paper.date <= end]
        indexed = sum(sources.index_only(paper) for paper in period)
        candidates = {paper.key for group in (rss.get(key, ()), pending.get(key, ())) for paper in group}
        covered = {"status": store.coverage_status(selected, len(period) - indexed,
                    candidates=indexed + len(candidates)),
                   "last_success": max((item["last_success"] for item in checks_by_journal(health, key).values()), default=""),
                   "begin": begin, "end": end}
        if any(not item.get("error") and item["coverage"] == "window" for item in selected.values()):
            covered.update(verified_begin=begin, verified_end=end)
        coverage[key] = covered
    return coverage


def merge_spans(spans):
    merged = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1] + DAY:
            merged[-1] = (merged[-1][0], max(last, merged[-1][1]))
        else:
            merged.append((first, last))
    return merged


def missing_spans(start, end, covered):
    gaps = []
    cursor = start
    for first, last in covered:
        if first > cursor:
            gaps.append((cursor, first - DAY))
        cursor = max(cursor, last + DAY)
    if cursor <= end:
        gaps.append((cursor, end))
    return gaps


def range_checks(db, plans, start, end, window_plans):
    """Combine successful calendar ranges for each source, keeping gaps and snapshots separate."""
    checks, success, windows, verified = {}, {}, {}, {}
    begin, finish = start.isoformat(), end.isoformat()
    for stamp, first, last, raw in db.execute(
        """SELECT started_at,date_start,date_end,checks FROM runs
        WHERE date_end >= ? AND date_start <= ? ORDER BY started_at DESC,id DESC""",
        (begin, finish),
    ):
        for name, check in json.loads(raw).items():
            if name not in plans:
                continue
            mode = store.source_coverage(name, check)
            key = name.split(".", 1)[0]
            if not check.get("error"):
                observed = check.get("reused_from", stamp)
                if observed > success.get(key, {}).get("last_success", ""):
                    success[key] = {"last_success": observed, "last_range": f"{first} 至 {last}"}
                if mode == "window" and first <= finish:
                    verified.setdefault(key, {"verified_begin": first, "verified_end": last})
            first_day, last_day = date.fromisoformat(first), date.fromisoformat(last)
            entry = checks.setdefault(name, {**check, "policy": store.COVERAGE_POLICY, "coverage": "snapshot",
                                             "covers_range": False, "attempted": []})
            if check.get("attempted", True):
                entry["attempted"].append((max(first_day, start), min(last_day, end)))
            if mode == "window" and not check.get("error"):
                spans, latest = windows.setdefault(name, ([], check))
                spans.append((first_day, last_day))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='source_health'").fetchone():
        for name, health in store.source_health(db).items():
            if name not in plans:
                continue
            last_ok, first, last = health["last_success"], health["begin"], health["end"]
            error, cov = health["error"], health["coverage"]
            key = name.split(".", 1)[0]
            if last_ok and last_ok > success.get(key, {}).get("last_success", ""):
                entry = {"last_success": last_ok}
                if not error:
                    entry["last_range"] = f"{first} 至 {last}"
                success[key] = entry
            if not error and cov == "window" and first <= finish:
                verified.setdefault(key, {"verified_begin": first, "verified_end": last})
    gaps = {}
    for name in window_plans | windows.keys():
        spans, latest = windows.get(name, ((), None))
        connected = merge_spans(spans)
        if connected:
            key = name.split(".", 1)[0]
            first, last = max(connected, key=lambda span: (span[0] <= start and span[1] >= end, span[1]))
            previous = verified.get(key)
            if previous is None or (first.isoformat() <= previous["verified_begin"] and last.isoformat() >= previous["verified_end"]):
                verified[key] = {"verified_begin": first.isoformat(), "verified_end": last.isoformat()}
        uncovered = missing_spans(start, end, [(max(a, start), min(b, end)) for a, b in connected])
        if uncovered:
            gaps[name] = uncovered
        else:
            checks[name] = {**latest, "policy": store.COVERAGE_POLICY, "coverage": "window", "covers_range": True}
    for key, span in verified.items():
        success.setdefault(key, {}).update(span)
    return checks, success, gaps


def coverage_notes(gaps, checks):
    unqueried, unverified = [], []
    for name, spans in gaps.items():
        attempts = merge_spans(checks.get(name, {}).get("attempted", ()))
        for start, end in spans:
            overlap = [(max(start, first), min(end, last)) for first, last in attempts
                       if first <= end and last >= start]
            unverified.extend(overlap)
            unqueried.extend(missing_spans(start, end, overlap))
    notes = {}
    for label, spans in (("gaps", unqueried), ("unverified", unverified)):
        if spans:
            notes[label] = "、".join(str(first) if first == last else f"{first} 至 {last}"
                                      for first, last in merge_spans(spans))
    return notes


def render_recent(state, end, days):
    start = end - timedelta(days=days - 1)
    begin, finish = start.isoformat(), end.isoformat()
    journals = tuple(journal for journal in catalog.read_catalog(state) if journal.active)
    plans = {name for group in source_groups(start, end, journals) for name in group}
    snapshot_plans = {"issn-10024921.archive"} | {
        f"{journal.key}.{config.key}" for journal in journals for config in journal.web_sources if config.kind == "rss"
    }
    window_plans = {name for name in plans - snapshot_plans
                    if store.source_coverage(name, {"policy": store.COVERAGE_POLICY}) == "window"}
    path = state / store.DB_NAME
    checks, success, rss, queue = {}, {}, {}, {}
    gaps = dict.fromkeys(window_plans, [(start, end)])
    rss_available = set()
    items = [(j.key, j.title, [], journal_note(j)) for j in journals]
    pending = {}
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.execute("BEGIN")
            items, pending = records_in_window(db, begin, begin, finish, journals)
            checks, success, gaps = range_checks(db, plans, start, end, window_plans)
            rss = store.dated_feed_records(db, begin, finish, (j.key for j in journals))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "feed_observations" in tables:
                rss_available = {key for key, in db.execute("SELECT DISTINCT journal FROM feed_observations")}
            if "abstract_jobs" in tables:
                queue = abstract_queue.queue_counts(db, (j.key for j in journals))
    coverage = report_coverage(checks, items, {}, begin, finish, rss=rss, pending=pending)
    diagnostics = ["主篇数按已核实日期统计。索引日期、RSS 条目日期和 DOI 登记日期的待核记录另列。"]
    for key, _, _, _ in items:
        planned = checks_by_journal(dict.fromkeys(plans), key)
        matching = checks_by_journal(checks, key)
        entry = coverage[key]
        if key in rss_available:
            entry["rss_available"] = "yes"
        uncovered = checks_by_journal(gaps, key)
        entry.update(coverage_notes(uncovered, matching))
        if not matching and planned:
            entry["status"] = "unverified"
        elif uncovered and entry["status"] != "failed":
            entry["status"] = "incomplete" if any(value["covers_range"] for value in matching.values()) else "unverified"
        elif len(matching) != len(planned) and entry["status"] in {"complete", "empty"}:
            entry["status"] = "incomplete"
        entry.update(success.get(key, {}))
        if entry["status"] in {"complete", "empty"}:
            entry.pop("last_range", None)
        for name, check in matching.items():
            if check.get("error"):
                diagnostics.append(f"{name} · {check['error']}")
        if queue.get(key):
            diagnostics.append(f"{key} · 有 {queue[key]} 条记录待补查摘要或文章页")
    raw = sources.make_report(items, pending, diagnostics, journal_source_links(journals, start, end),
                              start=begin, week=begin, end=finish, title="期刊发文周报",
                              report_type=f"最近 {days} 天", rss_items=rss, coverage=coverage)
    return raw, (begin, finish)


def journal_source_links(journals, lookup_start, lookup_end):
    a, b = lookup_start.isoformat(), lookup_end.isoformat()
    source_links = {
        "management": [
            ("INFORMS 官方 RSS", sources.INFORMS),
            ("Management Science Crossref", sources.cr_url("1526-5501", "online-pub-date", a, b)),
        ],
        "nature": [
            ("Nature 官方 RSS", sources.NATURE),
            ("Nature Europe PMC", sources.epmc_url(epmc_query(a, b))),
        ],
        "cities": [
            ("Cities 官方 RSS", sources.CITIES),
            ("Cities OpenAlex", sources.oa_url("0264-2751", a, b)),
        ],
        "geography": [("《地理学报》过刊目录", sources.GEOG_ARCHIVE)],
        **{key: [("期刊官网过刊目录", url)] for key, url in chinese.ISSUE_ARCHIVES.items()},
        "issn-10024921": [("中国社会科学网期刊栏目", chinese.CSSN_ISSUES),
                         ("国家哲学社会科学文献中心期刊页", chinese.CSSN_LATEST)],
    }
    links = []
    for journal in journals:
        if nber.ISSN in journal.issns:
            links.append((nber.LABEL, nber.INFO))
        elif journal.rss_code:
            links.append((f"{journal.title} · {cnki_rss.LABEL}", cnki_rss.feed_url(journal.rss_code)))
        elif journal.key in source_links:
            links.extend(source_links[journal.key])
        elif journal.indexed:
            links.append((f"{journal.title} · Crossref", catalog.works_url(journal.issns, a, b)))
            if journal.key not in catalog.BUILT_IN_KEYS and journal.key not in catalog.LOCAL_SOURCE_LABELS:
                links.append((f"{journal.title} · Crossref DOI 登记", catalog.works_url(journal.issns, a, b, registration=True)))
            links.extend((f"{journal.title} · OpenAlex · {issn}", sources.oa_url(issn, a, b))
                         for issn in journal.issns)
        links.extend((f"{journal.title} · {web.SOURCE_TYPES[config.kind]}", config.url)
                     for config in journal.web_sources)
    return links


def publish(state, db, mode, end, lookup_start, lookup_end, checks, counts, journals,
            *, update_latest=True, coverage_checks=None, reused=False):
    start = (end - timedelta(days=13)).isoformat()
    week = (end - timedelta(days=6)).isoformat()
    end_day = end.isoformat()
    items, pending = records_in_window(db, start, week, end_day, journals)
    rss_items = store.dated_feed_records(db, week, end_day, (j.key for j in journals))
    report_dir = state / "reports"
    report_dir.mkdir(parents=True, exist_ok=True)
    prefix = "preview-" if mode == "preview" else "weekly-"
    name = f"{prefix}{week}_{end_day}.html"
    filename = report_dir / name
    errors = sum(bool(check["error"]) for check in checks.values())
    action = "复用已完成的来源回查" if reused else "本次回查"
    diagnostics = [
        f"{action} {lookup_start} 至 {lookup_end}。日采集按 DOI 或来源链接保存记录，周报合并可用元数据。",
        "来源返回条数在当前采集窗口统计。期刊当期为正式卷期，网络首发历史另需对账。",
    ]
    for label, outcome in checks.items():
        diagnostics.append(
            f"{label} 采集失败。{outcome['error']}" if outcome["error"]
            else f"{label} 成功。来源返回 {outcome['count']} 条。"
        )
    keys = {journal.key for journal in journals}
    diagnostics.extend(f"{key} {counts[key]} 条。" for key in counts if key not in keys)
    coverage = report_coverage(coverage_checks if coverage_checks is not None else checks,
                               items, store.source_health(db), week, end_day, rss=rss_items, pending=pending)
    links = journal_source_links(journals, lookup_start, lookup_end)
    report_type = {"preview": "上线验收预览", "weekly": "定时周报", "backfill": "历史补采周报"}[mode]
    status = (f"来源检查成功 {len(checks) - errors}/{len(checks)}。" if checks else
              "所选期刊暂无可用来源。请到「管理期刊」配置。" if journals else
              "本期监测名录为空。请到「管理期刊」添加期刊。")
    if errors:
        status += f" {errors} 个来源失败，页面含已有存档数据。"
    if rss_items:
        status += " 仅有 RSS 日期的期内候选另列。"
    status += " 点击页面底部可查采集状态。"
    pending_html = filename.with_suffix(".pending")
    sources.make_report(items, pending, diagnostics, links, pending_html,
                        start=start, week=week, end=end_day, title="期刊发文周报",
                        report_type=report_type, status=status, rss_items=rss_items, coverage=coverage)
    report_counts = sum(week <= paper.date <= end_day and not sources.index_only(paper)
                        for _, _, papers, _ in items for paper in papers)
    if not valid_report(pending_html, week, end_day):
        raise ValueError(f"周报未通过完整性校验：{name}")
    if filename.is_file() and not valid_report(filename, week, end_day):
        damaged = filename.read_bytes()
        preserved = filename.with_suffix(f".damaged-{sha256(damaged).hexdigest()[:12]}")
        if not preserved.exists():
            preserved.write_bytes(damaged)
    pending_html.replace(filename)
    if update_latest:
        update_pointer(state, filename, mode, end, report_counts)
    return filename, report_counts


def update_pointer(state, report, mode, end, count):
    pointer = state / "latest.json"
    latest = read_pointer(state)
    end_day = end.isoformat()
    if ((latest.get("mode") != "preview" or mode == "preview") and end_day < latest.get("week_end", "")
            or mode == "preview" and latest.get("mode") in {"weekly", "backfill"}):
        return
    staged = pointer.with_suffix(".pending")
    staged.write_text(store.encode({
        "file": report.name, "mode": mode, "week_start": (end-timedelta(days=6)).isoformat(), "week_end": end_day,
        "records": count,
    }), encoding="utf-8")
    staged.replace(pointer)


def read_pointer(state):
    try:
        pointer = json.loads((state / "latest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(pointer, dict) or not isinstance(pointer.get("file"), str):
        return {}
    match = POINTER_NAME.fullmatch(pointer["file"])
    if not match:
        return {}
    label, first, last = match.groups()
    if (sources.calendar_date(first) != first or sources.calendar_date(last) != last
            or pointer.get("week_end") != last
            or not valid_report(state / "reports" / pointer["file"], first, last)):
        return {}
    mode = pointer.get("mode") or label
    if mode not in ({"weekly", "backfill"} if label == "weekly" else {"preview"}):
        return {}
    return {**pointer, "mode": mode}


def archive_path(state, end):
    return state / "reports" / f"weekly-{end - timedelta(days=6)}_{end}.html"


@lru_cache(maxsize=128)
def check_report_file(path, first, last, _fingerprint):
    raw = path.read_text(encoding="utf-8")
    if not raw.rstrip().lower().endswith("</html>"):
        return False
    page = BeautifulSoup(raw, "lxml")
    window = page.select_one("main > header p > strong")
    table = page.select_one('main > section[aria-label="两周统计"] tbody')
    audit = page.select_one("main > #audit")
    if not (window and table and audit and window.get_text(" ", strip=True) == f"{first} 至 {last}"):
        return False
    sections = {section.get("id") for section in page.select("main > section[id]")}
    return all((link := row.select_one("th a[href]")) and link["href"][1:] in sections
               and len(row.find_all("td", recursive=False)) >= 5
               for row in table.find_all("tr", recursive=False))


def valid_report(path, first=None, last=None):
    if first is None:
        match = POINTER_NAME.fullmatch(path.name)
        if not match:
            return False
        _, first, last = match.groups()
    try:
        info = path.stat()
        return check_report_file(path, first, last, (info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    except (OSError, ValueError):
        return False


def issue_events(state, *, require_readable=True):
    """Yield committed publication events for their canonical report paths."""
    path = state / store.DB_NAME
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
            return
        for cutoff, name, status in db.execute("""SELECT week_end,report,status FROM publication_events
                WHERE kind IN ('weekly','catch-up') AND status IN ('published','partial','recovered')
                ORDER BY week_end DESC,id DESC"""):
            if sources.calendar_date(cutoff) != cutoff:
                continue
            end = date.fromisoformat(cutoff)
            path = archive_path(state, end)
            if end.weekday() == 5 and path.name == name and (not require_readable or valid_report(path)):
                yield end, path, status


def latest_formal_report(state):
    pointer = read_pointer(state)
    latest = known = None
    for event in issue_events(state, require_readable=False):
        latest = latest or event
        if valid_report(event[1]):
            known = event
            break
    if pointer.get("mode") in {"weekly", "backfill"}:
        if not known or pointer["week_end"] >= known[0].isoformat():
            return state / "reports" / pointer["file"]
    if known:
        return known[1]
    if latest:
        # Older backfill reports predate publication events.
        return next((path for path in sorted((state / "reports").glob("weekly-*.html"), reverse=True)
                     if path.name < latest[1].name and valid_report(path)), None)
    return None


def issue_status(db, cutoff, report):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
        return None
    latest = db.execute("""SELECT status FROM publication_events
        WHERE week_end=? AND report=? AND kind IN ('weekly','catch-up')
          AND status IN ('published','partial','recovered') ORDER BY id DESC LIMIT 1""",
        (str(cutoff), report.name)).fetchone()
    return latest[0] if latest else None


def partial_weeks(state, due):
    statuses = {}
    for end, _, status in issue_events(state):
        if end <= due:
            statuses.setdefault(end, status)
    return sorted(end for end, status in statuses.items() if status == "partial")


def missing_weeks(state, due):
    available, expected = set(), set()
    for path in (state / "reports").glob("weekly-*.html"):
        match = WEEK_NAME.fullmatch(path.name)
        if match:
            try:
                candidate = date.fromisoformat(match[2])
            except ValueError:
                continue
            if candidate.weekday() == 5 and candidate <= due:
                expected.add(candidate)
                if valid_report(path):
                    available.add(candidate)
    path = state / store.DB_NAME
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
                expected.update(date.fromisoformat(end) for end, in db.execute("""SELECT DISTINCT week_end
                    FROM publication_events WHERE kind IN ('weekly','catch-up') AND report<>? AND week_end<=?""",
                    ("", str(due))) if sources.calendar_date(end) == end and date.fromisoformat(end).weekday() == 5)
    first = min(expected, default=due)
    return [target for offset in range((due-first).days // 7 + 1)
            if (target := first + timedelta(days=7*offset)) not in available]


def next_recovery_week(state, due, *, exclude=None):
    pending = set(missing_weeks(state, due)) | set(partial_weeks(state, due))
    pending.discard(exclude)
    if not pending:
        return None
    attempts = {}
    path = state / store.DB_NAME
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
                attempts = dict(db.execute("""SELECT week_end,max(completed_at) FROM publication_events
                    WHERE kind IN ('weekly','catch-up') GROUP BY week_end"""))
    return min(pending, key=lambda end: (attempts.get(str(end), ""), -end.toordinal()))


def failures_for(checks, journals):
    errors = [f"{key} · {status['error']}" for key, status in checks.items() if status["error"]]
    errors.extend(f"{entry.title} · 尚无可用来源" for entry in journals if not checks_by_journal(checks, entry.key))
    return errors


def record_publication(state, kind, cutoff, now, outcome, report, errors):
    with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db, db:
        store.setup_db(db)
        save_publication(db, kind, cutoff, now, outcome, report, errors)


def save_publication(db, kind, cutoff, now, outcome, report, errors):
    db.execute("""INSERT INTO publication_events(kind,week_end,completed_at,status,report,errors)
                  VALUES(?,?,?,?,?,?)""",
               (kind, cutoff.isoformat() if cutoff else "", now.isoformat(), outcome,
                report.name if report else "", store.encode(errors)))


def reuse_issue(state, path, cutoff):
    if not valid_report(path):
        raise ValueError(f"周报存档内容无效：{path.name}")
    latest = read_pointer(state)
    end_day = cutoff.isoformat()
    if latest.get("file") == path.name or (latest.get("mode") != "preview" and latest.get("week_end", "") > end_day):
        return False
    page = BeautifulSoup(path.read_text(encoding="utf-8"), "lxml")
    if not page.select_one('main > header p > strong') or not page.select_one('section[aria-label="两周统计"]'):
        raise ValueError(f"周报存档内容无效：{path.name}")
    count = sum(int(value) for row in page.select('section[aria-label="两周统计"] tbody tr')
                if (cell := row.select_one("td:nth-of-type(2)")) and (value := cell.get_text(strip=True)).isdigit())
    update_pointer(state, path, "weekly", cutoff, count)
    return True


def recover_latest_pointer(state):
    known = next(issue_events(state), None)
    if not known:
        return
    current = read_pointer(state)
    if current.get("file") != known[1].name and (current.get("mode") == "preview"
                                                or current.get("week_end", "") <= str(known[0])):
        with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            reuse_issue(state, known[1], known[0])


def collected_issue(state, cutoff, journals):
    """Reuse sources already checked for the full report range after the issue closed."""
    path = state / store.DB_NAME
    if not path.is_file():
        return {}
    first, following = cutoff - timedelta(days=13), cutoff + DAY
    planned = {name for group in source_groups(first, following, journals) for name in group}
    checks = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        for stamp, raw in db.execute("""SELECT started_at,checks FROM runs
            WHERE mode IN ('collect','refresh') AND date_start <= ? AND date_end = ?
            ORDER BY id DESC""", (first.isoformat(), following.isoformat())):
            for name, item in json.loads(raw).items():
                if name in planned and not item["error"] and not store.needs_coverage_recheck(name, item):
                    checks.setdefault(name, {**item, "reused_from": item.get("reused_from", stamp)})
    return checks


def issue_checks(db, start, end):
    """Combine saved source outcomes across attempts for the same reporting window."""
    checks, counts = {}, {}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
        return checks, counts
    rows = db.execute("""SELECT checks,counts FROM runs WHERE date_start=? AND date_end=?
        AND mode IN ('weekly','catch-up') ORDER BY started_at,id""", (str(start), str(end)))
    for raw, totals in rows:
        if not checks:
            counts = json.loads(totals)
        for name, outcome in json.loads(raw).items():
            if name not in checks or checks[name]["error"] or not outcome["error"]:
                checks[name] = outcome
    return checks, counts


def record_issue_failure(state, kind, cutoff, stage, error):
    message = re.sub(r"\s+", " ", str(error))[:180]
    try:
        record_publication(state, kind, cutoff, datetime.now(BEIJING), "failed", None,
                           [f"{stage} · {type(error).__name__}: {message}"])
    except (OSError, sqlite3.Error):
        LOG.exception("无法记录 %s 周报失败事件，阶段 %s", cutoff, stage)


def collect_issue(state, kind, cutoff, now, journals):
    archived = archive_path(state, cutoff) if kind != "preview" else None
    path = state / store.DB_NAME
    stage = "检查已有周报"
    try:
        start, end = cutoff - timedelta(days=13), min(now.date(), cutoff + DAY)
        checks, counts = {}, {}
        if archived and archived.is_file():
            with closing(sqlite3.connect(path, timeout=45)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                previous = issue_status(db, cutoff, archived)
                checks, counts = issue_checks(db, start, end)
                if valid_report(archived) and (previous in {"published", "recovered"} or previous is None and not checks):
                    restored = reuse_issue(state, archived, cutoff)
                else:
                    restored = None
            if restored is not None:
                if restored and previous is None:
                    record_publication(state, kind, cutoff, datetime.now(BEIJING), "recovered", archived, [])
                return 0
        elif archived and path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                checks, counts = issue_checks(db, start, end)
        mode = {"weekly": "weekly", "catch-up": "backfill", "preview": "preview"}[kind]
        stamp = now.isoformat()
        stage = "回查期刊来源"
        prior = collected_issue(state, cutoff, journals) if archived else {}
        if checks or prior:
            plans = {name for group in source_groups(start, end, journals) for name in group}
            checks = {name: item for name, item in checks.items() if name in plans}
            for name, item in prior.items():
                if name not in checks or checks[name]["error"]:
                    checks[name] = item
            failed_sources = {name for name in plans if name not in checks or checks[name]["error"]}
            if failed_sources:
                LOG.info("%s 截至 %s：重试 %d 个失败来源", kind, cutoff, len(failed_sources))
                retried, totals = collect_window(state, kind, start, end, stamp, journals,
                                                 only=failed_sources, enrich=(kind == "weekly"))
                checks.update(retried)
                counts.update(totals)
            elif kind == "weekly":
                counts.update(enrich_stored_window(state, start, end, stamp, journals))
        else:
            checks, counts = collect_window(state, kind, start, end, stamp, journals)
        report = record_count = None
        stage = "生成和发布周报"
        with closing(sqlite3.connect(path, timeout=45)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if archived:
                if valid_report(archived) and issue_status(db, cutoff, archived) in {"published", "recovered"}:
                    reuse_issue(state, archived, cutoff)
                    return 0
                saved, totals = issue_checks(db, start, end)
                if saved:
                    for name, item in saved.items():
                        if name not in checks or checks[name]["error"] or not item["error"] and name not in prior:
                            checks[name] = item
                    counts = {**totals, **counts}
            errors = failures_for(checks, journals)
            if any(not check["error"] for check in checks.values()) or not journals:
                report, record_count = publish(state, db, mode, cutoff, start, end, checks, counts, journals,
                                               reused=bool(prior))
            status = ("partial" if errors else "published") if report else "failed"
            stage = "保存发布状态"
            if archived:
                save_publication(db, kind, cutoff, datetime.now(BEIJING), status, report, errors)
    except Exception as error:
        LOG.error("%s 截至 %s 失败，阶段 %s", kind, cutoff, stage)
        if archived:
            record_issue_failure(state, kind, cutoff, stage, error)
        raise
    print(json.dumps({
        "mode": kind, "started_at": stamp, "date_start": str(start),
        "date_end": str(end), "report": str(report) if report else None,
        "records": record_count, "counts": counts, "checks": checks,
    }, ensure_ascii=False), flush=True)
    return 2 if errors or not report else 0


def schedule_overview(state, now):
    today = now.date()
    daily = datetime.combine(today, DAILY_AT, BEIJING)
    if daily <= now:
        daily += timedelta(days=1)
    sunday = today + timedelta(days=(6-today.weekday()) % 7)
    weekly = datetime.combine(sunday, PUBLISHED_SUNDAY, BEIJING)
    if weekly <= now:
        weekly += timedelta(days=7)
    due = dates_for_report(now, "weekly", None)
    missing = missing_weeks(state, due)
    if latest_formal_report(state) is None and due not in missing:
        missing.append(due)
    output = {"daily_next": daily, "weekly_next": weekly, "missing": missing,
              "daily_status": daily_status(state, now),
              "partial": partial_weeks(state, due), "events": {}, "issue_attempts": {}}
    path = state / store.DB_NAME
    if not path.is_file():
        return output
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
            return output
        for kind, end, stamp, status, file, errors in db.execute("""SELECT kind,week_end,completed_at,status,report,errors
            FROM publication_events ORDER BY completed_at DESC,id DESC"""):
            event = {"kind": kind, "end": end, "stamp": stamp, "status": status, "file": file, "errors": json.loads(errors)}
            output["events"].setdefault(kind, event)
            if kind not in {"weekly", "catch-up"}:
                continue
            output["issue_attempts"].setdefault(end, event)
            if file and valid_report(state / "reports" / file):
                produced = output["events"].get("published")
                if not produced or end > produced["end"]:
                    output["events"]["published"] = event
                if status == "published":
                    output["events"].setdefault("complete", event)
    return output


def daily_status(state, now):
    due = datetime.combine(now.date(), DAILY_AT, BEIJING)
    if now < due:
        due -= DAY
    output = {"expected": str(due.date()), "status": "waiting", "date": "", "ok": 0, "total": 0, "reused": []}
    path = state / store.DB_NAME
    if not path.is_file():
        return output
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone():
            return output
        event = db.execute("""SELECT COALESCE(NULLIF(week_end,''),substr(completed_at,1,10)),status,completed_at
              FROM publication_events WHERE kind='daily' ORDER BY id DESC LIMIT 1""").fetchone()
        if not event:
            return output
        end, status, stamp = event
        row = db.execute("""SELECT checks FROM runs WHERE mode='collect' AND date_end=?
            ORDER BY id DESC LIMIT 1""", (end,)).fetchone()
    checks = json.loads(row[0]) if row else {}
    output.update(date=end, status=status, total=len(checks), ok=sum(not item["error"] for item in checks.values()))
    output["reused"] = sorted(item["reused_from"] for item in checks.values() if item.get("reused_from"))
    if end < output["expected"]:
        output["status"] = "pending" if now - due < timedelta(minutes=15) else "missed"
    elif status == "running" and now - datetime.fromisoformat(stamp) > timedelta(minutes=60):
        output["status"] = "failed"
    return output


def run(mode, manual_end, state, now):
    due = dates_for_report(now, "weekly", manual_end)
    try:
        journals = tuple(journal for journal in catalog.read_catalog(state) if journal.active)
    except (OSError, sqlite3.Error, ValueError) as error:
        if mode == "weekly":
            record_issue_failure(state, mode, due, "读取监测名录", error)
        raise
    if mode == "preview":
        return collect_issue(state, "preview", dates_for_report(now, "preview", None), now, journals)
    recover_latest_pointer(state)
    if mode == "weekly":
        result = collect_issue(state, "weekly", due, now, journals)
        if manual_end:
            return result
    else:
        start, end = now.date() - timedelta(days=DAILY_WINDOW - 1), now.date()
        state.mkdir(parents=True, exist_ok=True)
        record_publication(state, "daily", end, now, "running", None, [])
        try:
            checks, counts = collect_window(state, "collect", start, end, now.isoformat(), journals)
        except Exception as error:
            record_publication(state, "daily", end, datetime.now(BEIJING), "failed", None, [type(error).__name__])
            raise
        errors = failures_for(checks, journals)
        good = any(not item["error"] for item in checks.values())
        status = ("partial" if errors else "complete") if good or not journals else "failed"
        record_publication(state, "daily", end, datetime.now(BEIJING), status, None, errors)
        print(store.encode({"mode": "collect", "status": status, "checks": checks, "counts": counts}), flush=True)
        result = 2 if errors else 0
    # Recover one missing week per invocation so a long outage cannot overrun scheduled collection.
    pending = next_recovery_week(state, due, exclude=due if mode == "weekly" else None)
    if pending:
        result = max(result, collect_issue(state, "catch-up", pending, now, journals))
    return result


def backfill_history(state, now):
    last_end = dates_for_report(now, "weekly", None)
    week_ends = [last_end - timedelta(days=7 * offset) for offset in (2, 1, 0)]
    # Four complete weeks supply the three archive pages and their prior-week counts.
    oldest = week_ends[0] - timedelta(days=13)
    windows = [(oldest, oldest + timedelta(days=13)),
               (oldest + timedelta(days=14), last_end)]
    report_dir = state / "reports"
    missing = [end for end in week_ends if not (
        valid_report(report_dir / f"weekly-{end - timedelta(days=6)}_{end}.html")
    )]
    if not missing:
        print(json.dumps({"history": "already available", "week_ends": [str(end) for end in week_ends]}))
        return 0

    journals = tuple(journal for journal in catalog.read_catalog(state)
                     if journal.active and not journal.rss_code)
    stamp = now.isoformat(timespec="seconds")
    results = {}
    failures = []
    for lookup_start, lookup_end in windows:
        checks, counts = collect_window(state, "backfill", lookup_start, lookup_end, stamp, journals)
        if checks and all(check["error"] for check in checks.values()):
            failures.append(str(lookup_start))
        results[(lookup_start, lookup_end)] = (checks, counts)
    with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for end in missing:
            needed = [(span, outcome) for span, outcome in results.items()
                      if span[0] <= end and span[1] >= end - timedelta(days=13)]
            primary = next((value for (a, b), value in needed if a <= end <= b), None)
            if primary is None or (primary[0] and all(value["error"] for value in primary[0].values())):
                continue
            # Label each historical source window separately so partial backfill remains visible.
            checks = {
                f"{a} 至 {b} / {label}": item
                for (a, b), (window_checks, _) in needed
                for label, item in window_checks.items()
            }
            report, count = publish(state, db, "backfill", end, needed[0][0][0], end,
                                    checks, {}, journals, update_latest=False, coverage_checks=primary[0])
            print(json.dumps({"archive": str(report), "records": count, "sources": checks},
                             ensure_ascii=False), flush=True)
    return 2 if failures or any(item["error"] for checks, _ in results.values()
                                for item in checks.values()) else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("collect", "weekly", "preview", "backfill"))
    parser.add_argument("--week-ending", type=date.fromisoformat)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args()
    if args.week_ending and args.mode != "weekly":
        parser.error("--week-ending 仅适用于 weekly。")
    log = None
    try:
        if args.mode in {"collect", "weekly"}:
            args.state_dir.mkdir(parents=True, exist_ok=True)
            log = RotatingFileHandler(args.state_dir / f"{args.mode}.log",
                                      maxBytes=256_000, backupCount=2, encoding="utf-8")
            log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            LOG.addHandler(log)
            LOG.setLevel(logging.INFO)
            LOG.info("开始 %s %s", args.mode, args.week_ending or "")
        now = datetime.now(BEIJING)
        status = backfill_history(args.state_dir, now) if args.mode == "backfill" else run(
            args.mode, args.week_ending, args.state_dir, now
        )
        if log:
            LOG.info("完成 %s，退出码 %s", args.mode, status)
        return status
    except Exception:
        if log:
            LOG.exception("%s 未完成", args.mode)
        raise
    finally:
        if log:
            LOG.removeHandler(log)
            log.close()


if __name__ == "__main__":
    raise SystemExit(main())
