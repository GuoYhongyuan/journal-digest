"""Personal reading decisions, stored separately from collection data."""

import json
import re
import sqlite3
import unicodedata
from contextlib import ExitStack, closing
from functools import cached_property
from hashlib import sha256
from html import unescape
from urllib.parse import urlsplit

import journal_catalog as catalog
import journal_access as access
import journal_monitor_pilot as papers
import journal_store as store
import journal_web_sources as web


DB_NAME = "reader_marks.sqlite3"
STATES = {"", "saved", "hidden"}


class MarkConflict(Exception):
    pass


def article_record(card, journal, name):
    heading = card.h3
    title = unescape(heading.get_text(" ", strip=True))
    link = heading.find("a", href=True)
    url = link["href"] if link else ""
    doi = papers.identifier(card.get("data-doi", ""))
    if not doi and (reference := card.select_one('.metadata a[href*="doi.org/"]')):
        doi = papers.identifier(reference["href"])
    authors = card.select_one(".authors")
    authors = authors.get_text(" ", strip=True) if authors else ""
    fallback = papers.title_key(title) + "\n" + papers.title_key(authors)
    key = doi or card.get("data-source-id") or web.article_url(url) or "legacy:" + sha256(fallback.encode()).hexdigest()
    meta = card.select_one(".metadata")
    basis = "".join(meta.find_all(string=True, recursive=False)).strip(" ·") if meta else ""
    return dict(journal=journal, key=key, name=name, title=title, authors=authors, url=url, basis=basis,
                access=card.get("data-access", ""), language=card.get("data-language", ""))


def validate(record):
    if not isinstance(record, dict):
        raise ValueError("Invalid record")
    limits = {"journal": 200, "key": 5000, "name": 1000, "title": 10000, "authors": 64000,
              "url": 5000, "basis": 5000, "abstract": 150000, "abstract_label": 1000, "access": 10000, "language": 50}
    clean = {}
    for field, limit in limits.items():
        value = record.get(field, "")
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError("Invalid record field")
        clean[field] = value.strip()
    if not (re.fullmatch(catalog.JOURNAL_KEY, clean["journal"]) and clean["key"] and clean["title"]):
        raise ValueError("Missing identity")
    if urlsplit(clean["url"]).scheme not in {"https", "http"}:
        clean["url"] = ""
    return clean


class ReadingMarks(ExitStack):
    def __init__(self, state, path, token):
        super().__init__()
        self.library_path = state / store.DB_NAME
        self.path = path
        self.token = token
        self.aliases = {}
        self.journals = {}

    @cached_property
    def library(self):
        if self.library_path.is_file():
            return self.enter_context(closing(sqlite3.connect(self.library_path.resolve().as_uri() + "?mode=ro", uri=True)))

    @cached_property
    def has_aliases(self):
        return self.library and self.library.execute(
            "SELECT 1 FROM sqlite_master WHERE name='paper_aliases'").fetchone()

    def canonical(self, journal, key):
        if journal not in self.aliases:
            aliases = {}
            if self.has_aliases:
                aliases = dict(self.library.execute("""
                    SELECT alias, MIN(record_key) FROM paper_aliases WHERE journal=?
                    GROUP BY alias HAVING COUNT(*)=1""", (journal,)))
                # A current record owns its exact key, even if a source once reused it.
                for (current,) in self.library.execute("SELECT doi FROM papers WHERE journal=?", (journal,)):
                    aliases.pop(current, None)
            self.aliases[journal] = aliases
        return self.aliases[journal].get(key, key)

    @cached_property
    def reader(self):
        if self.path.is_file():
            db = self.enter_context(closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)))
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='marks'").fetchone():
                return db

    def decorate(self, node, record):
        journal, key = record["journal"], record["key"]
        if journal not in self.journals:
            rows = self.reader.execute("SELECT key,status FROM marks WHERE journal=? ORDER BY id", (journal,)) if self.reader else ()
            self.journals[journal] = {self.canonical(journal, k): status for k, status in rows}
        key = self.canonical(journal, key)
        record["key"] = key
        node["data-reading-record"] = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        node["data-reading-status"] = self.journals[journal].get(key, "")

    def access_for(self, record):
        evidence = access.decode(record.get("access"))
        language = record.get("language", "")
        if self.library:
            row = self.library.execute("""
                SELECT json_extract(payload, '$.access'), json_extract(payload, '$.language'),
                       json_extract(payload, '$.open_landing_url')
                FROM papers WHERE journal=? AND doi=?""",
                (record["journal"], self.canonical(record["journal"], record["key"]))).fetchone()
            if row:
                current = access.decode(row[0]) or access.legacy(row[2])
                evidence = access.prefer(current, evidence)
                language = row[1] or language
        return evidence, language

    def refresh_metadata(self, record, key):
        if not self.library:
            return
        row = self.library.execute("SELECT payload FROM papers WHERE journal=? AND doi=?",
                                   (record["journal"], key)).fetchone()
        if not row:
            return
        paper = store.from_row(row[0])
        record.update(title=paper.title or record["title"], authors=paper.authors or record["authors"])
        if paper.date or paper.registry_date or paper.rss_date:
            record["basis"] = papers.article_date_basis(paper)
        current_url = paper.publisher_url or ("https://doi.org/" + paper.doi if paper.doi else "")
        try:
            parsed = urlsplit(current_url)
        except ValueError:
            parsed = None
        if parsed and parsed.scheme in {"http", "https"} and parsed.hostname:
            record["url"] = current_url
        old_label = record.get("abstract_label", "")
        old_abstract = record.get("abstract", "")
        old_kind = "snippet" if re.search(r"简介|摘要片段|source excerpt", old_label, re.I) else ""
        snapshot = papers.Paper("", "", "", abstract=old_abstract, abstract_source=old_label, abstract_kind=old_kind)
        if paper.abstract and papers.abstract_rank(paper) >= papers.abstract_rank(snapshot):
            label = "来源简介 / 摘要片段" if paper.abstract_kind == "snippet" else "原文摘要"
            record.update(abstract=paper.abstract, abstract_label=" · ".join(filter(None, (label, paper.abstract_source))))

    def change(self, record, expected, desired):
        record = validate(record)
        if desired not in STATES or expected not in STATES:
            raise ValueError("Invalid reading state")
        journal = record["journal"]
        key = self.canonical(journal, record["key"])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=8)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS marks (
                id INTEGER PRIMARY KEY, journal TEXT NOT NULL, key TEXT NOT NULL, status TEXT NOT NULL,
                payload TEXT NOT NULL, UNIQUE(journal,key))""")
            related = [(i, status) for i, k, status in db.execute(
                "SELECT id,key,status FROM marks WHERE journal=? ORDER BY id", (journal,)) if self.canonical(journal, k) == key]
            current = related[-1][1] if related else ""
            if current == desired:
                return
            if current != expected:
                raise MarkConflict
            if desired and related and not record["abstract"]:
                (payload,) = db.execute("SELECT payload FROM marks WHERE id=?", (related[-1][0],)).fetchone()
                previous = json.loads(payload)
                record.update(abstract=previous["abstract"], abstract_label=previous["abstract_label"])
            if desired:
                self.refresh_metadata(record, key)
            db.executemany("DELETE FROM marks WHERE id=?", [(i,) for i, _ in related])
            if desired:
                record["key"] = key
                db.execute("INSERT INTO marks(journal,key,status,payload) VALUES (?,?,?,?)",
                           (journal, key, desired, json.dumps(record, ensure_ascii=False)))

    def shelf_record(self, raw):
        record = json.loads(raw)
        record["key"] = self.canonical(record["journal"], record["key"])
        self.refresh_metadata(record, record["key"])
        return record

    def shelf(self, view, requested_page, size=30, *, journal_filter="", terms=()):
        counts = {"saved": 0, "hidden": 0}
        candidates, seen = [], set()
        journals = {}
        if self.reader:
            for i, journal, key, status, name, raw in self.reader.execute("""
                SELECT id,journal,key,status,json_extract(payload,'$.name'), CASE WHEN ? THEN payload END
                FROM marks ORDER BY id DESC""", (bool(terms),)):
                identity = journal, self.canonical(journal, key)
                if identity in seen:
                    continue
                seen.add(identity)
                journals.setdefault(journal, name or journal)
                if journal_filter and journal_filter != journal:
                    continue
                counts[status] += 1
                if status != view:
                    continue
                if not terms:
                    candidates.append(i)
                    continue
                record = self.shelf_record(raw)
                fields = " ".join(record[field] for field in ("title", "authors", "key"))
                normalized = unicodedata.normalize("NFKC", fields).lower()
                if all(term in normalized for term in terms):
                    candidates.append(record)
        total = len(candidates)
        page = min(requested_page, max(1, (total + size - 1) // size)) if size else 1
        selected = candidates[(page - 1) * size:page * size] if size else candidates
        records = (selected if terms else
                   [self.shelf_record(self.reader.execute("SELECT payload FROM marks WHERE id=?", (i,)).fetchone()[0])
                    for i in selected])
        return counts, records, page, bool(size and total > page * size), journals
