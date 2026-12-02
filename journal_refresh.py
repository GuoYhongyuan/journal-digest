"""Low-priority refresh for the local desktop reader."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from threading import Lock, Thread, Timer
from time import sleep, time

import journal_catalog as catalog
import journal_store as store
import journal_weekly as weekly

LOG = logging.getLogger(__name__)
FIRST_DELAY = 12
JOURNAL_GAP = 5


class ReaderRefresh:
    def __init__(self, state, manual_runs, *, clock=None, wait=sleep):
        self.state = state
        self.manual_runs = manual_runs
        self.clock = clock or (lambda: datetime.now(weekly.BEIJING))
        self.wait = wait
        self.lock = Lock()
        self.worker = None
        self.retry_timer = None
        self.retry_window = None
        self.unrecorded_retries = {}
        self.last_request = 0
        self.progress = {"phase": "idle", "done": 0, "total": 0, "pending": 0, "updated": 0, "retry_at": ""}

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
            if self.retry_timer is not None:
                self.retry_timer.cancel()
                self.retry_timer = None
            self.progress.update(done=0, total=0, pending=0, issue_pending=False)
            self.launch()

    def launch(self, retry_end=None):
        self.progress.update(phase="queued", journal="", retry_at="")
        self.worker = Thread(target=self.run, args=(retry_end,), name="journal-background-refresh", daemon=True)
        self.worker.start()

    def schedule_retry(self, end, retry_at):
        # Called with the lock held. An opening page can replace this timer with a new scan.
        def resume():
            with self.lock:
                if self.retry_timer is timer:
                    self.retry_timer = None
                    self.launch(end)

        delay = max(0.0, (retry_at - self.clock()).total_seconds())
        timer = Timer(delay, resume)
        timer.daemon = True
        self.retry_timer = timer
        timer.start()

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

    def run(self, retry_end=None):
        retry_at = None
        try:
            now = self.clock()
            end = retry_end or now.date()
            begin = end - (weekly.DAILY_WINDOW - 1) * weekly.DAY
            journals = tuple(journal for journal in catalog.read_catalog(self.state) if journal.active)
            known = weekly.rolling_checks(self.state, end)
            planned = {}
            for journal in journals:
                names = {name for group in weekly.source_groups(begin, end, (journal,)) for name in group}
                if names:
                    planned[journal.key] = names
            if self.retry_window != end:
                self.unrecorded_retries.clear()
                self.retry_window = end
            for name in set(self.unrecorded_retries) - set().union(*planned.values()):
                del self.unrecorded_retries[name]
            for name, delayed_until in tuple(self.unrecorded_retries.items()):
                saved = known.get(name)
                if saved is not None and not saved["error"]:
                    del self.unrecorded_retries[name]
                    continue
                item = saved or {"error": "后台采集失败"}
                recorded_until = item.get("retry_at")
                if not recorded_until or datetime.fromisoformat(recorded_until) < delayed_until:
                    known[name] = {**item, "retry_at": delayed_until.isoformat()}
            target = self.recovery_target(now) if planned and retry_end is None else None
            eligible = []
            done = 0
            for journal in journals:
                names = planned.get(journal.key)
                if not names:
                    continue
                failures = {name: known.get(name, {"error": "待采集"}) for name in names
                            if name not in known or known[name]["error"]}
                if not failures:
                    done += 1
                    continue
                due = {name for name, item in failures.items()
                       if (datetime.fromisoformat(item["retry_at"]) <= now if item.get("retry_at")
                           else retry_end is None)}
                if due:
                    eligible.append((journal, due))
            deferred = len(planned) - done - len(eligible)
            self.change(total=len(planned), done=done, pending=deferred)
            if retry_end is None and (eligible or target):
                self.wait(FIRST_DELAY)
            for index, (journal, due) in enumerate(eligible):
                if index:
                    self.wait(JOURNAL_GAP)
                self.wait_for_manual()
                current = self.clock()
                if retry_end is None and current.date() != end:
                    break
                self.change(phase="collecting", journal=journal.title)
                try:
                    only = due if retry_end is not None else None
                    checks, _ = weekly.collect_window(self.state, "refresh", begin, end, current.isoformat(),
                                                      (journal,), only=only)
                except (OSError, sqlite3.Error, ValueError):
                    LOG.exception("背景采集失败：%s", journal.key)
                    deferred += 1
                    retry_deadline = self.clock() + timedelta(minutes=15)
                    for name in due:
                        # Allow recovery after a collector-level failure without repeatedly taking the lock.
                        existing = known.get(name, {})
                        self.unrecorded_retries[name] = retry_deadline
                        known[name] = {**existing, "error": existing.get("error") or "后台采集失败",
                                       "retry_at": retry_deadline.isoformat()}
                else:
                    known.update(checks)
                    for name in checks:
                        self.unrecorded_retries.pop(name, None)
                    if all(name in known and not known[name]["error"] for name in planned[journal.key]):
                        done += 1
                    else:
                        deferred += 1
                    if any(not item["error"] and not item.get("reused_from") for item in checks.values()):
                        self.change(updated=self.clock().timestamp())
                self.change(done=done, pending=deferred)
            issue_pending = retry_end is not None and self.status().get("issue_pending", False)
            if target and self.recovery_target(self.clock()) == target:
                if eligible:
                    self.wait(JOURNAL_GAP)
                self.wait_for_manual()
                self.change(phase="recovering", journal="")
                try:
                    issue_pending = bool(weekly.collect_issue(self.state, "catch-up", target, self.clock(), journals))
                except Exception:
                    LOG.exception("后台补查往期周报失败：%s", target)
                    issue_pending = True
            pending = len(planned) - done
            phase = "paused" if pending or issue_pending else "complete" if planned else "idle"
            times = [datetime.fromisoformat(item["retry_at"]) for names in planned.values() for name in names
                     if (item := known.get(name)) and item["error"] and item.get("retry_at")]
            if times:
                retry_at = max(min(times), self.clock() + timedelta(seconds=JOURNAL_GAP))
            final = dict(phase=phase, pending=pending, done=done, issue_pending=issue_pending, journal="")
        except Exception:
            LOG.exception("后台更新中断")
            final = dict(phase="failed", journal="")
        finally:
            with self.lock:
                self.worker = None
                self.progress.update(final, retry_at=retry_at.isoformat() if retry_at else "")
                if retry_at:
                    self.schedule_retry(end, retry_at)
