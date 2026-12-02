"""Persistent, bounded article-page queue for manual and scheduled collections."""

from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import journal_monitor_pilot as papers
import journal_store as store
import journal_web_sources as web


def queue_counts(db, keys):
    awaiting = set(keys)
    return {key: count for key, count in db.execute(
        "SELECT journal,count(*) FROM abstract_jobs GROUP BY journal"
    ) if key in awaiting}


def summary(db, key):
    counts = dict.fromkeys(("abstract", "dates", "authors"), 0)
    next_due = ""
    rows = db.execute("""SELECT p.payload,q.due_at FROM abstract_jobs q JOIN papers p
        ON q.journal=p.journal AND q.record_key=p.doi WHERE q.journal=?""", (key,))
    for raw, due in rows:
        paper = store.from_row(raw)
        counts["abstract"] += papers.abstract_rank(paper) < 3
        counts["dates"] += web.needs_date_check(paper)
        counts["authors"] += not paper.authors
        next_due = min(next_due, due) if next_due else due
    last_check = db.execute("""SELECT max(json_extract(payload,'$.abstract_checked_at'))
        FROM papers WHERE journal=?""", (key,)).fetchone()[0] or ""
    return {**counts, "next_due": next_due, "last_check": last_check}

def queue_unverified_dates(db, keys, begin, end, stamp):
    keys = tuple(keys)
    if not keys:
        return 0
    marks = ",".join("?" for _ in keys)
    added = 0
    for journal, key, raw, seen in db.execute(f"""SELECT p.journal,p.doi,p.payload,p.first_seen
        FROM papers p WHERE p.journal IN ({marks}) AND NOT EXISTS (
            SELECT 1 FROM abstract_jobs q WHERE q.journal=p.journal AND q.record_key=p.doi)
          AND ((p.publication_date BETWEEN ? AND ? AND
                coalesce(json_extract(p.payload,'$.index_date'),'') <> '')
               OR (p.publication_date='' AND p.registry_date BETWEEN ? AND ?))
        """, (*keys, begin, end, begin, end)).fetchall():
        paper = store.from_row(raw, seen)
        if (papers.index_only(paper) or not paper.date) and web.needs_article_check(paper):
            store.sync_abstract_job(db, journal, key, paper, stamp)
            added += 1
    return added


def work(db, keys, stamp, *, limit=24):
    keys = tuple(keys)
    if not keys:
        return 0, 0
    anchor = datetime.fromisoformat(stamp)
    lease = (anchor + timedelta(minutes=18)).isoformat()
    placeholders = ",".join("?" for _ in keys)
    with db:
        db.execute("BEGIN IMMEDIATE")
        cooling = dict(db.execute("SELECT host,until FROM abstract_cooldowns WHERE until>?", (stamp,)))
        for name, until in db.execute("SELECT name,until FROM source_retry WHERE name LIKE 'host:%'"):
            local_until = datetime.fromisoformat(until).astimezone(anchor.tzinfo).isoformat()
            host = name.removeprefix("host:")
            if datetime.fromisoformat(until) > anchor.astimezone(timezone.utc):
                cooling[host] = max(cooling.get(host, ""), local_until)
        fresh, backlog = deque(), deque()
        recent = (anchor - timedelta(days=3)).isoformat()
        tasks = []
        per_host = Counter()
        for journal, key, attempts, queued, raw, first_seen in db.execute(f"""SELECT
            q.journal,q.record_key,q.attempts,q.queued_at,p.payload,p.first_seen
            FROM abstract_jobs AS q JOIN papers AS p ON q.journal=p.journal AND q.record_key=p.doi
            WHERE q.due_at<=? AND q.journal IN ({placeholders})
            ORDER BY q.due_at,q.queued_at,q.journal,q.record_key
        """, (stamp, *keys)):
            paper = store.from_row(raw, first_seen)
            urls = web.article_candidates(paper)
            ready = [urlsplit(url).hostname for url in urls if urlsplit(url).hostname not in cooling]
            if urls and not ready:
                continue
            host = ready[0] if ready else ""
            bucket = fresh if not attempts and queued >= recent else backlog
            bucket.append((host, journal, key, attempts, paper))
        # Share the available slots between newly discovered papers and overdue ones.
        first, second = (fresh, backlog) if anchor.date().toordinal() % 2 else (backlog, fresh)
        while (first or second) and len(tasks) < limit * 3:
            host, journal, key, attempts, paper = (first or second).popleft()
            first, second = second, first
            if per_host[host] >= 6:
                continue
            per_host[host] += 1
            tasks.append((journal, key, attempts, paper))
        db.executemany("UPDATE abstract_jobs SET due_at=? WHERE journal=? AND record_key=?",
                       ((lease, journal, key) for journal, key, _, _ in tasks))
    blocked = {}
    checked, recovered = web.enrich([task[3] for task in tasks], stamp, total=limit,
                                    blocked_hosts=cooling, blockages=blocked, queue_managed=True)
    with db:
        db.execute("BEGIN IMMEDIATE")
        for host, status in blocked.items():
            persisted = db.execute("SELECT until FROM source_retry WHERE name=?", (f"host:{host}",)).fetchone()
            duration = timedelta(hours=6 if status == 429 else 36)
            until = (datetime.fromisoformat(persisted[0]).astimezone(anchor.tzinfo).isoformat()
                     if status == 429 and persisted else (anchor + duration).isoformat())
            db.execute("""INSERT INTO abstract_cooldowns VALUES (?,?)
                ON CONFLICT(host) DO UPDATE SET until=max(abstract_cooldowns.until,excluded.until)
            """, (host, until))
            cooling[host] = max(cooling.get(host, ""), until)
        for journal, key, attempts, paper in tasks:
            if not db.execute("SELECT 1 FROM abstract_jobs WHERE journal=? AND record_key=? AND due_at=?",
                              (journal, key, lease)).fetchone():
                continue
            tried = paper.abstract_checked_at == stamp
            if tried or paper.abstract_status:
                paper = store.upsert(db, journal, paper, stamp, observed=False)
            if not store.needs_abstract(paper):
                db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=?", (journal, paper.key))
                if paper.key != key:
                    db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=? AND due_at=?",
                               (journal, key, lease))
                continue
            if tried:
                attempts += 1
            gap = (timedelta(days=min(14, 2 ** min(attempts, 4))) if tried else
                   timedelta(days=2) if paper.abstract_status == "no_link" else timedelta(minutes=30))
            host_due = [cooling.get(urlsplit(url).hostname, "") for url in web.article_candidates(paper)]
            expiry = max((anchor + gap).isoformat(), min(host_due, default=""))
            if paper.key == key:
                db.execute("UPDATE abstract_jobs SET due_at=?,attempts=? WHERE journal=? AND record_key=? AND due_at=?",
                           (expiry, attempts, journal, paper.key, lease))
            else:
                db.execute("DELETE FROM abstract_jobs WHERE journal=? AND record_key=? AND due_at=?",
                           (journal, key, lease))
                db.execute("""UPDATE abstract_jobs SET due_at=max(due_at,?), attempts=max(attempts,?)
                    WHERE journal=? AND record_key=?""", (expiry, attempts, journal, paper.key))
    return checked, recovered
