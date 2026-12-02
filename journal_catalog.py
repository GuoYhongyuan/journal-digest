"""Persistent watchlist and source discovery for user-added journals."""

import json
import re
import sqlite3
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError

import journal_chinese as chinese
import journal_cnki_rss as cnki_rss
import journal_monitor_pilot as sources
import journal_net as net
import journal_web_sources as web

CATALOG_DB = "journal_catalog.sqlite3"
DIRECTORY_FILE = Path(__file__).with_name("journal_cn_directory.json")
HAN = re.compile(r"[\u3400-\u9fff]")
DASHES = str.maketrans("‐‑‒–—−", "------")
JOURNAL_KEY = r"[a-z][a-z0-9-]{0,39}"
ISSN_FORMAT = re.compile(r"\d{4}-?\d{3}[\dX]", re.ASCII)
CROSSREF_JOURNALS = "https://api.crossref.org/journals"
CROSSREF_WORKS = "https://api.crossref.org/works"
OPENALEX_SOURCES = "https://api.openalex.org/sources"


class CatalogError(ValueError):
    """A watchlist operation with a user-facing error message."""


class UnknownCNKILinkError(CatalogError):
    """Raised when a CNKI link points to a valid journal whose ISSN is not in the directory."""

    def __init__(self, message, title="", url=""):
        super().__init__(message)
        self.title = title
        self.url = url


@dataclass(frozen=True)
class Journal:
    key: str
    title: str
    issns: tuple[str, ...]
    publisher: str
    active: bool = True
    aliases: tuple[str, ...] = ()
    directory_source: str = ""
    availability: str = "ready"
    rss_code: str = ""
    web_sources: tuple[web.Source, ...] = ()
    indexed: bool = True
    archive_url: str = ""


BUILT_INS = (
    Journal("management", "Management Science", ("0025-1909", "1526-5501"), "INFORMS"),
    Journal("cities", "Cities", ("0264-2751", "1873-6084"), "Elsevier"),
    Journal("nature", "Nature", ("0028-0836", "1476-4687"), "Nature Portfolio"),
    Journal("geography", "Acta Geographica Sinica (地理学报)", ("0375-5444",), "《地理学报》编辑部"),
)
BUILT_IN_KEYS = {journal.key for journal in BUILT_INS}
LOCAL_JOURNALS = (
    Journal("issn-10000585", "地理研究", ("1000-0585",), "《地理研究》编辑部"),
    Journal("issn-10024921", "中国社会科学", ("1002-4921",), "中国社会科学杂志社"),
    Journal("issn-10008462", "经济地理", ("1000-8462",), ""),
    Journal("issn-10077588", "资源科学", ("1007-7588",), ""),
    Journal("issn-10003037", "自然资源学报", ("1000-3037",), ""),
    Journal("issn-10025502", "管理世界", ("1002-5502",), "", rss_code="GLSJ"),
    Journal("issn-05779154", "经济研究", ("0577-9154",), "", rss_code="JJYJ"),
)
LOCAL_SOURCE_LABELS = {
    **dict.fromkeys(chinese.ISSUE_ARCHIVES, "期刊官网卷期目录"),
    "issn-10024921": "中国社会科学网期刊栏目",
}


DEFAULT_RSS = {journal.key: journal.rss_code for journal in LOCAL_JOURNALS if journal.rss_code}


def issn_text(value):
    value = unicodedata.normalize("NFKC", value).translate(DASHES).strip().upper()
    return re.sub(r"\s+", "", re.sub(r"^ISSN\s*:?\s*", "", value))


def normalize_issn(value):
    value = issn_text(value)
    if not ISSN_FORMAT.fullmatch(value):
        raise CatalogError("请输入有效的 ISSN，例如 0264-2751。")
    digits = value.replace("-", "")
    check = 10 if digits[-1] == "X" else int(digits[-1])
    if (sum(int(number) * weight for number, weight in zip(digits[:7], range(8, 1, -1))) + check) % 11:
        raise CatalogError("ISSN 校验位不正确，请核对期刊官网上的编号。")
    return f"{digits[:4]}-{digits[4:]}"


def read_rows(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(journals)")}
    rss = "rss_code" if "rss_code" in columns else "''"
    indexed = "indexed" if "indexed" in columns else "1"
    ordering = "COALESCE(sort_position, rowid), rowid" if "sort_position" in columns else "rowid"
    configured = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_sources'").fetchone():
        for key, kind, url in db.execute("SELECT journal,kind,url FROM journal_sources ORDER BY rowid"):
            configured.setdefault(key, []).append(web.Source(kind, url))
    return tuple(Journal(key, title, tuple(json.loads(issns)), publisher, bool(active),
                         rss_code=code or ("" if configured.get(key) else DEFAULT_RSS.get(key, "")),
                         web_sources=tuple(configured.get(key, ())), indexed=bool(track_index))
                 for key, title, issns, publisher, active, code, track_index in db.execute(
                     f"SELECT key, title, issns, publisher, active, {rss}, {indexed} FROM journals ORDER BY {ordering}"
                 ))


def read_catalog(state):
    path = state / CATALOG_DB
    if not path.is_file():
        return BUILT_INS
    with closing(sqlite3.connect(path, timeout=5)) as db:
        table_exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='journals'").fetchone()
        return read_rows(db) if table_exists else BUILT_INS


@contextmanager
def edit_catalog(state):
    state.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state / CATALOG_DB, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS journals (
                key TEXT NOT NULL PRIMARY KEY, title TEXT NOT NULL, issns TEXT NOT NULL,
                publisher TEXT NOT NULL, active INTEGER NOT NULL CHECK(active IN (0,1))
            )
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(journals)")}
        if "rss_code" not in columns:
            db.execute("ALTER TABLE journals ADD COLUMN rss_code TEXT NOT NULL DEFAULT ''")
        if "indexed" not in columns:
            db.execute("ALTER TABLE journals ADD COLUMN indexed INTEGER NOT NULL DEFAULT 1")
        if "sort_position" not in columns:
            db.execute("ALTER TABLE journals ADD COLUMN sort_position INTEGER")
            db.execute("UPDATE journals SET sort_position=rowid")
        db.execute("""CREATE TABLE IF NOT EXISTS journal_sources (
            journal TEXT NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL, PRIMARY KEY(journal, kind, url)
        )""")
        db.executemany("""INSERT OR IGNORE INTO journals (key,title,issns,publisher,active,sort_position)
            VALUES (?,?,?,?,?,(SELECT COALESCE(MAX(sort_position),0)+1 FROM journals))""",
            ((j.key, j.title, json.dumps(j.issns), j.publisher, int(j.active)) for j in BUILT_INS))
        yield db


def find_issns(journals, issns):
    return next((journal for journal in journals if set(issns).intersection(journal.issns)), None)


def set_active(state, key, active):
    with edit_catalog(state) as db:
        result = db.execute("UPDATE journals SET active=? WHERE key=?", (int(active), key))
        if not result.rowcount:
            raise CatalogError("这个期刊条目不存在，请刷新名录后重试。")


def order_revision(keys):
    return sha256(",".join(keys).encode("ascii")).hexdigest()


def save_watchlist_order(state, order, revision):
    if not order or any(not re.fullmatch(JOURNAL_KEY, key) for key in order):
        raise CatalogError("排序内容无效，请刷新名录后重试。")
    with edit_catalog(state) as db:
        active = db.execute("""SELECT key,COALESCE(sort_position,rowid) FROM journals
            WHERE active=1 ORDER BY COALESCE(sort_position,rowid),rowid""").fetchall()
        current = tuple(key for key, _ in active)
        if len(order) != len(current) or set(order) != set(current) or revision != order_revision(current):
            raise CatalogError("期刊名录或顺序已更新，请按当前名录重新排序。")
        db.executemany("UPDATE journals SET sort_position=? WHERE key=?",
                       ((position, key) for key, (_, position) in zip(order, active)))


def source_journal(title, source_issns, publisher):
    title = sources.plain(title)
    issns = []
    for raw in source_issns or []:
        if not isinstance(raw, str):
            continue
        try:
            issn = normalize_issn(raw)
        except CatalogError:
            continue
        if issn not in issns:
            issns.append(issn)
    if not title or not issns:
        return None
    key = f"issn-{min(issns).replace('-', '').lower()}"
    return Journal(key, title, tuple(sorted(issns)), sources.plain(publisher))


def from_crossref(message):
    return source_journal(message.get("title"), message.get("ISSN"), message.get("publisher"))


def crossref_message(url, expected_type):
    payload = sources.fetch_json(url)
    if payload.get("status") != "ok" or payload.get("message-type") != expected_type:
        raise ValueError("Crossref returned an unexpected response.")
    return payload["message"]


def crossref_journals(query, issn=None):
    if issn:
        try:
            message = crossref_message(f"{CROSSREF_JOURNALS}/{issn}", "journal")
        except HTTPError as error:
            if error.code == 404:
                return []
            raise
        items = [message]
    else:
        message = crossref_message(sources.query_url(CROSSREF_JOURNALS, query=query, rows=8), "journal-list")
        items = message["items"]
    return [journal for item in items if (journal := from_crossref(item))]


def openalex_journals(query, issn=None):
    params = {"filter": "type:journal", "per_page": 8,
              "select": "display_name,issn,host_organization_name,type,alternate_titles,abbreviated_title"}
    if issn:
        params["filter"] += f",issn:{issn}"
    else:
        params["search"] = query
    items = sources.fetch_json(sources.query_url(OPENALEX_SOURCES, **params))["results"]
    journals = []
    for item in items:
        journal = source_journal(item.get("display_name"), item.get("issn"), item.get("host_organization_name"))
        if journal:
            names = (*(item.get("alternate_titles") or []), item.get("abbreviated_title"))
            journals.append(replace(journal, aliases=tuple(sources.plain(name) for name in names
                                                          if isinstance(name, str) and name.strip())))
    return journals


def discover(query, issn=None):
    results = []
    failure = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(provider, query, issn) for provider in (crossref_journals, openalex_journals)]
        for job in jobs:
            try:
                matches = job.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                failure = error
                continue
            for journal in matches:
                if issn and issn not in journal.issns:
                    continue
                existing = find_issns(results, journal.issns)
                if existing:
                    results[results.index(existing)] = replace(
                        existing, issns=tuple(sorted(set(existing.issns) | set(journal.issns))),
                        publisher=existing.publisher or journal.publisher,
                        aliases=tuple(dict.fromkeys((*existing.aliases, journal.title, *journal.aliases))),
                    )
                else:
                    results.append(journal)
    if not results and failure:
        raise failure
    return results


@lru_cache(maxsize=1)
def chinese_directory():
    payload = json.loads(DIRECTORY_FILE.read_text(encoding="utf-8"))
    by_issn = {}
    for item in payload["journals"]:
        issn = normalize_issn(item["issn"])
        key = f"issn-{issn.replace('-', '').lower()}"
        cnki_code = (item.get("cnki_code") or "").strip().upper()
        archive_url = (item.get("archive_url") or "").strip()
        publisher = item.get("publisher", "")
        has_source = bool(cnki_code or archive_url or key in LOCAL_SOURCE_LABELS)
        by_issn[issn] = Journal(
            key, item["title"], (issn,), publisher,
            aliases=tuple(item.get("aliases") or ()),
            directory_source=item["source"],
            availability="ready" if has_source else "lookup",
            rss_code=cnki_code,
            indexed=not has_source,
            archive_url=archive_url,
        )
    return by_issn, payload["sources"]


def directory_proof(journal):
    _, directories = chinese_directory()
    return directories.get(journal.directory_source)


def with_chinese_title(journal):
    directory, _ = chinese_directory()
    entry = next((directory[issn] for issn in journal.issns if issn in directory), None)
    if entry is None:
        return journal
    preferred = journal.title if HAN.search(journal.title) else entry.title
    return replace(journal, title=preferred, directory_source=entry.directory_source,
                   aliases=tuple(dict.fromkeys((*journal.aliases, journal.title, entry.title, *entry.aliases))))


def lookup_issn(issn):
    directory, _ = chinese_directory()
    local = find_issns(LOCAL_JOURNALS, (issn,))
    if local:
        return with_chinese_title(local)
    entry = directory.get(issn)
    if entry and entry.availability == "ready":
        return entry
    journal = next(iter(discover(issn, issn)), None)
    return with_chinese_title(journal) if journal else None


def candidate_for_issn(issn, watchlist, *, probe_cnki=True):
    directory, _ = chinese_directory()
    entry = directory.get(issn)
    saved = find_issns(watchlist, (issn,))
    if saved:
        return with_chinese_title(saved)
    if entry and entry.availability == "ready":
        return entry
    try:
        match = lookup_issn(issn)
    except (OSError, ValueError, KeyError, TypeError):
        if entry is None:
            raise
        match = None
        fallback = "unverified"
    else:
        fallback = "unavailable"
    if match is None and entry is not None and probe_cnki:
        try:
            probed = cnki_rss.probe_code(entry.title, entry.aliases)
        except (net.Deferred, OSError, ValueError, KeyError, TypeError):
            probed = ""
        if probed:
            return replace(entry, rss_code=probed, availability="ready", indexed=False)
    return match or (replace(entry, availability=fallback) if entry else None)


def title_matches(journal, key, *, exact=False):
    names = (sources.title_key(value) for value in (journal.title, *journal.aliases))
    return any(key == name if exact else key in name for name in names)


def search_journals(query, catalog):
    query = " ".join(unicodedata.normalize("NFKC", query).split())
    if not query or len(query) > 160:
        raise CatalogError("请输入 1 至 160 个字符的期刊名，或输入 ISSN。")
    if code := cnki_rss.extract_code(query):
        try:
            channel_title, _ = cnki_rss.inspect_feed(code)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CatalogError(f"无法读取该知网期刊订阅（{code}）：{error}") from error
        title_k = sources.title_key(channel_title)
        directory, _ = chinese_directory()
        for candidate in (*catalog, *LOCAL_JOURNALS, *directory.values()):
            if title_matches(candidate, title_k, exact=True):
                enriched = with_chinese_title(candidate)
                saved = find_issns(catalog, enriched.issns)
                if saved and saved.active:
                    return [with_chinese_title(saved)]
                base = saved or enriched
                return [replace(with_chinese_title(base), rss_code=code, availability="ready", indexed=False)]
        raise UnknownCNKILinkError(
            f"已识别知网期刊《{channel_title or code}》，但内置名录暂未收录其 ISSN，请在下方“配置采集来源”补充 ISSN 后保存。",
            title=channel_title,
            url=cnki_rss.feed_url(code),
        )
    if ISSN_FORMAT.fullmatch(issn_text(query)):
        candidate = candidate_for_issn(normalize_issn(query), catalog)
        return [candidate] if candidate else []

    key = sources.title_key(query)
    if not key:
        raise CatalogError("请输入期刊名或 ISSN。")
    available = tuple(with_chinese_title(j) for j in
                      (*catalog, *(j for j in LOCAL_JOURNALS if not find_issns(catalog, j.issns))))
    exact = [journal for journal in available if title_matches(journal, key, exact=True)]
    if exact:
        return exact

    results = [journal for journal in available if title_matches(journal, key)]
    if HAN.search(query):
        directory, _ = chinese_directory()
        local = [journal for journal in directory.values()
                 if title_matches(journal, key) and not find_issns(results, journal.issns)]
        local.sort(key=lambda j: (0 if j.availability == "ready" else 1,
                                  0 if sources.title_key(j.title).startswith(key) else 1, len(j.title)))
        exact = [journal for journal in local if title_matches(journal, key, exact=True)]
        if exact:
            targets = exact[:6]
            if len(targets) == 1:
                return [candidate_for_issn(targets[0].issns[0], catalog)]
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                return list(pool.map(lambda j: candidate_for_issn(j.issns[0], catalog), targets))
        if local or results:
            return [*results, *local][:12]
    for remote in discover(query):
        journal = with_chinese_title(remote)
        if HAN.search(query) and not title_matches(journal, key):
            continue
        if not find_issns(results, journal.issns):
            saved = find_issns(catalog, journal.issns)
            results.append(with_chinese_title(saved) if saved else journal)
    return results


def add_journal(state, value, *, rss_code=""):
    issn = normalize_issn(value)
    code = (rss_code or "").strip().upper()
    existing = find_issns(read_catalog(state), (issn,))
    if code:
        if not re.fullmatch(cnki_rss.CODE, code):
            raise CatalogError("期刊订阅代码格式无效。")
        directory, _ = chinese_directory()
        dir_entry = directory.get(issn)
        journal = existing or find_issns(LOCAL_JOURNALS, (issn,)) or dir_entry
        if journal is None:
            raise CatalogError("名录未收录这个 ISSN，请先通过“配置采集来源”补充。")
        journal = with_chinese_title(journal)
        if journal.key not in BUILT_IN_KEYS and journal.key not in LOCAL_SOURCE_LABELS:
            if not (dir_entry and dir_entry.rss_code == code):
                try:
                    cnki_rss.feed_papers(code, (journal.title, *journal.aliases))
                except (OSError, ValueError) as error:
                    raise CatalogError(str(error)) from error
            journal = replace(journal, rss_code=code, indexed=False)
    elif existing and existing.indexed:
        journal = existing
    else:
        journal = lookup_issn(issn) or existing
    if journal is None:
        raise CatalogError("这个 ISSN 暂无可用采集来源。可以回到搜索查看国内期刊目录。")
    save_journal(state, journal)


def add_rss_journal(state, value, url):
    issn = normalize_issn(value)
    directory, _ = chinese_directory()
    journal = find_issns(read_catalog(state), (issn,)) or directory.get(issn)
    if journal is None:
        raise CatalogError("国内目录未找到这个 ISSN，请先核对刊号。")
    journal = with_chinese_title(journal)
    if journal.key in BUILT_IN_KEYS or journal.key in LOCAL_SOURCE_LABELS:
        raise CatalogError("这本期刊已有专用采集来源，可以从搜索结果加入监测。")
    try:
        code = cnki_rss.code_from_url(url)
        papers = cnki_rss.feed_papers(code, (journal.title, *journal.aliases))
    except ValueError as error:
        raise CatalogError(str(error)) from error
    if not papers:
        raise CatalogError("这个订阅源当前没有可监测的文章条目。")
    save_journal(state, replace(journal, rss_code=code))


def save_journal(state, journal):
    with edit_catalog(state) as db:
        write_journal(db, journal)


def write_journal(db, journal):
    rows = read_rows(db)
    existing = find_issns(rows, journal.issns)
    if journal.rss_code and any(row.rss_code == journal.rss_code and row != existing for row in rows):
        raise CatalogError("这个 RSS 已关联其他刊号，请核对刊名和 ISSN。")
    if existing:
        issns = tuple(sorted(set(existing.issns) | set(journal.issns)))
        db.execute("UPDATE journals SET active=1, issns=?, rss_code=?, indexed=? WHERE key=?",
                   (json.dumps(issns), journal.rss_code or existing.rss_code,
                    int(False if journal.rss_code else (existing.indexed or journal.indexed)), existing.key))
        return existing.key
    db.execute("""INSERT INTO journals (key,title,issns,publisher,active,rss_code,indexed,sort_position)
                  VALUES (?,?,?,?,1,?,?,(SELECT COALESCE(MAX(sort_position),0)+1 FROM journals))""",
               (journal.key, journal.title, json.dumps(journal.issns), journal.publisher, journal.rss_code, int(journal.indexed)))
    return journal.key


def inspect_web_source(state, issn, title, kind, url, *, today):
    issn = normalize_issn(issn)
    if kind not in web.SOURCE_TYPES:
        raise CatalogError("请选择官网或 RSS。")
    directory, _ = chinese_directory()
    journal = (find_issns(read_catalog(state), (issn,)) or find_issns(LOCAL_JOURNALS, (issn,)) or directory.get(issn))
    if journal is None:
        title = sources.plain(title)
        if not title or len(title) > 160:
            raise CatalogError("名录未收录这个刊号。请输入期刊全称，供页面核对。")
        created = source_journal(title, (issn,), "")
        if created is None:
            raise CatalogError("请输入有效的期刊全称，供页面核对。")
        journal = replace(created, indexed=False)
    elif journal.availability == "lookup" and journal.key not in LOCAL_SOURCE_LABELS:
        journal = replace(journal, indexed=False)
    journal = with_chinese_title(journal)
    raw_url = url.strip()
    if cnki_code := cnki_rss.extract_code(raw_url):
        kind = "rss"
        raw_url = cnki_rss.feed_url(cnki_code)
    config = web.Source(kind, web.public_url(raw_url))
    result = web.read_source(config, journal, today - timedelta(days=20), today, test=True)
    return journal, config, result


def save_web_source(state, journal, config):
    with edit_catalog(state) as db:
        owner = db.execute("SELECT journal FROM journal_sources WHERE url=?", (config.url,)).fetchone()
        existing = find_issns(read_rows(db), journal.issns)
        if owner and owner[0] != (existing.key if existing else journal.key):
            raise CatalogError("该链接已绑定其他期刊，请核对。")
        key = write_journal(db, journal)
        db.execute("INSERT OR IGNORE INTO journal_sources (journal,kind,url) VALUES (?,?,?)", (key, config.kind, config.url))
        return key


def remove_web_source(state, key, source_key):
    with edit_catalog(state) as db:
        entry = next((journal for journal in read_rows(db) if journal.key == key), None)
        source = next((config for config in entry.web_sources if config.key == source_key), None) if entry else None
        if source is None:
            raise CatalogError("未找到这条期刊来源。")
        db.execute("DELETE FROM journal_sources WHERE journal=? AND kind=? AND url=?", (key, source.kind, source.url))


def works_url(issns, start, end, *, rows=500, cursor=None, registration=False):
    field = "created-date" if registration else "pub-date"
    filters = ["type:journal-article", *(f"issn:{issn}" for issn in issns),
               f"from-{field}:{start}", f"until-{field}:{end}"]
    parameters = {"filter": ",".join(filters), "rows": rows,
                  "select": sources.CROSSREF_FIELDS}
    if registration:
        parameters.update(sort="created", order="desc")
    if cursor is not None:
        parameters["cursor"] = cursor
    return sources.query_url(CROSSREF_WORKS, **parameters)


def crossref_papers(issns, start, end, *, page_size=500):
    def read_page(cursor):
        return crossref_message(works_url(issns, start, end, rows=page_size, cursor=cursor), "work-list")

    records = {}
    seen = set()
    begin, finish = start.isoformat(), end.isoformat()
    for work in sources.crossref_items(read_page, page_size):
        doi = sources.identifier(work.get("DOI"))
        if not doi or doi in seen or not set(issns).intersection(work.get("ISSN") or []):
            continue
        seen.add(doi)
        paper = sources.cr_paper(doi, work)
        if (any(begin <= value <= finish for value in (paper.online_date, paper.issue_date, paper.index_date))
                or sources.registry_candidate_in_window(paper, begin, finish)):
            records[doi] = paper
    return records


def crossref_registration(issns, start, end):
    """Use recent registrations as a discovery signal, never as publication dates."""
    def read_page(cursor):
        return crossref_message(works_url(issns, start, end, cursor=cursor, registration=True), "work-list")

    begin, finish = start.isoformat(), end.isoformat()
    records, seen = {}, set()
    for work in sources.crossref_items(read_page, 500):
        doi = sources.identifier(work.get("DOI"))
        if not doi or doi in seen or not set(issns).intersection(work.get("ISSN") or []):
            continue
        seen.add(doi)
        paper = sources.cr_paper(doi, work)
        if (any(begin <= value <= finish for value in (paper.online_date, paper.issue_date, paper.index_date))
                or sources.registry_candidate_in_window(paper, begin, finish)):
            records[doi] = paper
    return records
