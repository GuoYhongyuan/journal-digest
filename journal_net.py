"""Request pacing and persistent backoff shared by collectors."""

import os
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit

_CURRENT = ContextVar("journal_request_pacer", default=None)
OPENALEX = "api.openalex.org"
REQUEST_GAP = 5.0


class Deferred(OSError):
    def __init__(self, until):
        super().__init__("来源暂缓，届期后可再检查")
        self.until = until


class Pacer:
    def __init__(self, db, *, gap=REQUEST_GAP, now=None, tick=monotonic, wait=sleep):
        self.db = db
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.tick = tick
        self.wait = wait
        self.gap = gap
        self.last = None

    def until(self, key):
        row = self.db.execute("SELECT until FROM source_retry WHERE name=?", (key,)).fetchone()
        if row and datetime.fromisoformat(row[0]) > self.now():
            return row[0]
        return ""

    def failure(self, key, reason, delay=None):
        row = self.db.execute("SELECT failures FROM source_retry WHERE name=?", (key,)).fetchone()
        failures = 1 + (row[0] if row else 0)
        until = (self.now() + (delay or timedelta(minutes=min(360, 15 * 2 ** min(failures - 1, 5))))).isoformat()
        with self.db:
            self.db.execute("""INSERT INTO source_retry(name,until,failures,reason) VALUES (?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET until=max(source_retry.until,excluded.until),
                failures=excluded.failures,reason=excluded.reason""", (key, until, failures, reason))
        return self.until(key)

    def clear(self, key):
        with self.db:
            self.db.execute("DELETE FROM source_retry WHERE name=?", (key,))

    def before(self, host, *, pace=True):
        if until := self.until(f"host:{host}"):
            raise Deferred(until)
        if pace:
            if self.last is not None:
                remaining = self.gap - (self.tick() - self.last)
                if remaining > 0:
                    self.wait(remaining)
            self.last = self.tick()

    def limited(self, host, error):
        headers = error.headers or {}
        retry = headers.get("Retry-After", "")
        if error.code != 429 and not (error.code == 503 and retry):
            return ""
        delay = timedelta(hours=6 if host == OPENALEX else 1)
        if retry:
            try:
                delay = (timedelta(seconds=int(retry)) if retry.isdigit()
                         else parsedate_to_datetime(retry) - self.now())
            except (TypeError, ValueError, OverflowError):
                pass
        return self.failure(f"host:{host}", f"HTTP {error.code}", max(timedelta(minutes=1), delay))


@contextmanager
def activate(pacer):
    scope = _CURRENT.set(pacer)
    try:
        yield
    finally:
        _CURRENT.reset(scope)


@contextmanager
def request(url, *, pace=True):
    host = urlsplit(url).hostname
    pacer = _CURRENT.get()
    if pacer is not None:
        pacer.before(host, pace=pace)
    try:
        yield
    except HTTPError as error:
        if pacer is not None:
            limited_host = urlsplit(error.url or url).hostname or host
            until = pacer.limited(limited_host, error)
            if until and limited_host != host:
                pacer.failure(f"host:{host}", f"HTTP {error.code}", datetime.fromisoformat(until) - pacer.now())
        raise


def authorize_openalex(request):
    target = urlsplit(request.full_url)
    key = os.environ.get("OPENALEX_API_KEY", "").strip()
    if key and target.scheme == "https" and target.netloc == OPENALEX:
        request.add_unredirected_header("Authorization", f"Bearer {key}")


def ssl_context():
    """Return a default TLS context tolerant of legacy servers omitting close_notify."""
    ctx = ssl.create_default_context()
    ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    return ctx
