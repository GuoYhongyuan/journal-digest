"""Expand and live-verify Chinese journal metadata and collection sources."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import journal_catalog as catalog
import journal_cnki_rss as cnki_rss

DIRECTORY_PATH = ROOT / "journal_cn_directory.json"

VERIFIED_SOURCE_KEY = "cn-core-verified"
VERIFIED_SOURCE_META = {
    "label": "中文核心期刊（知网公开 RSS 已验真）",
    "url": "https://rss.cnki.net/",
}

DIRTY_TITLE_FIXES = {
    "2096-7713": ("公共管理评论", ["公共管理评论(总 18-21 期)"]),
}

ARCHIVE_URLS = {
    "1000-0585": "https://www.dlyj.ac.cn/CN/archive_by_issues",
    "1000-8462": "https://www.jjdl.com.cn/CN/archive_by_issues",
    "1007-7588": "https://www.resci.cn/CN/archive_by_issues",
    "1000-3037": "https://www.jnr.ac.cn/CN/archive_by_issues",
}

DEDICATED_ISSNS = {"0375-5444", "1002-4921"}

SEED_CNKI_CODES = {
    "1006-480X": "GGYY",  # 中国工业经济
    "2095-1086": "JJXU",  # 经济学(季刊)
    "1007-9807": "JCYJ",  # 管理科学学报
    "1002-5502": "GLSJ",  # 管理世界
    "0577-9154": "JJYJ",  # 经济研究
    "1003-2886": "KJYJ",  # 会计研究
    "0250-3301": "HJKZ",  # 环境科学
    "1000-5420": "ZRDX",  # 中国人民大学学报
    "1000-5919": "BDZK",  # 北京大学学报：哲学社会科学版
    "1000-4238": "FXZZ",  # 法学
    "1000-6788": "XTLL",  # 系统工程理论与实践
    "1000-6087": "RKYZ",  # 人口研究
    "1000-6389": "NJWT",  # 农业经济问题
    "1000-4181": "ZJJW",  # 中国经济问题
    "1006-4583": "ZNCG",  # 中国农村观察
    "0254-4156": "MOTO",  # 自动化学报
}

EXPANSION_JOURNALS = (
    ("生态学报", "1000-0933"),
    ("遥感学报", "1007-4619"),
    ("环境科学", "0250-3301"),
    ("应用生态学报", "1001-9332"),
    ("植物生态学报", "1005-264X"),
    ("计算机学报", "0254-4164"),
    ("软件学报", "1000-9825"),
    ("自动化学报", "0254-4156"),
    ("电子学报", "0372-2112"),
    ("通信学报", "1000-436X"),
    ("新闻与传播研究", "1005-2577"),
    ("现代传播", "1007-8770"),
    ("国际新闻界", "1002-5685"),
    ("图书与情报", "1003-6938"),
    ("现代情报", "1008-0821"),
    ("情报理论与实践", "1000-7490"),
    ("档案学通讯", "1001-201X"),
    ("社会学评论", "2095-5154"),
    ("民族研究", "0256-1891"),
    ("马克思主义研究", "1006-5199"),
    ("北京大学教育评论", "1671-9468"),
    ("复旦教育论坛", "1672-0059"),
    ("城市问题", "1002-2031"),
    ("经济纵横", "1007-7685"),
    ("农业技术经济", "1000-6370"),
    ("文学评论", "0511-4683"),
    ("文艺研究", "0257-5876"),
    ("外国文学评论", "1001-6368"),
    ("中国语文", "0578-1949"),
    ("外语教学与研究", "1000-0429"),
    ("当代语言学", "1007-8274"),
    ("世界历史", "1002-011X"),
    ("近代史研究", "1001-6708"),
    ("中国史研究", "1002-7963"),
    ("考古学报", "0453-2902"),
    ("现代法学", "1001-2397"),
    ("法学家", "1005-0221"),
    ("法商研究", "1672-0393"),
    ("清华法学", "1673-9280"),
    ("当代法学", "1003-4781"),
    ("比较法研究", "1004-8561"),
    ("环球法律评论", "1009-6728"),
)


def verify_entry(entry):
    issn = entry["issn"]
    if entry.get("archive_url") or issn in DEDICATED_ISSNS:
        return issn, ""
    codes = []
    if seeded := SEED_CNKI_CODES.get(issn) or entry.get("cnki_code"):
        codes.append(seeded.upper())
    for candidate in cnki_rss.candidate_codes(entry["title"], entry.get("aliases") or ()):
        if candidate not in codes:
            codes.append(candidate)
    names = (entry["title"], *(entry.get("aliases") or ()))
    for code in codes:
        try:
            papers = cnki_rss.feed_papers(code, names)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if papers:
            return issn, code
    return issn, ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Write the reviewed candidates to a new file.")
    output = parser.parse_args().output.resolve()
    if output.exists() or output == DIRECTORY_PATH:
        parser.error("Choose an output file that does not already exist.")
    if not output.parent.is_dir():
        parser.error("The output directory must exist.")

    payload = json.loads(DIRECTORY_PATH.read_text(encoding="utf-8"))
    payload.setdefault("sources", {})[VERIFIED_SOURCE_KEY] = VERIFIED_SOURCE_META

    by_issn = {}
    for raw in payload["journals"]:
        issn = catalog.normalize_issn(raw["issn"])
        item = {
            "title": raw["title"].strip(),
            "issn": issn,
            "source": raw["source"],
            "aliases": list(dict.fromkeys(raw.get("aliases") or [])),
        }
        if raw.get("cnki_code"):
            item["cnki_code"] = raw["cnki_code"].strip().upper()
        if raw.get("archive_url"):
            item["archive_url"] = raw["archive_url"].strip()
        if issn in DIRTY_TITLE_FIXES:
            clean_title, extra_aliases = DIRTY_TITLE_FIXES[issn]
            item["title"] = clean_title
            item["aliases"] = list(dict.fromkeys([*item["aliases"], *extra_aliases]))
        if issn in ARCHIVE_URLS:
            item["archive_url"] = ARCHIVE_URLS[issn]
            item.pop("cnki_code", None)
        by_issn[issn] = item

    for title, raw_issn in EXPANSION_JOURNALS:
        issn = catalog.normalize_issn(raw_issn)
        if issn not in by_issn:
            by_issn[issn] = {
                "title": title,
                "issn": issn,
                "source": VERIFIED_SOURCE_KEY,
                "aliases": [],
            }

    entries = list(by_issn.values())
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(pool.map(verify_entry, entries))

    claimed_codes = {}
    for item in entries:
        issn = item["issn"]
        code = results.get(issn, "")
        if code and code not in claimed_codes:
            claimed_codes[code] = issn
            item["cnki_code"] = code
        else:
            item.pop("cnki_code", None)

    entries.sort(key=lambda row: row["issn"])
    payload["verified_on"] = date.today().isoformat()
    payload["journals"] = entries
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    archive_ready = sum(1 for item in entries if item.get("archive_url"))
    cnki_ready = sum(1 for item in entries if item.get("cnki_code"))
    total_ready = sum(1 for item in entries if item.get("archive_url") or item.get("cnki_code") or item["issn"] in DEDICATED_ISSNS)
    unmatched = [f"{item['title']}({item['issn']})" for item in entries if not (item.get("archive_url") or item.get("cnki_code") or item["issn"] in DEDICATED_ISSNS)]
    print(f"total={len(entries)} archive_ready={archive_ready} cnki_ready={cnki_ready} total_ready={total_ready} unmatched={len(unmatched)}")
    print("unmatched sample:", unmatched[:40])


if __name__ == "__main__":
    main()
