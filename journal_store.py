"""Shared persistence for manually and automatically collected article metadata."""

import json
import re
from dataclasses import asdict
from datetime import datetime, timedelta

import journal_monitor_pilot as papers
import journal_access as access
import journal_web_sources as web

DB_NAME = "journal_state.sqlite3"
SOURCE_LABELS = {
    "crossref": "Crossref", "crossref_created": "Crossref DOI 登记", "openalex": "OpenAlex", "europepmc": "Europe PMC",
    "rss": "出版商 RSS", "cnki_rss": "知网 RSS", "archive": "期刊官网", "nber": "NBER 官方元数据",
}
STATUS_LABELS = {
    "complete": "范围查询完成", "empty": "已查来源无新增", "partial": "部分来源失败",
    "limited": "仅覆盖滚动订阅或单期", "incomplete": "部分来源尚未覆盖", "failed": "采集失败",
    "unsupported": "尚无可用来源", "untried": "等待首次采集", "unverified": "本期未核实",
}


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def from_row(raw, first_seen=""):
    paper = papers.normalize_paper(papers.Paper(**json.loads(raw)))
    paper.first_seen_date = first_seen[:10] or paper.first_seen_date
    return paper


def _aliases(paper):
    url = web.article_url(paper.publisher_url)
    pii = paper.pii.upper()
    source = paper.source_id
    if source.startswith(("https://", "http://")) and url and web.article_url(source) != url:
        source = ""
    return {value for value in (paper.doi, source, url, paper.identity_alias, web.cnki_rss_identity(paper),
                                f"pii:{pii}" if re.fullmatch(r"S[0-9A-Z]{16,18}", pii) else "") if value}


def setup_db(db):
    _setup_v4(db)
    if db.execute("PRAGMA user_version").fetchone()[0] >= 5:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] < 5:
            db.execute("CREATE INDEX IF NOT EXISTS runs_by_span ON runs(date_end,date_start)")
            db.execute("PRAGMA user_version=5")


def _setup_v4(db):
    _setup_v3(db)
    if db.execute("PRAGMA user_version").fetchone()[0] >= 4:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] < 4:
            db.execute("""CREATE TABLE IF NOT EXISTS source_retry (
                name TEXT PRIMARY KEY, until TEXT NOT NULL, failures INTEGER NOT NULL, reason TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS runs_by_mode_end ON runs(mode,date_end,started_at)")
            db.execute("PRAGMA user_version=4")


def _setup_v3(db):
    _setup_v2(db)
    if db.execute("PRAGMA user_version").fetchone()[0] >= 3:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] >= 3:
            return
        groups = {}
        for journal, key, raw, seen, last in db.execute(
            "SELECT journal,doi,payload,first_seen,last_seen FROM papers"
        ).fetchall():
            paper = from_row(raw, seen)
            if papers.journal_notice(paper.title):
                db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=?", (journal, key))
            elif identity := web.cnki_rss_identity(paper):
                groups.setdefault((journal, identity), []).append((key, paper, last))
        for (journal, identity), group in groups.items():
            if len({paper.doi for _, paper, _ in group if paper.doi}) > 1:
                continue
            if len({paper.date for _, paper, _ in group if paper.date}) > 1:
                continue
            if len({papers.plain(paper.abstract) for _, paper, _ in group}) > 1:
                continue
            for key, _, _ in group:
                _save_aliases(db, journal, key, (identity,))
            if len(group) > 1:
                _, paper, last = max(group, key=lambda row: row[2])
                upsert(db, journal, paper, last, observed=False)
        db.execute("PRAGMA user_version=3")


def _setup_v2(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version >= 2:
            return
        db.execute("""CREATE TABLE IF NOT EXISTS papers (
            journal TEXT NOT NULL, doi TEXT NOT NULL, publication_date TEXT NOT NULL,
            registry_date TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(journal, doi)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS papers_by_date ON papers(publication_date, registry_date)")
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, mode TEXT NOT NULL,
            date_start TEXT NOT NULL, date_end TEXT NOT NULL, checks TEXT NOT NULL, counts TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS paper_aliases (
            journal TEXT NOT NULL, alias TEXT NOT NULL, record_key TEXT NOT NULL,
            PRIMARY KEY(journal, alias, record_key)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS paper_alias_owner ON paper_aliases(journal,record_key)")
        db.execute("""CREATE TABLE IF NOT EXISTS source_health (
            source TEXT PRIMARY KEY, started_at TEXT NOT NULL, last_success TEXT NOT NULL,
            date_start TEXT NOT NULL, date_end TEXT NOT NULL, records INTEGER NOT NULL,
            error TEXT NOT NULL, coverage TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS feed_observations (
            journal TEXT NOT NULL, started_at TEXT NOT NULL, record_key TEXT NOT NULL,
            PRIMARY KEY(journal, started_at, record_key)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS abstract_jobs (
            journal TEXT NOT NULL, record_key TEXT NOT NULL, queued_at TEXT NOT NULL,
            attempts INTEGER NOT NULL, due_at TEXT NOT NULL,
            PRIMARY KEY(journal,record_key)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS abstract_jobs_due ON abstract_jobs(due_at,attempts,queued_at)")
        db.execute("""CREATE TABLE IF NOT EXISTS abstract_cooldowns (
            host TEXT PRIMARY KEY, until TEXT NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS publication_events (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, week_end TEXT NOT NULL,
            completed_at TEXT NOT NULL, status TEXT NOT NULL, report TEXT NOT NULL,
            errors TEXT NOT NULL
        )""")
        # Previous URL aliases stripped some parameters that may identify distinct articles.
        db.execute("DELETE FROM paper_aliases WHERE alias LIKE 'https://%' OR alias LIKE 'http://%'")
        old_rows = db.execute("SELECT journal,doi,payload,first_seen FROM papers").fetchall()
        for journal, key, raw, timestamp in old_rows:
            paper = from_row(raw, timestamp)
            if not version:
                db.execute("UPDATE papers SET publication_date=?,payload=? WHERE journal=? AND doi=?",
                           (paper.date, encode(asdict(paper)), journal, key))
            _save_aliases(db, journal, key, _aliases(paper))
            sync_abstract_job(db, journal, key, paper, timestamp)
        if not version:
            for started, begin, end, raw in db.execute(
                "SELECT started_at,date_start,date_end,checks FROM runs ORDER BY id"
            ).fetchall():
                save_health(db, started, begin, end, json.loads(raw))
        else:
            db.execute("""UPDATE source_health SET coverage='snapshot'
                WHERE source LIKE '%.archive' OR source LIKE '%.custom-%'""")
        db.execute("PRAGMA user_version=2")


def save_health(db, started, begin, end, checks):
    for name, check in checks.items():
        if not check.get("attempted", True):
            continue
        error = check.get("error", "")
        coverage = source_coverage(name, check)
        db.execute("""INSERT INTO source_health VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(source) DO UPDATE SET
                last_success=max(source_health.last_success, excluded.last_success),
                started_at=max(source_health.started_at, excluded.started_at),
                date_start=CASE WHEN excluded.started_at >= source_health.started_at THEN excluded.date_start ELSE source_health.date_start END,
                date_end=CASE WHEN excluded.started_at >= source_health.started_at THEN excluded.date_end ELSE source_health.date_end END,
                records=CASE WHEN excluded.started_at >= source_health.started_at THEN excluded.records ELSE source_health.records END,
                error=CASE WHEN excluded.started_at >= source_health.started_at THEN excluded.error ELSE source_health.error END,
                coverage=CASE WHEN excluded.started_at >= source_health.started_at THEN excluded.coverage ELSE source_health.coverage END
        """, (name, started, "" if error else started, begin, end, check.get("count", 0), error, coverage))


def issue_date_source(name):
    category = name.split(".", 1)[-1]
    return category == "archive" or category.startswith("custom-")


COVERAGE_POLICY = 3


def needs_coverage_recheck(name, check):
    return (issue_date_source(name) and not check.get("error") and check.get("coverage") == "window"
            and check.get("policy", 1) < COVERAGE_POLICY)


def source_coverage(name, check):
    mode = check.get("coverage", "window")
    category = name.split(".", 1)[-1]
    if category in {"rss", "cnki_rss", "crossref_created"} or name == "cities.crossref":
        return "snapshot"
    if check.get("policy", 1) < COVERAGE_POLICY and issue_date_source(name):
        return "snapshot"
    return mode


def source_health(db):
    policies = dict(db.execute("""SELECT h.source, max(json_extract(j.value,'$.policy'))
        FROM source_health h JOIN runs r ON r.started_at=h.started_at
        JOIN json_each(r.checks) j ON j.key=h.source
        WHERE h.coverage='window'
          AND (h.source LIKE '%.archive' OR h.source LIKE '%.custom-%')
        GROUP BY h.source"""))
    return {
        name: {"checked_at": started, "last_success": success, "begin": begin, "end": end,
               "count": count, "error": error,
               "coverage": source_coverage(name, {"coverage": coverage, "policy": policies.get(name) or 1})}
        for name, started, success, begin, end, count, error, coverage in db.execute(
            "SELECT source,started_at,last_success,date_start,date_end,records,error,coverage FROM source_health"
        )
    }


def _save_aliases(db, journal, key, aliases):
    db.executemany("INSERT OR IGNORE INTO paper_aliases VALUES (?,?,?)",
                   ((journal, alias, key) for alias in aliases))


def _related(db, journal, paper):
    candidates = _aliases(paper)
    if not candidates:
        return [], []
    marks = ",".join("?" for _ in candidates)
    matched = db.execute(f"""SELECT doi,first_seen,last_seen,payload FROM papers
        WHERE journal=? AND doi IN (
            SELECT record_key FROM paper_aliases WHERE journal=? AND alias IN ({marks})
            UNION SELECT ?
        )""", (journal, journal, *candidates, paper.key)).fetchall()
    related, conflicts = [], []
    for row in matched:
        key, _, _, raw = row
        old = json.loads(raw)
        same_doi = bool(paper.doi and paper.doi == key)
        different_doi = paper.doi and web.DOI.fullmatch(key) and paper.doi != key
        same_title = bool(papers.title_key(paper.title) and papers.title_key(paper.title) == papers.title_key(old["title"]))
        old_url, new_url = web.article_url(old.get("publisher_url")), web.article_url(paper.publisher_url)
        uncertain_legacy_key = (key.startswith("https://") and key == paper.key and old_url and new_url
                                and old_url != new_url and old_url not in candidates)
        if same_doi or (not different_doi and same_title and not uncertain_legacy_key):
            related.append(row)
        else:
            conflicts.append(row)
    if not paper.doi and sum(bool(web.DOI.fullmatch(row[0])) for row in related) > 1:
        conflicts.extend(row for row in related if row[0] != paper.key)
        related = [row for row in related if row[0] == paper.key]
    return related, conflicts


def _date_rank(label):
    if any(word in label for word in ("出版商", "官网", "Nature RSS", "INFORMS RSS")):
        return 3
    return 2 if "Crossref" in label or "Europe PMC" in label else 1


def merge(paper, other, *, prefer_other=False):
    """Merge fields independently so a new source can add evidence without removing older evidence."""
    for field in ("authors", "publisher_url", "article_type", "registry_date", "pii", "rss_date",
                  "feed_source", "source_id", "identity_source", "volume", "issue", "issue_period",
                  "open_landing_url", "identity_note", "identity_alias", "language"):
        value = getattr(other, field)
        if value and (prefer_other or not getattr(paper, field)):
            setattr(paper, field, value)
    for kind, _ in papers.DATE_TYPES:
        name, label = kind + "_date", kind + "_source"
        value, origin = getattr(other, name), getattr(other, label)
        old = getattr(paper, name)
        rank, old_rank = _date_rank(origin), _date_rank(getattr(paper, label))
        if value and (not old or rank > old_rank or (prefer_other and rank == old_rank)):
            setattr(paper, name, value)
            setattr(paper, label, origin)
    paper.access = access.prefer(paper.access, other.access)
    papers.merge_abstract(paper, other)
    return papers.normalize_paper(paper)


def upsert(db, journal, paper, stamp, *, observed=True):
    paper = papers.normalize_paper(paper)
    if not paper.doi and (identity := web.cnki_rss_identity(paper)):
        paper.source_id = identity
    related, conflicts = _related(db, journal, paper)
    aliases = _aliases(paper)
    if conflicts:
        paper.identity_note = papers.IDENTITY_CONFLICT
        if not paper.doi and any(row[0] == paper.key for row in conflicts):
            papers.separate_identity(paper, paper.key)
        for key, _, _, raw in conflicts:
            previous = json.loads(raw)
            if previous.get("identity_note") != papers.IDENTITY_CONFLICT:
                previous["identity_note"] = papers.IDENTITY_CONFLICT
                db.execute("UPDATE papers SET payload=? WHERE journal=? AND doi=?",
                           (encode(previous), journal, key))
    first_seen = last_seen = stamp
    if related and not observed:
        first_seen = min(row[1] for row in related)
        last_seen = max(row[2] for row in related)
    for key, seen, last, raw in related:
        if not paper.doi and web.DOI.fullmatch(key):
            paper.doi = key
        first_seen, last_seen = min(seen, first_seen), max(last, last_seen)
        merge(paper, from_row(raw, seen), prefer_other=last > stamp)
        aliases.update(row[0] for row in db.execute(
            "SELECT alias FROM paper_aliases WHERE journal=? AND record_key=?", (journal, key)))
    final_key = paper.key
    for key, _, _, _ in related:
        if key != final_key:
            db.execute("""INSERT OR IGNORE INTO feed_observations
                SELECT journal,started_at,? FROM feed_observations WHERE journal=? AND record_key=?
            """, (final_key, journal, key))
            db.execute("DELETE FROM feed_observations WHERE journal=? AND record_key=?", (journal, key))
            db.execute("""INSERT OR IGNORE INTO abstract_jobs
                SELECT journal,?,queued_at,attempts,due_at FROM abstract_jobs WHERE journal=? AND record_key=?
            """, (final_key, journal, key))
            db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=?", (journal, key))
            db.execute("DELETE FROM papers WHERE journal=? AND doi=?", (journal, key))
            db.execute("DELETE FROM paper_aliases WHERE journal=? AND record_key=?", (journal, key))
    paper.first_seen_date = first_seen[:10]
    db.execute("""INSERT INTO papers VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(journal,doi) DO UPDATE SET
            publication_date=excluded.publication_date, registry_date=excluded.registry_date,
            first_seen=excluded.first_seen, last_seen=excluded.last_seen, payload=excluded.payload
    """, (journal, paper.key, paper.date, paper.registry_date, first_seen, last_seen, encode(asdict(paper))))
    _save_aliases(db, journal, paper.key, aliases | _aliases(paper))
    if observed:
        sync_abstract_job(db, journal, paper.key, paper, stamp)
    return paper


def needs_abstract(paper):
    return web.needs_article_check(paper)


def sync_abstract_job(db, journal, key, paper, stamp):
    if not needs_abstract(paper):
        db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=?", (journal, key))
        return
    prior = paper.abstract_checked_at
    due = (datetime.fromisoformat(prior) + timedelta(days=2)).isoformat() if prior else stamp
    db.execute("INSERT OR IGNORE INTO abstract_jobs VALUES (?,?,?,?,?)", (journal, key, stamp, int(bool(prior)), due))


def window_records(db, start, week, end, keys):
    rows = {key: [] for key in keys}
    pending = {}
    for key, raw, stamp in db.execute("""SELECT journal,payload,first_seen FROM papers
        WHERE publication_date BETWEEN ? AND ?
           OR (publication_date='' AND registry_date BETWEEN ? AND ?)
        ORDER BY publication_date DESC,doi
    """, (start, end, week, end)):
        if key in rows:
            paper = from_row(raw, stamp)
            if papers.journal_notice(paper.title):
                continue
            if paper.date:
                rows[key].append(paper)
            elif papers.registry_candidate_in_window(paper, week, end):
                pending.setdefault(key, []).append(paper)
    return rows, pending


def dated_feed_records(db, begin, end, keys):
    keys = tuple(keys)
    found = {}
    if not keys:
        return found
    marks = ",".join("?" for _ in keys)
    for key, raw, seen in db.execute(f"""SELECT journal,payload,first_seen FROM papers
        WHERE publication_date='' AND journal IN ({marks})
          AND json_extract(payload,'$.rss_date') BETWEEN ? AND ?
        ORDER BY json_extract(payload,'$.rss_date') DESC,doi
    """, (*keys, begin, end)):
        paper = from_row(raw, seen)
        if papers.rss_candidate_in_window(paper, begin, end) and not papers.journal_notice(paper.title):
            found.setdefault(key, []).append(paper)
    return found


def observed_feed(db, journal, stamps):
    keys = set(stamps)
    if not keys:
        return []
    marks = ",".join("?" for _ in keys)
    records = (from_row(raw, seen) for raw, seen in db.execute(f"""
        SELECT payload,first_seen FROM papers AS p WHERE p.journal=? AND p.doi IN (
            SELECT record_key FROM feed_observations WHERE journal=? AND started_at IN ({marks})
        ) ORDER BY p.doi
    """, (journal, journal, *keys)))
    return [paper for paper in records if not papers.journal_notice(paper.title)]


def latest_feed_snapshot(db, journal):
    stamp, = db.execute("SELECT max(started_at) FROM feed_observations WHERE journal=?", (journal,)).fetchone()
    return stamp, observed_feed(db, journal, (stamp,)) if stamp else []


def feed_history(db, journal):
    records = (from_row(raw, seen) for raw, seen in db.execute("""
        SELECT p.payload,p.first_seen FROM papers AS p JOIN (
            SELECT record_key,max(started_at) AS seen FROM feed_observations
            WHERE journal=? GROUP BY record_key
        ) AS observed ON p.doi=observed.record_key
        WHERE p.journal=? ORDER BY observed.seen DESC,p.doi
    """, (journal, journal)))
    return [paper for paper in records if not papers.journal_notice(paper.title)]


def coverage_status(checks, count, *, candidates=0):
    if not checks:
        return "unsupported"
    good = [item for item in checks.values() if not item.get("error")]
    if not good:
        return "failed"
    if len(good) != len(checks):
        return "partial"
    if not any(item.get("coverage") == "window" for item in good):
        return "limited"
    if not count and candidates:
        return "unverified"
    return "complete" if count else "empty"
