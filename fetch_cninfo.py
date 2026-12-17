#!/usr/bin/env python3
"""Fetch CNINFO (巨潮资讯网) announcements for configured A-share companies.

Uses the public disclosure query endpoint that the CNINFO website itself calls.
No API key is required.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
CNINFO_QUERY = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_PDF = "http://static.cninfo.com.cn/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
# CNINFO timestamps use China Standard Time. Use a fixed UTC+8 offset so the
# project does not depend on the IANA tzdata package on other Windows machines.
TZ = dt.timezone(dt.timedelta(hours=8))

COMPANIES = [
    {
        "name": "大金重工",
        "code": "002487",
        "orgId": "9900014996",
        "column": "szse",
        "plate": "sz",
    },
    {
        "name": "燕东微",
        "code": "688172",
        "orgId": "9900053758",
        "column": "sse",
        "plate": "sh",
    },
]


def _request(url: str, data: dict[str, str] | None = None, timeout: int = 30) -> bytes:
    body = urllib.parse.urlencode(data).encode("utf-8") if data else None
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "http://www.cninfo.com.cn/new/commonUrl?url=disclosure/list/notice",
    }
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        headers["X-Requested-With"] = "XMLHttpRequest"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def query_announcements(company: dict[str, str], start: str, end: str, page_size: int = 30) -> list[dict]:
    all_items: list[dict] = []
    page = 1
    seen_pages: set[tuple[str, ...]] = set()
    while True:
        payload = {
            "pageNum": str(page),
            "pageSize": str(page_size),
            "column": company["column"],
            "tabName": "fulltext",
            "plate": company["plate"],
            "stock": f"{company['code']},{company['orgId']}",
            "searchkey": "",
            "secDate": "",
            "tdate": "",
            "type": "",
            "category": "",
            "trade": "",
            "seDate": f"{start}~{end}",
            "sortName": "",
            "sortType": "",
            "isHLtitle": "true",
        }
        raw = _request(CNINFO_QUERY, payload)
        data = json.loads(raw.decode("utf-8"))
        items = data.get("announcements") or []
        # CNINFO caps pageSize at 30 and repeats page 1 when a larger size is
        # requested; guard against that to avoid an infinite duplicate loop.
        page_key = tuple(str(x.get("announcementId")) for x in items)
        if page_key in seen_pages:
            break
        seen_pages.add(page_key)
        all_items.extend(items)
        total = int(data.get("totalRecordNum") or data.get("totalAnnouncement") or 0)
        if not items or len(all_items) >= total:
            break
        page += 1
    return all_items


def normalize(item: dict) -> dict:
    ts = item.get("announcementTime")
    published = (
        dt.datetime.fromtimestamp(ts / 1000, tz=TZ).strftime("%Y-%m-%d")
        if isinstance(ts, (int, float))
        else ""
    )
    return {
        "code": item.get("secCode") or "",
        "name": item.get("secName") or "",
        "title": item.get("announcementTitle") or "",
        "date": published,
        "announcementId": item.get("announcementId") or "",
        "pdfUrl": (
            CNINFO_PDF + (item.get("adjunctUrl") or "")
            if item.get("adjunctUrl")
            else ""
        ),
        "size": item.get("adjunctSize") or 0,
    }


def dedupe(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for item in items:
        key = item.get("announcementId") or (
            item.get("code", ""),
            item.get("title", ""),
            item.get("date", ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=90, help="how many days back to fetch (default 90)")
    parser.add_argument("--start", help="start date YYYY-MM-DD (overrides --days)")
    parser.add_argument("--end", default=dt.datetime.now(TZ).strftime("%Y-%m-%d"))
    args = parser.parse_args()

    end = dt.date.fromisoformat(args.end)
    start = dt.date.fromisoformat(args.start) if args.start else end - dt.timedelta(days=args.days)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    for company in COMPANIES:
        items = dedupe(
            [normalize(x) for x in query_announcements(company, start.isoformat(), end.isoformat())]
        )
        items.sort(key=lambda x: (x["date"], x["announcementId"]), reverse=True)
        out = DATA_DIR / f"announcements_{company['code']}.json"
        out.write_text(
            json.dumps(
                {"company": company, "range": [start.isoformat(), end.isoformat()], "items": items},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"== {company['name']} ({company['code']}) {start}~{end}: {len(items)} announcements -> {out}")
        for item in items:
            print(f"  {item['date']}  {item['title']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
