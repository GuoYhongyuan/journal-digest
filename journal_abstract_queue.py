"""Persistent, bounded article-page queue for manual and scheduled collections."""

from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import journal_monitor_pilot as papers
import journal_store as store
import journal_web_sources as web


def queue_counts(db, keys):
    awaiting = set(keys)
    return {key: count for key, count in db.execute(
        "SELECT journal,count(*) FROM abstract_jobs GROUP BY journal"
    ) if key in awaiting}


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
        tasks = []
        per_host = Counter()
        for journal, key, attempts, raw, first_seen in db.execute(f"""SELECT
            q.journal,q.record_key,q.attempts,p.payload,p.first_seen
            FROM abstract_jobs AS q JOIN papers AS p ON q.journal=p.journal AND q.record_key=p.doi
            WHERE q.due_at<=? AND q.journal IN ({placeholders})
            ORDER BY q.attempts,q.queued_at,q.journal,q.record_key
        """, (stamp, *keys)):
            paper = store.from_row(raw, first_seen)
            urls = web.article_candidates(paper)
            ready = [urlsplit(url).hostname for url in urls if urlsplit(url).hostname not in cooling]
            if urls and not ready:
                continue
            host = ready[0] if ready else ""
            if per_host[host] >= 6:
                continue
            per_host[host] += 1
            tasks.append((journal, key, attempts, paper))
            if len(tasks) == limit * 3:
                break
        db.executemany("UPDATE abstract_jobs SET due_at=? WHERE journal=? AND record_key=?",
                       ((lease, journal, key) for journal, key, _, _ in tasks))
    blocked = {}
    checked, recovered = web.enrich([task[3] for task in tasks], stamp, total=limit,
                                    blocked_hosts=cooling, blockages=blocked, queue_managed=True)
    with db:
        db.execute("BEGIN IMMEDIATE")
        for host, status in blocked.items():
            duration = timedelta(hours=6 if status == 429 else 36)
            until = (anchor + duration).isoformat()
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
                continue
            if tried:
                attempts += 1
            gap = (timedelta(days=min(14, 2 ** min(attempts, 4))) if tried else
                   timedelta(days=2) if paper.abstract_status == "no_link" else timedelta(minutes=30))
            host_due = [cooling.get(urlsplit(url).hostname, "") for url in web.article_candidates(paper)]
            expiry = max((anchor + gap).isoformat(), min(host_due, default=""))
            db.execute("UPDATE abstract_jobs SET due_at=?,attempts=? WHERE journal=? AND record_key=? AND due_at=?",
                       (expiry, attempts, journal, paper.key, lease))
    return checked, recovered
