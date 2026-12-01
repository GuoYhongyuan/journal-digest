"""Low-priority refresh for the local desktop reader."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from threading import Lock, Thread
from time import sleep, time

import journal_catalog as catalog
import journal_store as store
import journal_weekly as weekly

LOG = logging.getLogger(__name__)
FIRST_DELAY = 12
JOURNAL_GAP = 18


class ReaderRefresh:
    def __init__(self, state, manual_runs, *, clock=None, wait=sleep):
        self.state = state
        self.manual_runs = manual_runs
        self.clock = clock or (lambda: datetime.now(weekly.BEIJING))
        self.wait = wait
        self.lock = Lock()
        self.worker = None
        self.last_request = 0
        self.progress = {"phase": "idle", "done": 0, "total": 0, "pending": 0, "updated": 0}

    def change(self, **values):
        with self.lock:
            self.progress.update(values)

    def status(self):
        with self.lock:
            return self.progress.copy()

    def start(self):
        with self.lock:
            now = time()
            if self.worker is not None or now - self.last_request < 60:
                return
            self.last_request = now
            self.progress.update(phase="queued", done=0, total=0, journal="", pending=0, issue_pending=False)
            self.worker = Thread(target=self.run, name="journal-background-refresh", daemon=True)
            self.worker.start()

    def wait_for_manual(self):
        while self.manual_runs.current is not None:
            self.change(phase="waiting")
            self.wait(10)

    def recovery_target(self, now):
        due = weekly.dates_for_report(now, "weekly", None)
        target = weekly.next_recovery_week(self.state, due)
        if target is None:
            return None
        path = self.state / store.DB_NAME
        if path.is_file():
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                seen = db.execute("SELECT 1 FROM sqlite_master WHERE name='publication_events'").fetchone()
                if seen and db.execute("""SELECT 1 FROM publication_events WHERE kind IN ('weekly','catch-up')
                    AND week_end=? AND completed_at>=? LIMIT 1""", (str(target), str(now.date()))).fetchone():
                    return None
        return target

    def run(self):
        try:
            now = self.clock()
            end = now.date()
            begin = end - (weekly.DAILY_WINDOW - 1) * weekly.DAY
            journals = tuple(journal for journal in catalog.read_catalog(self.state) if journal.active)
            known = weekly.rolling_checks(self.state, end)
            planned = {}
            for journal in journals:
                names = {name for group in weekly.source_groups(begin, end, (journal,)) for name in group}
                if names:
                    planned[journal.key] = names
            target = self.recovery_target(now) if planned else None
            eligible = []
            done = 0
            for journal in journals:
                names = planned.get(journal.key)
                if not names:
                    continue
                missing = [known.get(name, {"error": "待采集"}) for name in names]
                failures = [check for check in missing if check["error"]]
                if not failures:
                    done += 1
                elif any(not item.get("retry_at") or datetime.fromisoformat(item["retry_at"]) <= now
                         for item in failures):
                    eligible.append(journal)
            deferred = len(planned) - done - len(eligible)
            self.change(total=len(planned), done=done, pending=deferred)
            if eligible or target:
                self.wait(FIRST_DELAY)
            for index, journal in enumerate(eligible):
                if index:
                    self.wait(JOURNAL_GAP)
                self.wait_for_manual()
                current = self.clock()
                if current.date() != end:
                    break
                self.change(phase="collecting", journal=journal.title)
                try:
                    checks, _ = weekly.collect_window(self.state, "refresh", begin, end, current.isoformat(), (journal,))
                except (OSError, sqlite3.Error, ValueError):
                    LOG.exception("背景采集失败：%s", journal.key)
                    deferred += 1
                else:
                    if any(item["error"] for item in checks.values()):
                        deferred += 1
                    else:
                        done += 1
                    if any(item.get("attempted", True) and not item.get("reused_from") for item in checks.values()):
                        self.change(updated=self.clock().timestamp())
                self.change(done=done, pending=deferred)
            issue_pending = False
            if target and self.recovery_target(self.clock()) == target:
                if eligible:
                    self.wait(JOURNAL_GAP)
                self.wait_for_manual()
                self.change(phase="recovering", journal="")
                issue_pending = bool(weekly.collect_issue(self.state, "catch-up", target, self.clock(), journals))
            pending = len(planned) - done
            phase = "paused" if pending or issue_pending else "complete" if planned else "idle"
            self.change(phase=phase, pending=pending, done=done, issue_pending=issue_pending, journal="")
        except Exception:
            LOG.exception("后台更新中断")
            self.change(phase="failed", journal="")
        finally:
            with self.lock:
                self.worker = None
