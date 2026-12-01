"""Offline regression tests for collection, publication, and local data."""

import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import journal_abstract_queue as queue
import journal_backup as backup
import journal_catalog as catalog
import journal_marks as marks
import journal_monitor_pilot as papers
import journal_net as net
import journal_refresh as refresh
import journal_report_chrome as reader
import journal_store as store
import journal_weekly as weekly

NOW = datetime(2026, 12, 6, 19, tzinfo=weekly.BEIJING)
TODAY = NOW.date()
START = TODAY - timedelta(days=20)
ISSN = ("1234-5679",)
JOURNALS = (catalog.Journal("first", "First Journal", ISSN, "Example Publisher"),
            catalog.Journal("second", "Second Journal", ISSN, "Example Publisher"))
TEMP_ROOT = os.environ.get("JOURNAL_TEST_TMP")


class TestCollection(unittest.TestCase):
    def test_rate_limit_is_persisted_and_other_sources_continue(self):
        calls = []
        def request(host, limited=False):
            def fetch():
                url = f"https://{host}/works"
                with net.request(url):
                    calls.append(host)
                    if limited:
                        raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, None)
                    return {}
            return fetch

        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            path = Path(folder) / store.DB_NAME
            plans = [{"first.openalex": request(net.OPENALEX, limited=True),
                      "second.openalex": request(net.OPENALEX),
                      "first.crossref": request("api.crossref.org")}]
            elapsed = [0.0]
            def wait(seconds):
                elapsed[0] += seconds
            with closing(sqlite3.connect(path)) as db:
                store.setup_db(db)
                pacer = net.Pacer(db, now=lambda: NOW, tick=lambda: elapsed[0], wait=wait)
                with patch.object(weekly, "source_groups", return_value=plans), net.activate(pacer):
                    result = weekly.check_sources(START, TODAY, JOURNALS, pacer=pacer)
                self.assertEqual(calls, [net.OPENALEX, "api.crossref.org"])
                self.assertEqual(elapsed[0], net.REQUEST_GAP)
                self.assertTrue(result["first.openalex"].attempted)
                self.assertFalse(result["second.openalex"].attempted)
                self.assertFalse(result["first.crossref"].error)
            with closing(sqlite3.connect(path)) as db:
                before = net.Pacer(db, now=lambda: NOW + timedelta(seconds=119))
                after = net.Pacer(db, now=lambda: NOW + timedelta(seconds=121))
                with self.assertRaises(net.Deferred):
                    before.before(net.OPENALEX)
                after.before(net.OPENALEX)

    def test_opening_spaces_journals_and_daily_reuses_successes(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            worker = refresh.ReaderRefresh(state, SimpleNamespace(current=None), clock=lambda: NOW, wait=Mock())
            paths = []
            def plan(_start, _end, journals):
                entries = {}
                for journal in journals:
                    def collect(journal=journal):
                        paths.append(journal.key)
                        return {}
                    entries[f"{journal.key}.crossref"] = collect
                return [entries]
            with (patch.object(catalog, "read_catalog", return_value=JOURNALS),
                  patch.object(weekly, "source_groups", side_effect=plan),
                  patch.object(worker, "recovery_target", return_value=None)):
                worker.run()
                self.assertEqual(paths, ["first", "second"])
                self.assertEqual([call.args[0] for call in worker.wait.call_args_list],
                                 [refresh.FIRST_DELAY, refresh.JOURNAL_GAP])
                self.assertEqual(worker.status()["phase"], "complete")
                worker.run()
                self.assertEqual(paths, ["first", "second"])
                checks, _ = weekly.collect_window(state, "collect", START, TODAY, NOW.isoformat(), JOURNALS)
                self.assertEqual(paths, ["first", "second"])
                self.assertTrue(all(item["reused_from"] for item in checks.values()))
                prior = weekly.collected_issue(state, TODAY - weekly.DAY, JOURNALS)
                self.assertEqual(set(prior), set(checks))

    def test_registry_discovery_does_not_set_publication_date(self):
        registered = {"DOI": "10.1234/example", "ISSN": list(ISSN), "title": ["Example paper"],
                      "created": {"date-time": str(TODAY) + "T04:00:00Z"}}
        pub = {"DOI": "10.1234/dated", "ISSN": list(ISSN), "title": ["Dated paper"],
               "published-online": {"date-parts": [[TODAY.year, TODAY.month, TODAY.day]]}}
        with patch.object(catalog, "crossref_message", return_value={"items": [registered, pub]}) as mocked:
            records = catalog.crossref_registration(ISSN, START, TODAY)
        self.assertIn("from-created-date", mocked.call_args.args[0])
        record = records[registered["DOI"]]
        self.assertEqual(record.registry_date, str(TODAY))
        self.assertEqual(record.date, "")
        self.assertEqual(records[pub["DOI"]].date, str(TODAY))
        self.assertEqual(store.source_coverage("first.crossref_created", {"coverage": "window"}), "snapshot")
        with closing(sqlite3.connect(":memory:")) as db, db:
            store.setup_db(db)
            store.upsert(db, "first", record, NOW.isoformat())
            main, pending = store.window_records(db, str(START), str(START), str(TODAY), ("first",))
            self.assertEqual(main["first"], [])
            self.assertEqual([candidate.doi for candidate in pending["first"]], [record.doi])
            published = papers.Paper(record.doi, record.title, "", online_date=str(TODAY),
                                     online_source="Verified publisher")
            store.upsert(db, "first", published, NOW.isoformat())
            main, pending = store.window_records(db, str(START), str(START), str(TODAY), ("first",))
            self.assertEqual([item.doi for item in main["first"]], [record.doi])
            self.assertFalse(pending.get("first"))

    def test_weekly_reuses_success_and_only_fetches_missing_source(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            calls = []
            def first_source():
                calls.append("first")
                return {}
            def second_source():
                calls.append("second")
                return {}
            plans = [{"first.crossref": first_source, "second.crossref": second_source}]
            with (patch.object(weekly, "source_groups", return_value=plans), redirect_stdout(io.StringIO())):
                weekly.collect_window(state, "refresh", START, TODAY, NOW.isoformat(), JOURNALS,
                                      only={"first.crossref"})
                cutoff = TODAY - weekly.DAY
                self.assertEqual(weekly.collect_issue(state, "weekly", cutoff, NOW, JOURNALS), 0)
                self.assertTrue(weekly.valid_report(weekly.archive_path(state, cutoff)))
                self.assertEqual(calls, ["first", "second"])
                self.assertEqual(weekly.collect_issue(state, "weekly", cutoff, NOW, JOURNALS), 0)
                self.assertEqual(calls, ["first", "second"])

    def test_queue_gives_fresh_and_overdue_records_an_attempt(self):
        with closing(sqlite3.connect(":memory:")) as db:
            store.setup_db(db)
            old = NOW - timedelta(days=5)
            for number, stamp in enumerate([old] * 4 + [NOW] * 4):
                paper = papers.Paper(f"10.1234/{number}", f"Paper {number}", "",
                                     publisher_url=f"https://publisher.example/article/{number}")
                store.upsert(db, "first", paper, stamp.isoformat())
            db.commit()
            selected = []
            def enrich(records, stamp, *, total, **_):
                for paper in records[:total]:
                    selected.append(int(paper.doi.rsplit("/", 1)[1]))
                    paper.abstract_checked_at = stamp
                return len(selected), 0
            with patch.object(queue.web, "enrich", side_effect=enrich):
                self.assertEqual(queue.work(db, ("first",), NOW.isoformat(), limit=4), (4, 0))
            self.assertEqual(sum(number < 4 for number in selected), 2)
            self.assertEqual(queue.summary(db, "first")["abstract"], 8)
            self.assertEqual(queue.summary(db, "first")["authors"], 8)

    def test_daily_status_and_opening_checks_for_a_missed_issue(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
                stamp = NOW.isoformat()
                results = {"first.crossref": {"error": ""}, "first.openalex": {"error": "429"}}
                with db:
                    db.execute("INSERT INTO runs(started_at,mode,date_start,date_end,checks,counts) VALUES(?,?,?,?,?,?)",
                               (stamp, "collect", str(START), str(TODAY), json.dumps(results), "{}"))
                    weekly.save_publication(db, "daily", TODAY, NOW, "partial", None, [])
            self.assertEqual(weekly.daily_status(state, NOW)["status"], "partial")
            self.assertIn("1/2", reader.daily_caption(weekly.daily_status(state, NOW)))
            self.assertEqual(weekly.daily_status(state, NOW + weekly.DAY)["status"], "missed")
            worker = refresh.ReaderRefresh(state, SimpleNamespace(current=None))
            self.assertEqual(worker.recovery_target(NOW), TODAY - weekly.DAY)
            weekly.record_publication(state, "catch-up", TODAY - weekly.DAY, NOW, "failed", None, [])
            self.assertIsNone(worker.recovery_target(NOW))

    def test_marks_update_publication_basis_and_link_from_library(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
                with db:
                    store.upsert(db, "first", papers.Paper("10.1234/current", "Current title", "Example Author",
                                 online_date=str(TODAY), online_source="Published online",
                                 publisher_url="https://journal.example/current"), NOW.isoformat())
            with marks.ReadingMarks(state, state / marks.DB_NAME, "test") as shelf:
                record = {"journal": "first", "title": "Old title", "authors": "",
                          "basis": "DOI 登记日，发表日待核", "url": "https://journal.example/old"}
                shelf.refresh_metadata(record, "10.1234/current", {})
            self.assertEqual(record["basis"], f"{TODAY} · Published online")
            self.assertEqual(record["url"], "https://journal.example/current")
            self.assertEqual(record["authors"], "Example Author")


class TestBackup(unittest.TestCase):
    def test_backup_restore_and_sha_check(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            root = Path(folder)
            state, saved, restored = root / "周报运行", root / "backup", root / "restored"
            state.mkdir()
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
            report = state / "reports" / "weekly-2026-11-29_2026-12-05.html"
            report.parent.mkdir()
            report.write_text("fixture", encoding="utf-8")
            (state / "latest.json").write_text(json.dumps({"file": report.name}), encoding="utf-8")
            self.assertEqual(backup.backup(state, saved), 3)
            self.assertEqual(backup.restore(saved, restored), 3)
            self.assertEqual((restored / "reports" / report.name).read_text(encoding="utf-8"), "fixture")
            with self.assertRaises(FileExistsError):
                backup.restore(saved, restored)
            (saved / "reports" / report.name).write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "校验失败"):
                backup.restore(saved, root / "invalid")
            self.assertFalse((root / "invalid").exists())


if __name__ == "__main__":
    unittest.main()
