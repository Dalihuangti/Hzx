#!/usr/bin/env python3
"""Fetch optional market snapshot from Eastmoney public quote endpoints.

The brief still works when this data source is unreachable: every call returns
None on failure and the prompt explicitly marks missing data as unknown.
"""
from __future__ import annotations

import datetime as dt
import json
import urllib.request
from typing import Any

from fetch_cninfo import TZ

QUOTE_URL = "https://push2.eastmoney.com/api/qt/stock/get"
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def _get_json(url: str, timeout: int = 10, tries: int = 2) -> dict | None:
    headers = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            if attempt + 1 == tries:
                return None
    return None


def _div100(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return round(value / 100, 2)
    return None


def fetch_quote(secid: str) -> dict | None:
    fields = "f43,f57,f58,f60,f116,f117,f162,f167,f170,f86"
    data = _get_json(f"{QUOTE_URL}?secid={secid}&fields={fields}")
    row = (data or {}).get("data")
    if not isinstance(row, dict) or row.get("f43") in (None, "-"):
        return None
    return {
        "code": row.get("f57"),
        "name": row.get("f58"),
        "price": _div100(row.get("f43")),
        "prev_close": _div100(row.get("f60")),
        "change_pct": _div100(row.get("f170")),
        "total_market_cap": row.get("f116"),
        "float_market_cap": row.get("f117"),
        "pe_dynamic": _div100(row.get("f162")),
        "pb": _div100(row.get("f167")),
        "as_of_ts": row.get("f86"),
    }


def fetch_kline(secid: str, begin: str, end: str) -> list[tuple[str, float]]:
    url = (
        f"{KLINE_URL}?secid={secid}&fields1=f1,f2&fields2=f51,f53"
        f"&klt=101&fqt=1&beg={begin}&end={end}&lmt=200"
    )
    data = _get_json(url)
    rows = ((data or {}).get("data") or {}).get("klines") or []
    out: list[tuple[str, float]] = []
    for raw in rows:
        try:
            date, close = raw.split(",")[:2]
            out.append((date, float(close)))
        except (ValueError, AttributeError):
            continue
    return out


def period_return(secid: str, start_date: dt.date, end_date: dt.date) -> dict | None:
    # Fetch a little before the start so we can pick the first close on/after start_date.
    begin = (start_date - dt.timedelta(days=10)).strftime("%Y%m%d")
    end = end_date.strftime("%Y%m%d")
    rows = fetch_kline(secid, begin, end)
    if len(rows) < 2:
        return None
    eligible = [r for r in rows if r[0] >= start_date.isoformat()]
    if not eligible:
        eligible = rows[:1]
    first = eligible[0]
    last = rows[-1]
    if first[1] == 0:
        return None
    return {
        "first_date": first[0],
        "first_close": first[1],
        "last_date": last[0],
        "last_close": last[1],
        "return_pct": round((last[1] / first[1] - 1) * 100, 2),
    }


def build_market_snapshot(config: dict) -> dict | None:
    """Return quote/3-month relative performance for configured companies and peers."""
    market_cfg = config.get("market", {})
    if not market_cfg.get("enabled", True):
        return None
    period_days = int(market_cfg.get("period_days", 90))
    end_date = (dt.datetime.now(TZ).date() - dt.timedelta(days=1))
    start_date = end_date - dt.timedelta(days=period_days)
    snapshot: dict[str, Any] = {
        "period": {"start": start_date.isoformat(), "end": end_date.isoformat()},
        "companies": {},
        "peers": {},
        "source": "东方财富公开行情/板块历史（前复权）",
    }
    for company in config.get("companies", []):
        secid = company.get("secid")
        if not secid:
            continue
        entry: dict[str, Any] = {"name": company["name"], "code": company["code"]}
        quote = fetch_quote(secid)
        if quote:
            entry["quote"] = quote
        step = period_return(secid, start_date, end_date)
        if step:
            entry["period_return"] = step
        benchmark = company.get("benchmark")
        if benchmark:
            bench = period_return(benchmark["secid"], start_date, end_date)
            if bench:
                entry["benchmark"] = {"name": benchmark["name"], **bench}
                if step:
                    entry["relative_return_pp"] = round(
                        step["return_pct"] - bench["return_pct"], 2
                    )
        snapshot["companies"][company["code"]] = entry
    for peer in market_cfg.get("peers", []):
        step = period_return(peer["secid"], start_date, end_date)
        if step:
            snapshot["peers"][peer["name"]] = step
    if not snapshot["companies"] and not snapshot["peers"]:
        return None
    last_dates = [
        entry.get("period_return", {}).get("last_date")
        for entry in snapshot["companies"].values()
        if entry.get("period_return", {}).get("last_date")
    ]
    if last_dates:
        snapshot["period"]["end"] = max(last_dates)
    return snapshot
