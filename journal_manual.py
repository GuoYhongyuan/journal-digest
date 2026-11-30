"""Run on-demand collections, with a separate report and a shared article store."""

import json
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import islice
from threading import Lock, Thread

import journal_catalog as catalog
import journal_monitor_pilot as sources
import journal_store as store
import journal_weekly as weekly

RUN_ID = r"[a-f0-9]{16}"
RANGE_DAYS = {"7": 7, "21": 21}
RUN_LABELS = {
    "running": "采集中",
    "complete": "来源读取完成",
    "partial": "部分来源未完成",
    "failed": "采集失败",
    "interrupted": "采集已中断",
}


class ManualRuns:
    def __init__(self, state, collector=None):
        self.state = state
        self.folder = state / "manual"
        self.collector = collector
        self.lock = Lock()
        self.current = None

    def status_path(self, run_id):
        if not re.fullmatch(RUN_ID, run_id):
            raise FileNotFoundError(run_id)
        return self.folder / f"{run_id}.json"

    def report_path(self, run_id):
        return self.status_path(run_id).with_suffix(".html")

    def save(self, run):
        path = self.status_path(run["id"])
        pending = path.with_suffix(".json.tmp")
        pending.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(path)

    def get(self, run_id):
        with self.lock:
            run = json.loads(self.status_path(run_id).read_text(encoding="utf-8"))
            if run["status"] == "running" and self.current != run_id:
                run["status"] = "interrupted"
                run["message"] = "阅读服务已重启。请重新发起采集。"
            return run

    def newest_first(self, since=None):
        paths = []
        for path in self.folder.glob("*.json"):
            if not re.fullmatch(RUN_ID, path.stem):
                continue
            try:
                modified = path.stat().st_mtime
            except FileNotFoundError:
                continue
            if since is None or modified >= since:
                paths.append((modified, path.stem))
        for _, run_id in sorted(paths, reverse=True):
            try:
                run = self.get(run_id)
                if since is not None and datetime.fromisoformat(run["started_at"]).timestamp() < since:
                    continue
            except (OSError, KeyError, ValueError, TypeError):
                continue
            yield run

    def recent(self):
        return list(islice(self.newest_first(), 10))

    def start(self, key, days, *, now=None):
        if days not in RANGE_DAYS:
            raise catalog.CatalogError("请选择最近 1 周或 3 周。")
        journals = tuple(journal for journal in catalog.read_catalog(self.state)
                         if journal.active and (key == "all" or journal.key == key))
        if not journals:
            raise catalog.CatalogError("请选择一项监测中的期刊。")
        now = now or datetime.now(weekly.BEIJING)
        end = now.date()
        begin = end - timedelta(days=RANGE_DAYS[days] - 1)
        return self.queue(journals, begin, end, now)

    def retry(self, key, *, now=None):
        journals = tuple(j for j in catalog.read_catalog(self.state) if j.active and j.key == key)
        if not journals:
            raise catalog.CatalogError("请选择一项监测中的期刊。")
        health = weekly.catalog_health(self.state, journals)[key]
        if not health["failed"]:
            raise catalog.CatalogError("最近一次检查没有可以重试的失败来源。")
        begin, end = map(date.fromisoformat, health["span"])
        return self.queue(journals, begin, end, now or datetime.now(weekly.BEIJING),
                          only=health["failed"], prior=health["matched"])

    def queue(self, journals, begin, end, now, *, only=(), prior=None):
        keys = [journal.key for journal in journals]
        with self.lock:
            if self.current:
                active = json.loads(self.status_path(self.current).read_text(encoding="utf-8"))
                if (active.get("journal_keys") == keys and active["begin"] == str(begin) and active["end"] == str(end)
                        and active.get("retry_sources", []) == list(only)):
                    return self.current
                raise catalog.CatalogError("已有采集正在运行。可在发起采集后的页面查看进度，完成后再提交新的采集范围。")
            self.folder.mkdir(parents=True, exist_ok=True)
            run = {
                "id": secrets.token_hex(8), "status": "running", "started_at": now.isoformat(),
                "begin": str(begin), "end": str(end), "journals": [journal.title for journal in journals],
                "journal_keys": keys,
            }
            if only:
                run["retry_sources"] = list(only)
            self.save(run)
            self.current = run["id"]
            worker = Thread(target=self.finish, args=(run, journals, only, prior), daemon=True)
            try:
                worker.start()
            except RuntimeError:
                self.current = None
                run.update(status="failed", message="采集任务无法启动，请重试。")
                self.save(run)
            return run["id"]

    def finish(self, run, journals, only=(), prior=None):
        run_id = run["id"]
        try:
            report = self.report_path(run_id)
            begin, end = date.fromisoformat(run["begin"]), date.fromisoformat(run["end"])
            if self.collector is None:
                summary = collect_report(report, journals, begin, end, state=self.state,
                                         stamp=run["started_at"], only=only, prior=prior)
            else:
                summary = self.collector(report, journals, begin, end)
            updated = {**run, **summary}
        except Exception as error:
            updated = {**run, "status": "failed", "message": f"采集未完成（{type(error).__name__}），请稍后重试。"}
        with self.lock:
            try:
                self.save(updated)
            finally:
                self.current = None


def collect_report(report, journals, begin, end, *, state=None, stamp=None, only=(), prior=None):
    state = state or report.parent.parent
    stamp = stamp or datetime.now(weekly.BEIJING).isoformat()
    mode = "manual-retry" if only else "manual"
    checked, counts = weekly.collect_window(state, mode, begin, end, stamp, journals, only=set(only) if only else None)
    checks = {**(prior or {}), **checked}
    failed = [name for name, result in checks.items() if result["error"]]
    first, last = begin.isoformat(), end.isoformat()
    with closing(sqlite3.connect(state / store.DB_NAME, timeout=45)) as db:
        db.execute("BEGIN")
        items, pending = weekly.records_in_window(db, first, first, last, journals)
        health = store.source_health(db)
        rss_items = {}
        for journal in journals:
            if journal.key == "cities" or journal.rss_code or journal.web_sources:
                pending_ids = {paper.key for paper in pending.get(journal.key, ())}
                prior_checks = weekly.checks_by_journal(prior or {}, journal.key)
                stamps = [stamp, *(item["checked_at"] for item in prior_checks.values() if not item["error"])]
                feed = [paper for paper in store.observed_feed(db, journal.key, stamps)
                        if sources.rss_candidate_in_window(paper, first, last)
                        and paper.key not in pending_ids]
                if feed:
                    rss_items[journal.key] = feed
    coverage = weekly.report_coverage(checks, items, health, first, last, rss=rss_items, pending=pending)
    journal_status = {key: entry["status"] for key, entry in coverage.items()}
    source_errors = [f"{name}: {checks[name]['error']}" for name in failed]
    if not checked or all(result["error"] for result in checked.values()):
        message = "所选期刊暂无可用来源，请到管理期刊配置。" if not checked else "本次尝试的来源均未成功。已有结果仍可查阅。"
        return {"status": "failed", "message": message, "source_errors": source_errors, "journal_status": journal_status}
    diagnostics = [
        "手动采集按北京时间统计，包含起止日。论文元数据与定时采集共用。",
        *([f"本次只重试 {len(only)} 个失败来源，其他已查来源沿用同一窗口的结果。"] if only else []),
        *(f"{label}：{check['count']} 条。" if not check["error"] else f"{label}：{check['error']}"
          for label, check in checks.items()),
        *(f"{key} {counts[key]} 条。" for key in ("公开文章页已检查", "从公开文章页补到摘要") if key in counts),
    ]
    indexed = sum(sources.index_only(paper) for _, _, papers, _ in items for paper in papers)
    records = sum(len(papers) for _, _, papers, _ in items) - indexed
    status = f"本次来源成功 {len(checks) - len(failed)}/{len(checks)}，已核实 {records} 篇。"
    if indexed:
        status += f" 索引日期待核 {indexed} 条。"
    rss_count = sum(map(len, rss_items.values()))
    if rss_items:
        status += f" 按 RSS 条目日期归入本时段的候选 {rss_count} 条，另列展示。"
    incomplete = any(value in {"partial", "failed", "unsupported"} for value in journal_status.values())
    if incomplete:
        status += " 部分来源未完成，请展开底部来源核对。"
    staged = report.with_suffix(".html.tmp")
    sources.make_report(items, pending, diagnostics, weekly.journal_source_links(journals, begin, end), staged,
                        start=str(begin), week=str(begin), end=str(end), title="手动采集结果",
                        report_type="手动采集", status=status, rss_items=rss_items, coverage=coverage)
    staged.replace(report)
    return {"status": "partial" if incomplete else "complete", "records": records, "index_records": indexed,
            "rss_records": rss_count,
            "journal_status": journal_status, "source_errors": source_errors}
