"""Offline regression tests for collection, publication, and local data."""

import io
import json
import os
import socket
import sqlite3
import ssl
import unittest
from contextlib import closing, redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

import journal_abstract_queue as queue
import journal_backup as backup
import journal_catalog as catalog
import journal_chinese as chinese
import journal_cnki_rss as cnki_rss
import journal_marks as marks
import journal_monitor_pilot as papers
import journal_net as net
import journal_refresh as refresh
import journal_report_chrome as reader
import journal_store as store
import journal_web_sources as web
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

    def test_evening_collection_rechecks_stale_sources_after_a_replay(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            morning = NOW.replace(hour=8, minute=15)
            near_evening = NOW.replace(hour=17, minute=45)
            evening = NOW.replace(hour=18, minute=30)
            paper = papers.Paper("10.1234/afternoon", "Afternoon publication", "Example",
                                 online_date=str(TODAY), online_source="Example Publisher")
            stale_source = Mock(side_effect=[{}, {paper.doi: paper}])
            fresh_source = Mock(return_value={})
            plan = [{"first.crossref": stale_source, "second.crossref": fresh_source}]
            with (patch.object(weekly, "source_groups", return_value=plan),
                  patch.object(weekly, "collect_access"), patch.object(queue, "work", return_value=(0, 0))):
                weekly.collect_window(state, "refresh", START, TODAY, morning.isoformat(), JOURNALS,
                                      only={"first.crossref"})
                weekly.collect_window(state, "refresh", START, TODAY, near_evening.isoformat(), JOURNALS)
                checks, _ = weekly.collect_window(state, "collect", START, TODAY, evening.isoformat(), JOURNALS)
            self.assertEqual(stale_source.call_count, 2)
            fresh_source.assert_called_once()
            self.assertEqual(checks["first.crossref"]["count"], 1)
            self.assertNotIn("reused_from", checks["first.crossref"])
            self.assertEqual(checks["second.crossref"]["reused_from"], near_evening.isoformat())
            weekly.record_publication(state, "daily", TODAY, evening, "complete", None, [])
            self.assertEqual(weekly.daily_status(state, evening)["reused"], [near_evening.isoformat()])
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                self.assertEqual(db.execute("SELECT doi FROM papers").fetchall(), [(paper.doi,)])

    def test_cooldown_timer_retries_only_the_due_sources(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            first = NOW + timedelta(minutes=1)
            second = NOW + timedelta(minutes=3)
            good_name, early_name, late_name = "first.crossref", "first.openalex", "first.publisher"
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
                with db:
                    for checks in (
                        {name: {"error": "", "count": 0} for name in (good_name, early_name, late_name)},
                        {early_name: {"error": "429", "retry_at": first.isoformat()},
                         late_name: {"error": "429", "retry_at": second.isoformat()}},
                    ):
                        db.execute("""INSERT INTO runs(started_at,mode,date_start,date_end,checks,counts)
                                   VALUES(?,?,?,?,?,?)""", (NOW.isoformat(), "refresh", str(START), str(TODAY),
                                                            json.dumps(checks), "{}"))
            good, early, late = (Mock(return_value={}) for _ in range(3))
            plan = [{good_name: good, early_name: early, late_name: late}]
            clock = Mock(return_value=NOW)
            worker = refresh.ReaderRefresh(state, SimpleNamespace(current=None), clock=clock, wait=Mock())
            with (patch.object(catalog, "read_catalog", return_value=JOURNALS[:1]),
                  patch.object(weekly, "source_groups", return_value=plan),
                  patch.object(worker, "recovery_target", return_value=None),
                  patch.object(refresh, "Timer") as timer, patch.object(refresh, "Thread") as thread):
                worker.run()
                self.assertEqual(worker.status()["retry_at"], first.isoformat())
                self.assertEqual(timer.call_args.args[0], 60)
                for fetch in (good, early, late):
                    fetch.assert_not_called()

                clock.return_value = first
                timer.call_args.args[1]()
                self.assertEqual(thread.call_args.kwargs["args"], (TODAY,))
                thread.call_args.kwargs["target"](*thread.call_args.kwargs["args"])
                early.assert_called_once()
                late.assert_not_called()
                self.assertEqual(worker.status()["phase"], "paused")
                self.assertEqual(worker.status()["retry_at"], second.isoformat())

                clock.return_value = second
                timer.call_args.args[1]()
                thread.call_args.kwargs["target"](*thread.call_args.kwargs["args"])
                self.assertEqual(worker.status()["phase"], "complete")
                self.assertFalse(worker.status()["retry_at"])
                good.assert_not_called()
                early.assert_called_once()
                late.assert_called_once()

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
                shelf.refresh_metadata(record, "10.1234/current")
            self.assertEqual(record["basis"], f"{TODAY} · Published online")
            self.assertEqual(record["url"], "https://journal.example/current")
            self.assertEqual(record["authors"], "Example Author")

    def test_user_added_indexed_journal_merges_overlapping_dois(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            journal = catalog.Journal("issn-00028282", "American Economic Review", ("0002-8282",), "AEA")
            doi = "10.1257/aer.20260001"
            conflict_doi = "10.1257/aer.20260002"
            cr_records = {
                doi: papers.Paper(doi, "Shared Title", "Alice", online_date=str(TODAY), online_source="Crossref 在线发表日"),
                conflict_doi: papers.Paper(conflict_doi, "Original Title", "Bob", online_date=str(TODAY), online_source="Crossref 在线发表日"),
            }
            created_records = {
                doi: papers.Paper(doi, "Shared Title", "Alice", registry_date=str(TODAY)),
                conflict_doi: papers.Paper(conflict_doi, "Different Title", "Bob", registry_date=str(TODAY)),
            }
            oa_records = {
                doi: papers.Paper(doi, "Shared Title", "Alice", abstract="Full OpenAlex abstract text for testing.",
                                  abstract_source="OpenAlex", abstract_kind="full", index_date=str(TODAY), index_source="OpenAlex"),
            }
            with (patch.object(catalog, "crossref_papers", return_value=cr_records),
                  patch.object(catalog, "crossref_registration", return_value=created_records),
                  patch.object(weekly, "generic_openalex", return_value=oa_records),
                  patch.object(weekly, "collect_access"),
                  patch.object(queue, "work", return_value=(0, 0))):
                checks, counts = weekly.collect_window(state, "collect", START, TODAY, NOW.isoformat(), (journal,))
            self.assertTrue(all(not item["error"] for item in checks.values()))
            self.assertEqual(counts[journal.key], 2)
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                rows = {row[0]: store.from_row(row[1]) for row in db.execute("SELECT doi,payload FROM papers")}
            self.assertEqual(rows[doi].registry_date, str(TODAY))
            self.assertEqual(rows[doi].abstract_source, "OpenAlex")
            self.assertEqual(rows[doi].identity_note, "")
            self.assertEqual(rows[conflict_doi].identity_note, papers.IDENTITY_CONFLICT)

    def test_monthly_archive_counts_as_window_coverage_up_to_today(self):
        today = datetime.now(weekly.BEIJING).date()
        start = today - timedelta(days=20)
        earlier = start - timedelta(days=15)
        recent_issue = today - timedelta(days=5)
        archive_html = (
            f'<html><head><title>地理学报</title></head><body>'
            f'<div class="gk_qi">{recent_issue.isoformat()}<a href="/CN/Y2026/V81/I11">11</a></div>'
            f'<div class="gk_qi">{earlier.isoformat()}<a href="/CN/Y2026/V81/I10">10</a></div>'
            f'</body></html>'
        ).encode("utf-8")
        issue_html = (
            f'<html><body><p>刊出日期：{recent_issue.isoformat()}</p>'
            f'<div class="article-l"><div class="j-title-1"><a href="/CN/article/1">测试论文</a></div>'
            f'<div class="j-volumn-doi"><a href="https://doi.org/10.11821/dlxb202611001">doi</a></div></div>'
            f'</body></html>'
        ).encode("utf-8")
        def fake_fetch(url):
            return issue_html if "/V81/I11" in url else archive_html
        with patch.object(papers, "fetch", side_effect=fake_fetch):
            result = weekly.geog_issues(start, today)
        self.assertEqual(result.coverage, "window")
        self.assertEqual(len(result.records), 1)
        journal = catalog.with_chinese_title(catalog.BUILT_INS[3])
        with patch.object(web, "fetch_public", return_value=("https://www.geog.com.cn/CN/Y2026/V81/I11", issue_html)):
            web_result = web.read_website(archive_html, "https://www.geog.com.cn/CN/archive_by_issues", journal, start, today)
        self.assertEqual(web_result.coverage, "window")

    def test_outdated_archives_and_legacy_coverage_are_unverified(self):
        today = datetime.now(weekly.BEIJING).date()
        start = today - timedelta(days=20)
        old_issue = (today - timedelta(days=400)).isoformat()
        previous_issue = (today - timedelta(days=430)).isoformat()
        archive_html = (
            '<html><title>地理学报</title>'
            f'<div class="gk_qi">{old_issue}<a href="/CN/Y2024/V81/I2">2</a></div>'
            f'<div class="gk_qi">{previous_issue}<a href="/CN/Y2024/V81/I1">1</a></div></html>'
        ).encode()
        with patch.object(papers, "fetch", return_value=archive_html):
            built_in = weekly.geog_issues(start, today)
        journal = catalog.with_chinese_title(catalog.BUILT_INS[3])
        custom = web.read_website(archive_html, "https://example.org/archive", journal, start, today)
        self.assertEqual(built_in.coverage, "snapshot")
        self.assertEqual(custom.coverage, "snapshot")
        self.assertFalse(built_in.records or custom.records)

        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            now = datetime.now(weekly.BEIJING).isoformat()
            name = "geography.archive"
            legacy = {name: {"count": 0, "error": "", "coverage": "window", "policy": 2}}
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
                with db:
                    db.execute("""INSERT INTO runs(started_at,mode,date_start,date_end,checks,counts)
                               VALUES (?,?,?,?,?,?)""",
                               (now, "refresh", str(start), str(today), json.dumps(legacy), "{}"))
                    db.execute("""INSERT INTO source_health VALUES (?,?,?,?,?,?,?,?)""",
                               (name, now, now, str(start), str(today), 0, "", "window"))
                _, history, gaps = weekly.range_checks(db, {name}, start, today, {name})
                self.assertEqual(gaps[name], [(start, today)])
                self.assertNotIn("verified_end", history["geography"])
                self.assertEqual(store.source_health(db)[name]["coverage"], "snapshot")
            self.assertEqual(weekly.rolling_checks(state, today), {})
            self.assertEqual(weekly.reusable_checks(state, "collect", start, today, {name}, now, False), {})

    def test_weekly_enriches_even_when_reusing_sunday_refresh(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            plans = [{"first.crossref": lambda: {}, "second.crossref": lambda: {}}]
            with (patch.object(weekly, "source_groups", return_value=plans),
                  patch.object(weekly, "collect_access") as mock_oa,
                  patch.object(queue, "work", return_value=(0, 0)) as mock_queue,
                  redirect_stdout(io.StringIO())):
                weekly.collect_window(state, "refresh", START, TODAY, (NOW - timedelta(hours=1)).isoformat(),
                                      JOURNALS, only={"first.crossref"})
                mock_oa.reset_mock()
                mock_queue.reset_mock()
                self.assertEqual(weekly.collect_issue(state, "weekly", TODAY - weekly.DAY, NOW, JOURNALS), 0)
                self.assertEqual(mock_oa.call_count, 1)
                self.assertEqual(mock_queue.call_count, 1)

    def test_api_collectors_tolerate_duplicates_and_paginate(self):
        # Crossref cursor pagination with a duplicate DOI and slight total-results drift
        page1 = {
            "status": "ok", "message-type": "work-list",
            "message": {
                "total-results": 3, "next-cursor": "c2",
                "items": [
                    {"DOI": "10.1234/a", "ISSN": list(ISSN), "title": ["Paper A"],
                     "published-online": {"date-parts": [[TODAY.year, TODAY.month, TODAY.day]]}},
                ],
            },
        }
        page2 = {
            "status": "ok", "message-type": "work-list",
            "message": {
                "total-results": 3, "next-cursor": "c3",
                "items": [
                    {"DOI": "10.1234/a", "ISSN": list(ISSN), "title": ["Paper A"],
                     "published-online": {"date-parts": [[TODAY.year, TODAY.month, TODAY.day]]}},
                    {"DOI": "10.1234/b", "ISSN": list(ISSN), "title": ["Paper B"],
                     "published-online": {"date-parts": [[TODAY.year, TODAY.month, TODAY.day]]}},
                ],
            },
        }
        page3 = {"status": "ok", "message-type": "work-list", "message": {"total-results": 3, "items": []}}
        with patch.object(papers, "fetch_json", side_effect=[page1, page2, page3]):
            records = catalog.crossref_papers(ISSN, START, TODAY, page_size=1)
        self.assertEqual(set(records), {"10.1234/a", "10.1234/b"})

        # OpenAlex range merges duplicate DOIs across adjacent days instead of failing
        def fake_oa(issn, a, b, *, page=None):
            if a != b:
                raise ValueError("OpenAlex sample must fit on one page and have unique DOIs.")
            return {"10.1234/dup": {"doi": "https://doi.org/10.1234/dup"}}
        with patch.object(papers, "openalex", side_effect=fake_oa):
            merged = weekly.openalex_range(ISSN[0], TODAY - weekly.DAY, TODAY)
        self.assertEqual(set(merged), {"10.1234/dup"})

    def test_api_pagination_uses_raw_counts_and_reports_early_end(self):
        pages = []
        first = [{"doi": f"https://doi.org/10.1234/p{i}"} for i in range(199)] + [{"doi": None}]
        last = [{"doi": "https://doi.org/10.1234/last"}]

        def oa_result(url):
            page = parse_qs(urlsplit(url).query).get("page", ["1"])[0]
            pages.append(page)
            return {"results": first if page == "1" else last, "meta": {"count": 201}}

        with patch.object(papers, "fetch_json", side_effect=oa_result):
            result = weekly.openalex_range(ISSN[0], TODAY, TODAY)
        self.assertIn("10.1234/last", result)
        self.assertEqual(len(result), 200)
        self.assertEqual(pages[-1], "2")
        with patch.object(papers, "fetch_json", return_value={"results": first[:30], "meta": {"count": 201}}):
            with self.assertRaisesRegex(ValueError, "OpenAlex 分页提前结束"):
                weekly.openalex_range(ISSN[0], TODAY, TODAY)

        work = {"DOI": "10.1234/a", "ISSN": list(ISSN), "title": ["Paper A"],
                "published-online": {"date-parts": [[TODAY.year, TODAY.month, TODAY.day]]}}
        early = {"total-results": 4, "items": [work, work]}
        with patch.object(catalog, "crossref_message", return_value=early):
            with self.assertRaisesRegex(ValueError, "Crossref 分页提前结束"):
                catalog.crossref_papers(ISSN, START, TODAY, page_size=2)
        with patch.object(papers, "fetch_json", return_value={
            "status": "ok", "message-type": "work-list", "message": early,
        }):
            with self.assertRaisesRegex(ValueError, "Crossref 分页提前结束"):
                papers.crossref(ISSN[0], "online-pub-date", str(START), str(TODAY), rows=2)

    def test_fetch_public_does_not_sleep_on_redirects_and_cleans_abstract_prefix(self):
        waits = []
        with closing(sqlite3.connect(":memory:")) as db:
            store.setup_db(db)
            elapsed = [0.0]
            def wait(seconds):
                waits.append(seconds)
                elapsed[0] += seconds
            pacer = net.Pacer(db, tick=lambda: elapsed[0], wait=wait)
            hops = [
                ("https://publisher.example/final", None),
                ("https://publisher.example/final", b"<html>ok</html>"),
            ]
            with net.activate(pacer), patch.object(web, "fetch_public_page", side_effect=hops):
                final, body = web.fetch_public("https://doi.org/10.1234/example")
        self.assertEqual(final, "https://publisher.example/final")
        self.assertEqual(body, b"<html>ok</html>")
        self.assertEqual(waits, [])

        html = (
            '<html><head><script type="application/ld+json">{"@type": 123}</script></head>'
            '<body><h1>测试标题</h1><div class="TRS_Editor">'
            '<p>[摘要]：这是一段足够长的中文摘要内容用于测试正则表达式不会残留冒号。</p></div></body></html>'
        )
        parsed = web.article_metadata(BeautifulSoup(html, "lxml"), "https://www.cssn.cn/test.html")
        self.assertTrue(parsed.abstract.startswith("这是一段足够长"))

    def test_catalog_upgrades_indexed_and_rejects_empty_html_title(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with self.assertRaises(catalog.CatalogError):
                catalog.inspect_web_source(state, "9999-9994", "<b></b>", "rss", "https://example.com/rss", today=TODAY)
            custom_only = catalog.Journal("issn-12345679", "Custom Journal", ISSN, "", indexed=False)
            catalog.save_journal(state, custom_only)
            self.assertFalse(catalog.find_issns(catalog.read_catalog(state), ISSN).indexed)
            indexed_match = catalog.Journal("issn-12345679", "Custom Journal", ISSN, "Pub", indexed=True)
            with patch.object(catalog, "lookup_issn", return_value=indexed_match):
                catalog.add_journal(state, ISSN[0])
            self.assertTrue(catalog.find_issns(catalog.read_catalog(state), ISSN).indexed)

    def test_refresh_schedules_retry_after_first_error_and_catchup_failure(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            clock = Mock(return_value=NOW)
            worker = refresh.ReaderRefresh(state, SimpleNamespace(current=None), clock=clock, wait=Mock())
            outcomes = [TimeoutError("lock busy"), ({"first.crossref": {"count": 1, "error": ""}}, {})]
            plan = [{"first.crossref": Mock(return_value={})}]
            with (patch.object(catalog, "read_catalog", return_value=JOURNALS[:1]),
                  patch.object(weekly, "source_groups", return_value=plan),
                  patch.object(weekly, "collect_window", side_effect=outcomes) as collect,
                  patch.object(worker, "recovery_target", return_value=TODAY - weekly.DAY),
                  patch.object(weekly, "collect_issue", side_effect=RuntimeError("boom")),
                  patch.object(refresh, "Timer") as timer,
                  patch.object(refresh, "Thread") as thread,
                  self.assertLogs(refresh.LOG, level="ERROR")):
                worker.run()
                self.assertEqual(worker.status()["phase"], "paused")
                self.assertTrue(worker.status()["issue_pending"])
                self.assertFalse((state / store.DB_NAME).exists())
                retry_at = datetime.fromisoformat(worker.status()["retry_at"])
                self.assertEqual(retry_at, NOW + timedelta(minutes=15))
                timer.assert_called_once()
                collect.assert_called_once()
                clock.return_value = retry_at
                timer.call_args.args[1]()
                thread.call_args.kwargs["target"](*thread.call_args.kwargs["args"])
            self.assertEqual(collect.call_count, 2)
            self.assertEqual(collect.call_args.kwargs["only"], {"first.crossref"})
            self.assertEqual(worker.status()["done"], 1)
            self.assertEqual(worker.status()["retry_at"], "")

    def test_daily_records_failed_on_unexpected_exception(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with (patch.object(catalog, "read_catalog", return_value=JOURNALS[:1]),
                  patch.object(weekly, "collect_window", side_effect=RuntimeError("unexpected"))):
                with self.assertRaises(RuntimeError):
                    weekly.run("collect", None, state, NOW)
            self.assertEqual(weekly.daily_status(state, NOW)["status"], "failed")

    def test_manual_retry_bypasses_local_backoff_but_respects_host_limit(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            calls = []
            def flaky():
                calls.append("local")
                if len(calls) == 1:
                    raise OSError("temporary wifi drop")
                return {}
            def rate_limited():
                url = f"https://{net.OPENALEX}/works"
                with net.request(url):
                    raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, None)
            plans = [{"first.crossref": flaky, "first.openalex": rate_limited}]
            with patch.object(weekly, "source_groups", return_value=plans):
                first_run, _ = weekly.collect_window(state, "refresh", START, TODAY, NOW.isoformat(), JOURNALS[:1])
                self.assertIn("OSError", first_run["first.crossref"]["error"])
                retry_run, _ = weekly.collect_window(
                    state, "manual-retry", START, TODAY, (NOW + timedelta(seconds=10)).isoformat(),
                    JOURNALS[:1], only={"first.crossref", "first.openalex"},
                )
            self.assertEqual(retry_run["first.crossref"]["error"], "")
            self.assertEqual(len(calls), 2)
            self.assertFalse(retry_run["first.openalex"]["attempted"])

    def test_cached_access_includes_earlier_pending_and_oa_parsers_handle_nulls(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with closing(sqlite3.connect(state / store.DB_NAME)) as db, db:
                store.setup_db(db)
                earlier = papers.Paper("10.1016/j.cities.2026.0001", "Earlier Pending", "Alice",
                                       registry_date=str(TODAY - weekly.DAY))
                store.upsert(db, "cities", earlier, (NOW - weekly.DAY).isoformat())
            candidates = weekly.cached_access_candidates(state, {"cities": {}}, START, TODAY)
            self.assertIn("10.1016/j.cities.2026.0001", candidates["cities"])
        self.assertEqual(papers.oa_authors({"authorships": [
            {"raw_author_name": "", "author": {"display_name": None}},
            {"raw_author_name": None, "author": None},
            {"raw_author_name": "Ada Lovelace"},
        ]}), "Ada Lovelace")
        self.assertEqual(papers.oa_abstract({"abstract_inverted_index": {"Urban": [0], "growth": [2], "study": [3]}}),
                         "Urban growth study")

    def test_marks_overwrite_polluted_dom_abstract_and_reading_list_protects_fields(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            clean_abs = "Clean canonical English abstract stored in library."
            polluted_abs = clean_abs + " 浏览器翻译插件注入的双语内容导致文本更长。"
            with closing(sqlite3.connect(state / store.DB_NAME)) as db, db:
                store.setup_db(db)
                store.upsert(db, "first", papers.Paper(
                    "10.1234/en", "English Article Title", "Alice Smith",
                    online_date=str(TODAY), online_source="Crossref",
                    abstract=clean_abs, abstract_source="Crossref", abstract_kind="full",
                ), NOW.isoformat())
            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                en_rec = {
                    "journal": "first", "key": "10.1234/en", "name": "First Journal",
                    "title": "English Article Title", "authors": "Alice Smith",
                    "url": "https://doi.org/10.1234/en", "basis": str(TODAY),
                    "abstract": polluted_abs, "abstract_label": "Abstract · Crossref",
                }
                zh_rec = {
                    "journal": "geography", "key": "10.11821/zh", "name": "地理学报",
                    "title": "中文论文标题", "authors": "张三",
                    "url": "https://doi.org/10.11821/zh", "basis": str(TODAY),
                    "abstract": "这是一段中文摘要。", "abstract_label": "原文摘要 · 期刊官网",
                }
                shelf.change(en_rec, "", "saved")
                shelf.change(zh_rec, "", "saved")
            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                html = reader.build_reading_list(shelf, "saved", 1)
            doc = BeautifulSoup(html, "lxml")
            self.assertIsNone(doc.head.find("style"))
            self.assertIsNotNone(doc.select_one('link[rel="stylesheet"][href^="/assets/journal-editorial.css?v="]'))
            cards = doc.select(".article-list > article")
            self.assertEqual(len(cards), 2)
            for card in cards:
                self.assertEqual(card.select_one(".authors").get("translate"), "no")
                self.assertEqual(card.select_one(".metadata").get("translate"), "no")
            zh_card = next(c for c in cards if "中文论文标题" in c.h3.get_text())
            en_card = next(c for c in cards if "English Article Title" in c.h3.get_text())
            self.assertEqual(zh_card.select_one("h3 a").get("translate"), "no")
            self.assertEqual(zh_card.select_one("details").get("translate"), "no")
            self.assertEqual(en_card.select_one(".abstract").get_text(), clean_abs)
            self.assertIsNone(en_card.select_one("details").get("translate"))

    def test_local_http_server_blocks_duplicate_bind(self):
        from http.server import BaseHTTPRequestHandler
        class Quiet(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
        first = reader.LocalHTTPServer(("127.0.0.1", 0), Quiet)
        try:
            port = first.server_address[1]
            with self.assertRaises(OSError):
                second = reader.LocalHTTPServer(("127.0.0.1", port), Quiet)
                second.server_close()
        finally:
            first.server_close()

    def test_ui_enhancements_markup_and_archive_stats(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with closing(sqlite3.connect(state / store.DB_NAME)) as db, db:
                store.setup_db(db)
                cutoff = TODAY - weekly.DAY
                week = cutoff - timedelta(days=6)
                start = cutoff - timedelta(days=13)
                for idx in range(4):
                    abstract = "Full abstract text for testing UI meters." if idx < 3 else ""
                    store.upsert(db, "management", papers.Paper(
                        f"10.1287/mnsc.2026.100{idx}", f"Management Article {idx}", "Alice",
                        online_date=str(cutoff), online_source="Crossref",
                        abstract=abstract, abstract_source="Crossref" if abstract else "",
                        abstract_kind="full" if abstract else "",
                    ), NOW.isoformat())
                weekly.publish(state, db, "weekly", cutoff, start, cutoff,
                               {"management.crossref": {"count": 4, "error": "", "coverage": "window"}},
                               {}, catalog.BUILT_INS[:1])
            raw, _ = weekly.render_recent(state, TODAY, 7)
            overview = BeautifulSoup(reader.build_reading_page(raw, "/recent/7"), "lxml")
            self.assertEqual(len(overview.select("nav.masthead svg.nav-icon")), 4)
            self.assertEqual(len(overview.select("[data-theme-picker] button[data-theme-choice]")), 4)
            meter = overview.select_one("meter.abstract-meter")
            self.assertIsNotNone(meter)
            self.assertEqual(meter.get("data-ratio"), "high")

            history_doc = BeautifulSoup(reader.build_history_page(state), "lxml")
            stats = history_doc.select_one(".archive-list .archive-stats")
            self.assertIsNotNone(stats)
            self.assertIn("4 篇", stats.get_text())
            self.assertIn("1 本期刊", stats.get_text())

            manage_doc = BeautifulSoup(reader.build_catalog_page(state, "tok"), "lxml")
            self.assertIsNotNone(manage_doc.select_one(".watch-status-text"))
            source_pos = str(manage_doc).index('id="journal-sources"')
            list_pos = str(manage_doc).index('id="journal-watchlist"')
            self.assertLess(source_pos, list_pos)

            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                empty_doc = BeautifulSoup(reader.build_reading_list(shelf, "saved", 1), "lxml")
                self.assertIsNotNone(empty_doc.select_one(".empty-card .empty-cta"))
                shelf.change({
                    "journal": "management", "key": "10.1287/mnsc.2026.1000", "name": "Management Science",
                    "title": "Management Article 0", "authors": "Alice",
                    "url": "https://doi.org/10.1287/mnsc.2026.1000", "basis": str(cutoff),
                }, "", "saved")
            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                filled_doc = BeautifulSoup(reader.build_reading_list(shelf, "saved", 1), "lxml")
                self.assertIsNotNone(filled_doc.select_one('form #reading-search[name="q"]'))
                empty_search = reader.build_reading_list(shelf, "saved", 1, query="zero hits")
                self.assertIn("此清单中没有匹配当前关键词的文章。", empty_search.decode())

    def test_shelf_search_matches_current_metadata_and_filters_before_pagination(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                for number in range(32):
                    shelf.change({"journal": "management", "key": f"10.1234/{number}",
                                  "name": "Management Science", "title": "Common Example",
                                  "authors": "Alice", "basis": str(TODAY)}, "", "saved")
            with closing(sqlite3.connect(state / store.DB_NAME)) as db:
                store.setup_db(db)
                with db:
                    store.upsert(db, "management", papers.Paper("10.1234/0", "Special Ｔitle", "Alice"), NOW.isoformat())
            with marks.ReadingMarks(state, state / marks.DB_NAME, "tok") as shelf:
                doc = BeautifulSoup(reader.build_reading_list(shelf, "saved", 1, query="special title"), "lxml")
                self.assertEqual([h.get_text() for h in doc.select(".article-list h3")], ["Special Ｔitle"])
                self.assertEqual(doc.select_one("#reading-search")["value"], "special title")
                doc = BeautifulSoup(reader.build_reading_list(shelf, "saved", 1, query="common"), "lxml")
                pager = doc.select_one('nav[aria-label="记录翻页"] a')
                self.assertEqual(parse_qs(urlsplit(pager["href"]).query), {"q": ["common"], "page": ["2"]})
                csv = reader.reading_list_csv(shelf, "management", "https://doi.org/10.1234/0").decode("utf-8-sig")
                self.assertIn("Special Ｔitle", csv)
                self.assertEqual(len(csv.splitlines()), 2)

    def test_public_ips_allows_fake_ip_dns_but_blocks_private_and_literal_fake_ip(self):
        fake_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.42", 443))]
        with patch("journal_web_sources.socket.getaddrinfo", return_value=fake_dns):
            self.assertEqual(web._public_ips("www.dlyj.ac.cn"), ["198.18.0.42"])
        for private_ip in ("127.0.0.1", "192.168.1.10", "169.254.169.254"):
            private_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (private_ip, 443))]
            with patch("journal_web_sources.socket.getaddrinfo", return_value=private_dns):
                with self.assertRaises(ValueError):
                    web._public_ips("www.example.com")
        with self.assertRaises(ValueError):
            web.fetch_public_page("https://198.18.0.1/rss")

    def test_ssl_context_and_fetch_retry_behavior(self):
        expected_flag = getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
        self.assertEqual(net.ssl_context().options & expected_flag, expected_flag)

        response = Mock()
        response.read.return_value = b"payload"
        ctx_response = Mock()
        ctx_response.__enter__ = Mock(return_value=response)
        ctx_response.__exit__ = Mock(return_value=False)

        with patch("journal_monitor_pilot.sleep") as sleeper, patch(
            "journal_monitor_pilot.urlopen",
            side_effect=[TimeoutError("slow"), ssl.SSLError("unexpected eof"), ctx_response],
        ) as opener:
            self.assertEqual(papers.fetch("https://api.example.org/items"), b"payload")
            self.assertEqual(opener.call_count, 3)
            self.assertEqual(sleeper.call_count, 2)

        rate_limit = HTTPError("https://api.example.org/items", 429, "Too Many Requests", {}, None)
        with patch("journal_monitor_pilot.sleep") as sleeper, patch(
            "journal_monitor_pilot.urlopen", side_effect=rate_limit
        ) as opener:
            with self.assertRaises(HTTPError):
                papers.fetch("https://api.example.org/items")
            self.assertEqual(opener.call_count, 1)
            self.assertEqual(sleeper.call_count, 0)

    def test_europe_pmc_range_uses_4_day_chunks_and_merges_duplicate_dois(self):
        queries = []

        def fake_epmc(query):
            queries.append(query)
            if len(queries) == 1:
                return {"10.1038/a": "a1", "10.1038/shared": "old"}
            return {"10.1038/shared": "new", "10.1038/b": "b1"}

        with patch("journal_weekly.sources.europe_pmc", side_effect=fake_epmc):
            rows = weekly.europe_pmc_range(date(2026, 11, 20), date(2026, 11, 26))
        self.assertEqual(len(queries), 2)
        self.assertIn("2026-11-20 TO 2026-11-23", queries[0])
        self.assertIn("2026-11-24 TO 2026-11-26", queries[1])
        self.assertEqual(rows, {"10.1038/a": "a1", "10.1038/shared": "new", "10.1038/b": "b1"})


class TestDirectoryAndCNKI(unittest.TestCase):
    def test_cnki_extract_code_and_code_from_url(self):
        self.assertEqual(cnki_rss.extract_code("https://rss.cnki.net/knavi/rss/GGYY?pcode=CJFD"), "GGYY")
        self.assertEqual(cnki_rss.extract_code("https://navi.cnki.net/knavi/journals/ggyy/detail"), "GGYY")
        self.assertEqual(cnki_rss.extract_code("https://kns.cnki.net/knavi/alltables/journals/jjyj"), "JJYJ")
        self.assertEqual(cnki_rss.extract_code("https://navi.cnki.net/kcms/detail?pykm=shxj&uid=1"), "SHXJ")
        self.assertEqual(cnki_rss.code_from_url("https://navi.cnki.net/knavi/journals/GGYY/detail"), "GGYY")
        self.assertEqual(cnki_rss.extract_code("http://rss.cnki.net/knavi/rss/GGYY"), "")
        self.assertEqual(cnki_rss.extract_code("https://example.com/knavi/journals/GGYY/detail"), "")
        with self.assertRaises(ValueError):
            cnki_rss.code_from_url("https://example.com/knavi/rss/GGYY")

    def test_pinyin_initials_and_candidate_codes(self):
        self.assertEqual(cnki_rss.pinyin_initials("金融研究"), "JRYJ")
        self.assertEqual(cnki_rss.pinyin_initials("重庆大学学报"), "CQDXXB")
        self.assertIn("JRYJ", cnki_rss.candidate_codes("金融研究"))
        self.assertIn("SHXJ", cnki_rss.candidate_codes("社会学研究"))
        self.assertIn("SLJY", cnki_rss.candidate_codes("数量经济技术经济研究"))
        self.assertIn("ZNJJ", cnki_rss.candidate_codes("中国农村经济"))

    def test_directory_preconfigured_journal_search_and_one_click_add(self):
        results = catalog.search_journals("中国工业经济", ())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].availability, "ready")
        self.assertEqual(results[0].rss_code, "GGYY")
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            catalog.add_journal(state, "1006-480X")
            saved = catalog.find_issns(catalog.read_catalog(state), ("1006-480X",))
            self.assertIsNotNone(saved)
            self.assertTrue(saved.active)
            self.assertEqual(saved.rss_code, "GGYY")
            self.assertFalse(saved.indexed)

    def test_live_cnki_probe_fallback_and_add_with_probed_code(self):
        directory, _ = catalog.chinese_directory()
        target = next(j for j in directory.values() if j.availability == "lookup" and len(j.title) == 4)
        probed_code = cnki_rss.candidate_codes(target.title, target.aliases)[0]

        def fake_feed(code, _names):
            if code == probed_code:
                return {"k": "paper"}
            raise ValueError("mismatch")

        with patch("journal_catalog.discover", return_value=[]), patch(
            "journal_cnki_rss.feed_papers", side_effect=fake_feed
        ):
            candidate = catalog.candidate_for_issn(target.issns[0], ())
            self.assertEqual(candidate.availability, "ready")
            self.assertEqual(candidate.rss_code, probed_code)
            with TemporaryDirectory(dir=TEMP_ROOT) as folder:
                state = Path(folder)
                catalog.add_journal(state, target.issns[0], rss_code=probed_code)
                saved = catalog.find_issns(catalog.read_catalog(state), target.issns)
                self.assertEqual(saved.rss_code, probed_code)
                self.assertFalse(saved.indexed)

    def test_smart_search_cnki_url_and_inspect_web_source_normalization(self):
        with patch("journal_cnki_rss.inspect_feed", return_value=("中国工业经济", 19)):
            matches = catalog.search_journals("https://navi.cnki.net/knavi/journals/GGYY/detail", ())
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].issns, ("1006-480X",))
        self.assertEqual(matches[0].rss_code, "GGYY")

        with patch("journal_cnki_rss.inspect_feed", return_value=("全新测试期刊", 8)):
            with self.assertRaises(catalog.UnknownCNKILinkError) as ctx:
                catalog.search_journals("https://navi.cnki.net/knavi/journals/QXCS/detail", ())
        self.assertEqual(ctx.exception.title, "全新测试期刊")
        self.assertEqual(ctx.exception.url, "https://rss.cnki.net/knavi/rss/QXCS")

        with TemporaryDirectory(dir=TEMP_ROOT) as folder, patch(
            "journal_web_sources.read_source",
            return_value=web.SourceResult({}, "知网公开 RSS", "snapshot"),
        ) as reader_mock:
            _journal, config, _res = catalog.inspect_web_source(
                Path(folder), "1006-480X", "", "website",
                "https://navi.cnki.net/knavi/journals/GGYY/detail", today=TODAY,
            )
            self.assertEqual(config.kind, "rss")
            self.assertEqual(config.url, "https://rss.cnki.net/knavi/rss/GGYY")
            self.assertEqual(reader_mock.call_count, 1)

    def test_read_rows_skips_default_rss_when_custom_web_source_exists(self):
        with TemporaryDirectory(dir=TEMP_ROOT) as folder:
            state = Path(folder)
            custom = web.Source("rss", "https://example.org/custom-glsj.xml")
            with catalog.edit_catalog(state) as db:
                db.execute(
                    "INSERT INTO journals (key,title,issns,publisher,active,rss_code,indexed,sort_position) "
                    "VALUES (?,?,?,?,1,'',0,99)",
                    ("issn-10025502", "管理世界", json.dumps(["1002-5502"]), ""),
                )
                db.execute(
                    "INSERT INTO journal_sources (journal,kind,url) VALUES (?,?,?)",
                    ("issn-10025502", custom.kind, custom.url),
                )
            entry = next(j for j in catalog.read_catalog(state) if j.key == "issn-10025502")
            self.assertEqual(entry.rss_code, "")
            self.assertEqual(entry.web_sources, (custom,))

    def test_cn_directory_integrity(self):
        payload = json.loads(catalog.DIRECTORY_FILE.read_text(encoding="utf-8"))
        seen_issns, seen_codes = set(), set()
        for row in payload["journals"]:
            issn = catalog.normalize_issn(row["issn"])
            self.assertNotIn(issn, seen_issns)
            seen_issns.add(issn)
            self.assertIn(row["source"], payload["sources"])
            if code := row.get("cnki_code"):
                self.assertRegex(code, f"^{cnki_rss.CODE}$")
                self.assertNotIn(code, seen_codes)
                seen_codes.add(code)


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
            (restored / "latest.json").write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                backup.check_pointer(restored, ["latest.json"])


if __name__ == "__main__":
    unittest.main()
