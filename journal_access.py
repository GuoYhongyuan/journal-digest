"""Interpret article-level open-access evidence from existing metadata sources."""

import json
import re
from datetime import date
from urllib.parse import urlencode, urlsplit


STATUS = {
    "publisher": "出版社开放版",
    "diamond": "出版社开放版 · 钻石 OA",
    "gold": "出版社开放版 · 金色 OA",
    "hybrid": "出版社开放版 · 混合 OA",
    "green": "机构或学科仓储有可读全文",
    "bronze": "出版社提供免费全文，开放许可待核",
    "open": "已有公开全文线索，版本与许可待核",
    "closed": "索引标记为非开放获取",
}
_DOI = re.compile(r"10\.\d{4,9}/[^\s,|]+", re.I)
_CC_PATH = re.compile(r"/(?:licenses/(?:by|by-sa|by-nd|by-nc|by-nc-sa|by-nc-nd)|publicdomain/zero)/\d+\.\d+(?:/.*)?$")
_HAN = re.compile(r"[\u3400-\u9fff]")
_LATIN = re.compile(r"[A-Za-z]{2,}")


def english(title, language=""):
    if isinstance(language, str) and language and language.casefold() not in {"und", "unknown"}:
        return language.casefold().replace("_", "-").split("-", 1)[0] in {"en", "eng", "english"}
    return bool(_LATIN.search(title) and not _HAN.search(title))


def decode(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) and all(isinstance(v, str) for v in value.values()) else {}


def https(url):
    if not isinstance(url, str) or not url or re.search(r"[\s\\]", url):
        return ""
    try:
        parts = urlsplit(url)
        return url if parts.scheme == "https" and parts.hostname and parts.username is None else ""
    except ValueError:
        return ""


def cc_license(url):
    try:
        parts = urlsplit(url or "")
    except (ValueError, TypeError):
        return ""
    if parts.netloc in {"creativecommons.org", "www.creativecommons.org"} and _CC_PATH.fullmatch(parts.path):
        return "https://creativecommons.org" + parts.path
    return ""


def openalex(work):
    meta = work.get("open_access")
    if not isinstance(meta, dict):
        return {}
    status = meta.get("oa_status")
    location = work.get("best_oa_location") or {}
    if not isinstance(location, dict):
        location = {}
    if meta.get("is_oa") is True and isinstance(status, str) and status in STATUS and status != "closed":
        url = next((valid for key in ("landing_page_url", "pdf_url") if (valid := https(location.get(key)))), "")
        return dict(status=status, source="OpenAlex", url=url or https(meta.get("oa_url")), checked=date.today().isoformat())
    if meta.get("is_oa") is False and status == "closed":
        return dict(status="closed", source="OpenAlex", url="", checked=date.today().isoformat())
    return {}


def crossref(work, doi, today=None):
    today = today or date.today()
    for item in work.get("license") or ():
        if not isinstance(item, dict) or item.get("content-version") != "vor":
            continue
        license_url = cc_license(item.get("URL"))
        if not license_url:
            continue
        start = item.get("start")
        if start:
            try:
                first_day = date(*start["date-parts"][0])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if first_day > today:
                continue
        elif item.get("delay-in-days") not in (0, None):
            continue
        return dict(status="publisher", source="Crossref 原刊许可", url="https://doi.org/" + doi,
                    license=license_url)
    return {}


def publisher(data, meta, url):
    license_url = cc_license(data.get("license") if isinstance(data.get("license"), str) else "") or cc_license(meta)
    if license_url:
        return dict(status="publisher", source="出版商文章页", url=https(url), license=license_url)
    if data.get("isAccessibleForFree") is True:
        return dict(status="bronze", source="文章全文页面", url=https(url))
    return {}


def legacy(url):
    return dict(status="open", source="OpenAlex 历次采集", url=url) if (url := https(url)) else {}


def priority(evidence):
    status = evidence.get("status")
    if status not in STATUS:
        return 0
    if status == "closed":
        return 1
    if status == "open":
        return 2
    if status == "publisher":
        return 5 if evidence.get("source") == "出版商文章页" else 4
    return 3


def prefer(first, second):
    """Prefer an explicit accessible version over a closed index finding."""
    if first.get("source") == second.get("source") == "OpenAlex":
        return second if second.get("checked", "") > first.get("checked", "") else first
    if first.get("status") == "closed" and second.get("status") == "open":
        return first
    if second.get("status") == "closed" and first.get("status") == "open":
        return second
    return second if priority(second) > priority(first) else first


def doi_batch(fetch_json, dois, *, source="OpenAlex"):
    keys = list(dict.fromkeys(doi for doi in dois if _DOI.fullmatch(doi)))
    for begin in range(0, len(keys), 40):
        batch = keys[begin:begin + 40]
        if source == "OpenAlex":
            query = dict(filter="doi:" + "|".join("https://doi.org/" + doi for doi in batch),
                         select="doi,open_access,best_oa_location,language", per_page=len(batch))
            data = fetch_json("https://api.openalex.org/works?" + urlencode(query))
            for item in data["results"]:
                doi = (item.get("doi") or "").lower().removeprefix("https://doi.org/")
                if doi in batch and (found := openalex(item)):
                    yield doi, found
        else:
            query = dict(filter=",".join("doi:" + doi for doi in batch), select="DOI,license", rows=len(batch))
            data = fetch_json("https://api.crossref.org/works?" + urlencode(query))
            for item in data["message"]["items"]:
                doi = (item.get("DOI") or "").lower()
                if doi in batch and (found := crossref(item, doi)):
                    yield doi, found
