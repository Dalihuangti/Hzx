#!/usr/bin/env python3
"""Download selected CNINFO announcement PDFs and extract text with pypdf."""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENDOR_DIR = ROOT / "vendor"
if VENDOR_DIR.exists():
    sys.path.insert(0, str(VENDOR_DIR))

from pypdf import PdfReader

DATA_DIR = ROOT / "data"
PDF_DIR = DATA_DIR / "pdfs"
TEXT_DIR = DATA_DIR / "text"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def download(url: str, dest: Path, timeout: int = 60) -> None:
    if dest.exists() and dest.stat().st_size > 1000:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Referer": "http://www.cninfo.com.cn/"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        dest.write_bytes(resp.read())


def extract(pdf_path: Path) -> str:
    reader = PdfReader(str(pdf_path))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:  # noqa: BLE001
            pages.append(f"[page extract failed: {exc}]")
    text = "\n".join(pages)
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def iter_items(path: Path):
    data = json.loads(path.read_text(encoding="utf-8"))
    for item in data["items"]:
        yield item


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", nargs="*", help="announcement ids to fetch")
    parser.add_argument("--match", nargs="*", help="fetch announcements whose title contains any keyword")
    parser.add_argument("--all", action="store_true", help="fetch every announcement in data/")
    args = parser.parse_args()

    if not (args.ids or args.match or args.all):
        parser.error("pass --ids, --match, or --all")

    wanted_ids = set(args.ids or [])
    keywords = args.match or []
    seen: set[str] = set()
    for path in sorted(DATA_DIR.glob("announcements_*.json")):
        for item in iter_items(path):
            aid = item["announcementId"]
            if aid in seen:
                continue
            if args.all or aid in wanted_ids or any(k in item["title"] for k in keywords):
                seen.add(aid)
                pdf = PDF_DIR / f"{aid}.pdf"
                txt = TEXT_DIR / f"{aid}.txt"
                print(f"fetch {aid} {item['date']} {item['title']}")
                try:
                    download(item["pdfUrl"], pdf)
                    if not txt.exists():
                        txt.parent.mkdir(parents=True, exist_ok=True)
                        txt.write_text(extract(pdf), encoding="utf-8")
                    print(f"  -> {txt} ({len(pdf.read_bytes())} bytes pdf)")
                except Exception as exc:  # noqa: BLE001
                    print(f"  !! failed: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
