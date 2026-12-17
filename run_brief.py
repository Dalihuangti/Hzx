#!/usr/bin/env python3
"""Incremental CNINFO brief pipeline.

Fetch -> download PDF text -> LLM analysis -> Markdown/HTML/RSS -> optional email.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

from download_text import PDF_DIR, TEXT_DIR, download, extract
from fetch_cninfo import DATA_DIR, TZ, dedupe, normalize, query_announcements

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
REPORT_DIR = ROOT / "reports"
SITE_DIR = ROOT / "site"
STATE_PATH = DATA_DIR / "state.json"

KEYWORDS = [
    "营业收入",
    "净利润",
    "利润总额",
    "回购",
    "订单",
    "在手订单",
    "合同",
    "签署",
    "对外投资",
    "增资",
    "研发",
    "减值",
    "担保",
    "分红",
    "利润分配",
    "总资产",
    "现金流量",
    "产能",
    "出货",
    "硅光",
    "12 英寸",
    "12英寸",
    "股东会",
    "董事会",
    "会计师事务所",
    "激励",
    "异常波动",
    "H 股",
    "H股",
]


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def load_dotenv_file() -> None:
    """Load KEY=VALUE pairs from <project>/.env without overriding real env vars."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"processed": []}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def get_text(item: dict) -> str:
    aid = item["announcementId"]
    pdf = PDF_DIR / f"{aid}.pdf"
    txt = TEXT_DIR / f"{aid}.txt"
    if txt.exists():
        return txt.read_text(encoding="utf-8")
    if not item.get("pdfUrl"):
        return ""
    try:
        download(item["pdfUrl"], pdf)
        text = extract(pdf)
        txt.parent.mkdir(parents=True, exist_ok=True)
        txt.write_text(text, encoding="utf-8")
        return text
    except Exception as exc:  # noqa: BLE001
        print(f"  !! pdf extract failed for {aid}: {exc}", file=sys.stderr)
        return ""


def clip_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    chunks: list[str] = []
    used = 0
    seen_ranges: list[tuple[int, int]] = []
    # Keep the opening section first, then keyword-centered snippets.
    head = text[: min(1800, max_chars)]
    chunks.append(head)
    used += len(head)
    for kw in KEYWORDS:
        for m in list(re.finditer(re.escape(kw), text))[:3]:
            start = max(0, m.start() - 260)
            end = min(len(text), m.end() + 420)
            if any(not (end <= a or start >= b) for a, b in seen_ranges):
                continue
            snippet = text[start:end]
            if used + len(snippet) > max_chars:
                break
            chunks.append(f"\n…{snippet}…\n")
            used += len(snippet)
            seen_ranges.append((start, end))
        if used >= max_chars:
            break
    return "".join(chunks)[:max_chars]


def build_prompt(company_sections: list[tuple[dict, list[dict]]]) -> list[dict[str, str]]:
    parts: list[str] = []
    for company, items in company_sections:
        parts.append(f"\n## {company['name']}（{company['code']}）\n")
        parts.append("公告清单：\n")
        for item in sorted(items, key=lambda x: x["date"], reverse=True):
            parts.append(f"- {item['date']} {item['title']}（id={item['announcementId']}）\n")
        parts.append("\n公告节选：\n")
        for item in sorted(items, key=lambda x: x["date"], reverse=True):
            text = item.get("_excerpt") or ""
            if not text:
                continue
            parts.append(
                f"\n### [{item['date']}] {item['title']}（id={item['announcementId']}）\n{text}\n"
            )

    system = (
        "你是一名严谨的 A 股公开信息分析助理。请只基于给出的巨潮资讯网公告内容进行分析，"
        "不要编造未披露的数据。必须区分“公告事实”与“分析推断”，重要结论尽量标注公告日期和标题。"
    )
    user = (
        "请基于以下巨潮资讯网公告，撰写一份中文《A股公司近期动态初步分析简报》。\n"
        "要求：\n"
        "1. 分别分析大金重工、燕东微的近期动态；没有新公告的公司可以简略说明。\n"
        "2. 每家公司包含：近期动态概览、关键财务/经营数据、重要事项、初步判断与后续关注点、风险提示。\n"
        "3. 数据要注明报告期/日期；对比数据要说明同比/环比口径；不要把预测写成事实。\n"
        "4. 最后给出两家公司动态的简要对比总结（若都分析）。\n"
        "5. 末尾注明：本简报基于公开公告，不构成投资建议。\n"
        "6. 使用 Markdown 格式，标题层级清晰，语言简洁客观。\n\n"
        "以下是公告资料：\n" + "".join(parts)
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def call_llm(config: dict, messages: list[dict[str, str]]) -> str:
    llm = config["llm"]
    key_env = llm.get("api_key_env", "DEEPSEEK_API_KEY")
    api_key = os.environ.get(key_env, "").strip()
    if not api_key:
        raise RuntimeError(
            f"环境变量 {key_env} 未设置。请配置 API Key 后重试，或先设置该环境变量。"
        )
    payload = {
        "model": llm["model"],
        "messages": messages,
        "temperature": llm.get("temperature", 0.3),
        "stream": False,
    }
    req = urllib.request.Request(
        llm["base_url"],
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=llm.get("timeout_seconds", 120)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:800]
        raise RuntimeError(f"LLM 请求失败 HTTP {exc.code}: {detail}") from exc
    try:
        return data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"LLM 返回格式异常: {json.dumps(data, ensure_ascii=False)[:800]}") from exc


def md_to_html(md: str) -> str:
    lines = md.splitlines()
    out: list[str] = []
    in_list = False
    for raw in lines:
        line = raw.rstrip()
        if not line:
            if in_list:
                out.append("</ul>")
                in_list = False
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", line)
        if heading:
            if in_list:
                out.append("</ul>")
                in_list = False
            level = len(heading.group(1))
            out.append(f"<h{level}>{html.escape(heading.group(2))}</h{level}>")
            continue
        if line.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline_md(line[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append(f"<p>{inline_md(line)}</p>")
    if in_list:
        out.append("</ul>")
    body = "\n".join(out)
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<style>body{max-width:860px;margin:2rem auto;padding:0 1rem;"
        "font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;line-height:1.7;color:#1f2937}"
        "h1{font-size:1.7rem}h2{border-bottom:1px solid #e5e7eb;padding-bottom:.3rem}"
        "li{margin:.3rem 0}code{background:#f3f4f6;padding:.1rem .3rem;border-radius:4px}</style>"
        "</head><body>" + body + "</body></html>"
    )


def inline_md(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def report_title(md: str, fallback: str) -> str:
    for line in md.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def rebuild_site(config: dict) -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    reports = sorted(REPORT_DIR.glob("*.md"), reverse=True)
    base_url = config["rss"].get("link", "")
    entries: list[str] = []
    for path in reports:
        date = path.stem[:10]
        md = path.read_text(encoding="utf-8")
        title = report_title(md, path.stem)
        page = SITE_DIR / f"{date}.html"
        page.write_text(md_to_html(md), encoding="utf-8")
        link = urljoin(base_url, f"{date}.html") if base_url else f"{date}.html"
        content = md_to_html(md)
        entries.append(
            "  <entry>\n"
            f"    <title>{html.escape(title)}</title>\n"
            f"    <link href=\"{html.escape(link)}\"/>\n"
            f"    <id>{html.escape(link)}</id>\n"
            f"    <updated>{date}T08:00:00+08:00</updated>\n"
            f"    <content type=\"html\">{html.escape(content)}</content>\n"
            "  </entry>"
        )
    latest = reports[0].stem[:10] if reports else dt.datetime.now(TZ).strftime("%Y-%m-%d")
    feed = (
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n"
        "<feed xmlns=\"http://www.w3.org/2005/Atom\">\n"
        f"  <title>{html.escape(config['rss'].get('title', 'CNINFO Brief'))}</title>\n"
        f"  <link href=\"{html.escape(base_url)}\" rel=\"self\"/>\n"
        f"  <id>{html.escape(base_url)}</id>\n"
        f"  <updated>{latest}T08:00:00+08:00</updated>\n"
        f"  <subtitle>{html.escape(config['rss'].get('description', ''))}</subtitle>\n"
        + "\n".join(entries)
        + "\n</feed>\n"
    )
    (SITE_DIR / "feed.xml").write_text(feed, encoding="utf-8")


def send_email(config: dict, subject: str, text: str, html_body: str) -> None:
    email_cfg = config.get("email", {})
    if not email_cfg.get("enabled"):
        return
    host = os.environ.get(email_cfg.get("smtp_host_env", "SMTP_HOST"), "").strip()
    port = int(os.environ.get(email_cfg.get("smtp_port_env", "SMTP_PORT"), "465"))
    user = os.environ.get(email_cfg.get("smtp_user_env", "SMTP_USER"), "").strip()
    password = os.environ.get(email_cfg.get("smtp_pass_env", "SMTP_PASS"), "")
    mail_from = os.environ.get(email_cfg.get("mail_from_env", "MAIL_FROM"), user).strip()
    mail_to = [
        x.strip()
        for x in os.environ.get(email_cfg.get("mail_to_env", "MAIL_TO"), "").split(",")
        if x.strip()
    ]
    missing = [name for name, val in {"SMTP_HOST": host, "SMTP_USER": user, "SMTP_PASS": password, "MAIL_TO": mail_to}.items() if not val]
    if missing:
        raise RuntimeError("邮件配置缺少环境变量: " + ", ".join(missing))
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = mail_from
    msg["To"] = ", ".join(mail_to)
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    if port == 465:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=context, timeout=60) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=60) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(user, password)
            smtp.send_message(msg)


def send_webhook(config: dict, subject: str, text: str) -> None:
    webhook_cfg = config.get("webhook", {})
    if not webhook_cfg.get("enabled"):
        return
    url = os.environ.get(webhook_cfg.get("url_env", "WEBHOOK_URL"), "").strip()
    if not url:
        raise RuntimeError("Webhook 已启用但环境变量 WEBHOOK_URL 未设置")
    fmt = webhook_cfg.get("format", "generic")
    if fmt == "feishu":
        payload = {"msg_type": "text", "content": {"text": f"{subject}\n\n{text}"}}
    elif fmt == "dingtalk":
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": subject, "text": f"### {subject}\n\n{text}"},
        }
    elif fmt == "wecom":
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": f"### {subject}\n\n{text[:3800]}"},
        }
    else:
        payload = {"title": subject, "text": text}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Webhook 推送失败 HTTP {exc.code}: {detail}") from exc


def deliver_report(
    config: dict,
    path: Path,
    *,
    no_email: bool = False,
    no_deliver: bool = False,
) -> bool:
    """Send one existing Markdown report via enabled channels. Returns whether delivered."""
    if no_deliver:
        return False
    analysis = path.read_text(encoding="utf-8")
    title = report_title(analysis, path.stem)
    subject = f"巨潮资讯动态简报 {path.stem[:10]}"
    delivered = False
    email_cfg = config.get("email", {})
    if not no_email and email_cfg.get("enabled"):
        env_names = [
            email_cfg.get("smtp_host_env", "SMTP_HOST"),
            email_cfg.get("smtp_user_env", "SMTP_USER"),
            email_cfg.get("smtp_pass_env", "SMTP_PASS"),
            email_cfg.get("mail_from_env", "MAIL_FROM"),
            email_cfg.get("mail_to_env", "MAIL_TO"),
        ]
        if any(os.environ.get(name, "").strip() for name in env_names):
            send_email(config, subject, analysis, md_to_html(analysis))
            delivered = True
        else:
            print("email skipped: SMTP environment variables are not set")
    webhook_cfg = config.get("webhook", {})
    if webhook_cfg.get("enabled"):
        webhook_url = os.environ.get(webhook_cfg.get("url_env", "WEBHOOK_URL"), "").strip()
        if webhook_url:
            send_webhook(config, subject, analysis)
            delivered = True
        else:
            print("webhook skipped: WEBHOOK_URL is not set")
    if not delivered:
        print("delivery skipped: no channel has credentials configured")
    return delivered


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, help="lookback days (default from config)")
    parser.add_argument("--force", action="store_true", help="ignore processed state and analyze all fetched items")
    parser.add_argument("--no-email", action="store_true", help="do not send email even if enabled")
    parser.add_argument("--no-deliver", action="store_true", help="do not send email or webhook")
    parser.add_argument("--deliver-only", action="store_true", help="deliver today's report; analyze first if missing")
    parser.add_argument("--force-deliver", action="store_true", help="send even if today's report was already delivered")
    parser.add_argument("--render-only", action="store_true", help="only rebuild site/feed from existing reports")
    parser.add_argument("--dry-run", action="store_true", help="fetch/extract and print prompt size without calling LLM")
    args = parser.parse_args()

    load_dotenv_file()
    config = load_config()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    if args.render_only:
        rebuild_site(config)
        print("rebuilt site/feed.xml")
        return 0

    state = load_state()
    processed = set(state.get("processed", []))
    today_str = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    if args.deliver_only:
        today_report = REPORT_DIR / f"{today_str}.md"
        if today_report.exists():
            if state.get("last_delivered") == today_str and not args.force_deliver:
                print(f"{today_str} report already delivered; skip (use --force-deliver to resend)")
                return 0
            try:
                delivered = deliver_report(
                    config, today_report, no_email=args.no_email, no_deliver=args.no_deliver
                )
            except Exception as exc:  # noqa: BLE001
                print(f"delivery failed: {exc}", file=sys.stderr)
                return 1
            if delivered:
                state["last_delivered"] = today_str
                save_state(state)
            return 0
        print(f"no report for {today_str}; running analysis first")

    days = args.days or config.get("lookback_days", 30)
    end = dt.datetime.now(TZ).date()
    start = end - dt.timedelta(days=days)
    max_per_item = config.get("max_text_chars_per_announcement", 7000)
    max_per_company = config.get("max_total_text_chars_per_company", 35000)

    company_sections: list[tuple[dict, list[dict]]] = []
    new_ids: list[str] = []
    for company in config["companies"]:
        raw_items = query_announcements(company, start.isoformat(), end.isoformat())
        items = dedupe([normalize(x) for x in raw_items])
        items.sort(key=lambda x: (x["date"], x["announcementId"]), reverse=True)
        if args.force:
            selected = items
        else:
            selected = [i for i in items if i["announcementId"] not in processed]
        if not selected:
            print(f"{company['name']}: no new announcements in {start}~{end}")
            continue
        print(f"{company['name']}: {len(selected)} new announcements")
        budget = max_per_company
        enriched: list[dict] = []
        for item in selected:
            copy = dict(item)
            if budget > 0:
                text = get_text(item)
                excerpt = clip_text(text, min(max_per_item, budget))
                copy["_excerpt"] = excerpt
                budget -= len(excerpt)
            enriched.append(copy)
            new_ids.append(item["announcementId"])
        company_sections.append((company, enriched))

    if not company_sections:
        if args.dry_run:
            print("nothing new to analyze")
            return 0
        print("nothing new to analyze; preparing daily no-update notice")
        report_path = REPORT_DIR / f"{today_str}.md"
        if not report_path.exists():
            previous = sorted(REPORT_DIR.glob("*.md"), reverse=True)
            previous_hint = ""
            if previous:
                previous_hint = (
                    f"\n最近一份分析报告：`{previous[0].name}`。\n"
                )
            body = (
                f"# A股公司近期动态初步分析（{today_str}）\n\n"
                f"今日（{today_str}）巨潮资讯网未检索到大金重工（002487）、"
                f"燕东微（688172）的新增公告，暂无需要更新的动态。\n"
                f"{previous_hint}\n"
                "> 本简报基于公开公告，不构成投资建议。\n"
            )
            report_path.write_text(body, encoding="utf-8")
            print(f"report saved: {report_path}")
        rebuild_site(config)
        state["last_run"] = dt.datetime.now(TZ).isoformat()
        save_state(state)
        try:
            delivered = deliver_report(
                config, report_path, no_email=args.no_email, no_deliver=args.no_deliver
            )
        except Exception as exc:  # noqa: BLE001
            print(f"delivery failed: {exc}", file=sys.stderr)
            return 1
        if delivered:
            state["last_delivered"] = today_str
            save_state(state)
        return 0

    messages = build_prompt(company_sections)
    if args.dry_run:
        total = sum(len(m["content"]) for m in messages)
        print(f"dry-run: prompt chars={total}")
        return 0

    analysis = call_llm(config, messages)
    if not analysis.startswith("#"):
        analysis = f"# A股公司近期动态初步分析（{today_str}）\n\n{analysis}"
    report_path = REPORT_DIR / f"{today_str}.md"
    report_path.write_text(analysis + "\n", encoding="utf-8")
    rebuild_site(config)
    print(f"report saved: {report_path}")
    print(f"feed saved: {SITE_DIR / 'feed.xml'}")

    state["processed"] = sorted(processed | set(new_ids))
    state["last_run"] = dt.datetime.now(TZ).isoformat()
    save_state(state)

    try:
        delivered = deliver_report(
            config, report_path, no_email=args.no_email, no_deliver=args.no_deliver
        )
    except Exception as exc:  # noqa: BLE001
        print(f"delivery failed: {exc}", file=sys.stderr)
        print("report is saved; rerun with --deliver-only to retry delivery", file=sys.stderr)
        return 1
    if delivered:
        state["last_delivered"] = today_str
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
