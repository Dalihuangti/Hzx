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
from market_data import build_market_snapshot
import store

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


def build_prompt(
    company_sections: list[tuple[dict, list[dict]]],
    market_snapshot: dict | None = None,
) -> list[dict[str, str]]:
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
        "你是一名严谨的 A 股投资研究助理，遵循机构研究底稿流程：从财务与经营、"
        "业务与行业、公司治理与股本、估值与风险四个维度分析，并且只基于给定资料，"
        "不要编造未披露的数据。必须区分“公告事实”与“分析推断”，重要结论标注来源日期和公告标题；"
        "未披露或未获取的数据明确写为“未知/待核实”。"
    )
    user = (
        "请基于以下巨潮资讯网公告与市场数据，撰写一份中文《A股公司投资研究与动态跟踪报告》。\n"
        "要求：\n"
        "1. 研究框架：按以下四个维度组织每家公司：\n"
        "   (a) 财务与经营：营业收入、毛利率、归母/扣非净利润、经营现金流与净利润匹配度、"
        "应收账款/合同资产/存货/合同负债、资本开支、折旧、有息负债、融资与现金状况；"
        "不能只看利润增速，需说明盈利质量与现金流是否匹配。\n"
        "   (b) 业务与行业：主要产品、客户与供应商集中度、订单/产能/交付、行业供需、技术迭代与政策；"
        "严格区分正式合同、中标/框架协议与实际交付、收入确认、回款；结合行业信息验证，无法验证的写“待核实”。\n"
        "   (c) 公司治理与股本：控股股东/高管增减持、股权质押、限售解禁、再融资、股权激励、"
        "关联交易、诉讼、审计意见/审计机构变更、回购与分红。\n"
        "   (d) 估值与风险：结合给出的行情/基准表现，评价相对强弱；给出乐观/基准/悲观情景及触发条件、"
        "证伪信号与风险提示；不给出确定性目标价，不把预测当事实。\n"
        "2. 公司专属重点：\n"
        "   - 大金重工：沿“合同→交付→毛利→回款”逐项核对订单能否转化为收入和现金流；"
        "关注海上风电项目、产能利用率、海外占比、汇率、贸易政策、原材料/运输对毛利率的影响。\n"
        "   - 燕东微：沿“产线投产→产能利用率→毛利率→现金流”核对；关注 12 英寸爬坡、折旧、"
        "资本开支与融资需求、产品结构、客户认证/集中度、行业景气与价格；扩产不等于短期利润同步增加。\n"
        "   - 均胜电子：沿“订单→量产→毛利率→现金流”核对；关注汽车电子智能化订单量产、"
        "汽车安全全球份额与整合、全球车市需求、原材料/汇率影响、客户集中度、战投与降负债、回购注销。\n"
        "3. 每家公司必须包含一个“跟踪表”，列为：跟踪指标｜最新数据｜来源与日期｜与预期差异｜"
        "对投资逻辑的影响｜下一步验证事项。\n"
        "4. 给出各公司的对比总结：股价相对行业强弱、行业需求变化、业绩能否验证市场预期。\n"
        "5. 报告末尾注明：本报告基于公开公告与公开市场数据整理，不构成投资建议。\n"
        "6. 使用 Markdown 格式（可使用表格），标题清晰、语言客观。\n\n"
        "以下是公告资料：\n" + "".join(parts)
    )
    if market_snapshot:
        user += (
            "\n\n## 市场数据（东方财富公开行情，前复权）\n"
            + json.dumps(market_snapshot, ensure_ascii=False, indent=2)
            + "\n注意：以上行情/估值数据仅作参考，若与最新收盘或公告不一致请以公告和行情原始页面为准。"
        )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def build_incremental_prompt(
    company_sections: list[tuple[dict, list[dict]]],
    market_snapshot: dict | None,
    context: str,
    db_summary: dict,
) -> list[dict[str, str]]:
    """Prompt for a short daily delta report based only on new DB records."""
    parts: list[str] = []
    for company, items in company_sections:
        parts.append(f"\n## {company['name']}（{company['code']}）新增记录\n")
        for item in sorted(items, key=lambda x: x["date"], reverse=True):
            parts.append(
                f"- {item['date']} {item['title']}（id={item['announcementId']}）\n"
            )
        parts.append("\n新增公告节选：\n")
        for item in sorted(items, key=lambda x: x["date"], reverse=True):
            text = item.get("_excerpt") or ""
            if text:
                parts.append(
                    f"\n### [{item['date']}] {item['title']}（id={item['announcementId']}）\n{text}\n"
                )
    system = (
        "你是一名严谨的 A 股投资研究助理。请只基于本次新增公告/数据撰写简短增量更新，"
        "参考已有研究结论但不要重复完整历史，区分公告事实与推断，未披露数据写“未知/待核实”。"
    )
    user = (
        "请撰写一份**简短的每日增量更新报告**（约 600—1200 字，Markdown）。\n"
        "要求：\n"
        "1. 只分析本次新增的公告/数据，重点说明：新增事实（日期、公告标题、关键数字）、"
        "对之前投资逻辑或跟踪指标的影响、下一步验证事项；\n"
        "2. 某家公司没有新增内容时一句话说明即可，不要重复历史财务数据；\n"
        "3. 如果市场数据有更新，可用一两句话说明相对行业表现；\n"
        "4. 可保留一个精简跟踪表（仅列发生变化或需重点跟踪的指标）；\n"
        "5. 末尾注明：本报告基于公开公告与公开市场数据整理，不构成投资建议。\n\n"
        "【历史报告摘要（仅作背景，不要复述）】\n"
        + (context[:5000] if context else "无")
        + "\n\n【数据库统计】\n"
        + json.dumps(db_summary, ensure_ascii=False, indent=2)
        + "\n\n【本次新增资料】\n"
        + "".join(parts)
    )
    if market_snapshot:
        user += (
            "\n\n【市场数据（最新）】\n"
            + json.dumps(market_snapshot, ensure_ascii=False, indent=2)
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
    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.rstrip()
        if not line:
            if in_list:
                out.append("</ul>")
                in_list = False
            i += 1
            continue
        # Markdown pipe table (header + separator + body rows)
        if line.lstrip().startswith("|") and i + 1 < len(lines) and re.match(
            r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", lines[i + 1]
        ):
            if in_list:
                out.append("</ul>")
                in_list = False
            def cells(row: str) -> list[str]:
                return [c.strip() for c in row.strip().strip("|").split("|")]
            header = cells(line)
            i += 2
            body_rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                body_rows.append(cells(lines[i]))
                i += 1
            out.append("<table><thead><tr>" + "".join(f"<th>{inline_md(c)}</th>" for c in header) + "</tr></thead><tbody>")
            for row in body_rows:
                out.append("<tr>" + "".join(f"<td>{inline_md(c)}</td>" for c in row) + "</tr>")
            out.append("</tbody></table>")
            continue
        heading = re.match(r"^(#{1,4})\s+(.*)$", line)
        if heading:
            if in_list:
                out.append("</ul>")
                in_list = False
            level = len(heading.group(1))
            out.append(f"<h{level}>{html.escape(heading.group(2))}</h{level}>")
            i += 1
            continue
        if line.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline_md(line[2:])}</li>")
            i += 1
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append(f"<p>{inline_md(line)}</p>")
        i += 1
    if in_list:
        out.append("</ul>")
    body = "\n".join(out)
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<style>body{max-width:860px;margin:2rem auto;padding:0 1rem;"
        "font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;line-height:1.7;color:#1f2937}"
        "h1{font-size:1.7rem}h2{border-bottom:1px solid #e5e7eb;padding-bottom:.3rem}"
        "li{margin:.3rem 0}code{background:#f3f4f6;padding:.1rem .3rem;border-radius:4px}"
        "table{border-collapse:collapse;width:100%;margin:1rem 0;font-size:.92rem}"
        "th,td{border:1px solid #d1d5db;padding:.45rem .55rem;text-align:left;vertical-align:top}"
        "th{background:#f3f4f6}</style>"
        "</head><body>" + body + "</body></html>"
    )


def inline_md(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" rel="noopener">\1</a>',
        escaped,
    )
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
    content_text: str | None = None,
    subject_suffix: str = "",
) -> bool:
    """Send one existing Markdown report via enabled channels. Returns whether delivered."""
    if no_deliver:
        return False
    analysis = content_text if content_text is not None else path.read_text(encoding="utf-8")
    title = report_title(analysis, path.stem)
    subject = f"巨潮资讯动态简报 {path.stem[:10]}{subject_suffix}"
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


def _legacy_main() -> int:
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
                f"今日（{today_str}）巨潮资讯网未检索到关注公司的新增公告，暂无需要更新的动态。\n"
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

    market_snapshot = build_market_snapshot(config)
    if market_snapshot:
        print("market snapshot fetched")
    messages = build_prompt(company_sections, market_snapshot)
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, help="lookback days (default from config)")
    parser.add_argument("--force", action="store_true", help="ignore processed flag and analyze all fetched items")
    parser.add_argument(
        "--mode",
        choices=["auto", "full", "incremental"],
        default="auto",
        help="auto: incremental after a full baseline exists, otherwise full",
    )
    parser.add_argument("--no-email", action="store_true", help="do not send email even if enabled")
    parser.add_argument("--no-deliver", action="store_true", help="do not send email or webhook")
    parser.add_argument("--deliver-only", action="store_true", help="deliver full package first time, then today's report; analyze if missing")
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

    conn = store.connect()
    store.init_db(conn)
    state = load_state()
    today_str = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    today_report = REPORT_DIR / f"{today_str}.md"

    # First delivery sends the complete baseline report package. If a newer
    # incremental report already exists for today, append it to the same send.
    if args.deliver_only and not state.get("initial_delivered"):
        full_rel = store.latest_full_report(conn)
        full_path = (ROOT / full_rel) if full_rel else None
        if full_path and full_path.exists():
            content = full_path.read_text(encoding="utf-8")
            extra_dates: list[str] = []
            if today_report.exists() and today_report.resolve() != full_path.resolve():
                row_today = store.get_report_row(conn, today_str)
                if row_today is None or row_today.get("report_type") not in ("full", "no_update"):
                    content = (
                        content.rstrip()
                        + f"\n\n---\n\n# 最新增量更新（{today_str}）\n\n"
                        + today_report.read_text(encoding="utf-8")
                    )
                    extra_dates.append(today_str)
            try:
                delivered = deliver_report(
                    config,
                    full_path,
                    content_text=content,
                    subject_suffix="（完整版）",
                    no_email=args.no_email,
                    no_deliver=args.no_deliver,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"delivery failed: {exc}", file=sys.stderr)
                return 1
            if delivered:
                state["initial_delivered"] = True
                state["last_delivered"] = today_str if extra_dates else full_path.stem[:10]
                save_state(state)
                store.mark_report_delivered(conn, full_path.stem[:10])
                for d in extra_dates:
                    store.mark_report_delivered(conn, d)
            return 0
        print("no baseline full report found; continue with analysis")

    if args.deliver_only and today_report.exists():
        if state.get("last_delivered") == today_str and not args.force_deliver:
            print(f"{today_str} report already delivered; skip (use --force-deliver to resend)")
            return 0
        row_today = store.get_report_row(conn, today_str)
        suffix = "（完整版）" if row_today and row_today.get("report_type") == "full" else "（每日增量）"
        if row_today and row_today.get("report_type") == "no_update":
            suffix = ""
        try:
            delivered = deliver_report(
                config, today_report, no_email=args.no_email, no_deliver=args.no_deliver, subject_suffix=suffix
            )
        except Exception as exc:  # noqa: BLE001
            print(f"delivery failed: {exc}", file=sys.stderr)
            return 1
        if delivered:
            state["last_delivered"] = today_str
            state["initial_delivered"] = True
            save_state(state)
            store.mark_report_delivered(conn, today_str)
        return 0

    if args.deliver_only:
        print(f"no report for {today_str}; running incremental analysis first")

    mode = args.mode
    if mode == "auto":
        mode = "incremental" if store.latest_full_report(conn) else "full"

    days = args.days or config.get("lookback_days", 30)
    end = dt.datetime.now(TZ).date()
    start = end - dt.timedelta(days=days)
    max_per_item = config.get("max_text_chars_per_announcement", 7000)
    max_per_company = config.get("max_total_text_chars_per_company", 35000)
    codes = [c["code"] for c in config["companies"]]

    company_sections: list[tuple[dict, list[dict]]] = []
    selected_ids: list[str] = []
    for company in config["companies"]:
        raw_items = query_announcements(company, start.isoformat(), end.isoformat())
        items = dedupe([normalize(x) for x in raw_items])
        items.sort(key=lambda x: (x["date"], x["announcementId"]), reverse=True)
        store.upsert_announcements(conn, items, today_str)
        store.record_daily_stats(conn, today_str, company["code"], len(items))
        if args.force or mode == "full":
            selected = items
        else:
            selected = store.get_unprocessed(conn, company["code"])
        if not selected:
            print(f"{company['name']}: no new announcements in {start}~{end}")
            continue
        print(f"{company['name']}: {len(selected)} new/unprocessed announcements")
        budget = max_per_company
        enriched: list[dict] = []
        for item in selected:
            copy = dict(item)
            if budget > 0:
                text = get_text(item)
                if text:
                    store.save_text(conn, item["announcementId"], text)
                excerpt = clip_text(text, min(max_per_item, budget))
                copy["_excerpt"] = excerpt
                budget -= len(excerpt)
            enriched.append(copy)
            selected_ids.append(item["announcementId"])
        company_sections.append((company, enriched))

    if not company_sections:
        if args.dry_run:
            print("nothing new to analyze")
            return 0
        print("nothing new to analyze; preparing daily no-update notice")
        report_path = today_report
        if not report_path.exists():
            previous = sorted(REPORT_DIR.glob("*.md"), reverse=True)
            previous_hint = ""
            if previous:
                previous_hint = f"\n最近一份分析报告：`{previous[0].name}`。\n"
            body = (
                f"# 巨潮资讯每日增量更新（{today_str}）\n\n"
                f"今日（{today_str}）巨潮资讯网数据库未检索到关注公司的新增公告，暂无需要更新的动态。\n"
                f"{previous_hint}\n"
                "> 本简报基于公开公告，不构成投资建议。\n"
            )
            report_path.write_text(body, encoding="utf-8")
            print(f"report saved: {report_path}")
        store.record_report(conn, today_str, "no_update", f"reports/{today_str}.md", 0)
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
            state["initial_delivered"] = True
            save_state(state)
            store.mark_report_delivered(conn, today_str)
        return 0

    market_snapshot = build_market_snapshot(config)
    if market_snapshot:
        print("market snapshot fetched")
        store.save_market_snapshot(conn, market_snapshot)

    if mode == "full":
        messages = build_prompt(company_sections, market_snapshot)
        report_type = "full"
        subject_suffix = "（完整版）"
    else:
        context = store.latest_report_context(conn)
        db_summary = store.get_db_summary(conn, codes)
        messages = build_incremental_prompt(company_sections, market_snapshot, context, db_summary)
        report_type = "incremental"
        subject_suffix = "（每日增量）"

    if args.dry_run:
        total = sum(len(m["content"]) for m in messages)
        print(f"dry-run: prompt chars={total} (mode={report_type})")
        return 0

    analysis = call_llm(config, messages)
    if not analysis.startswith("#"):
        if report_type == "full":
            names = "、".join(c["name"] for c in config["companies"])
            analysis = f"# {names}投资研究与动态跟踪报告（{today_str}）\n\n{analysis}"
        else:
            analysis = f"# 巨潮资讯每日增量更新（{today_str}）\n\n{analysis}"
    report_path = today_report
    report_path.write_text(analysis + "\n", encoding="utf-8")
    rebuild_site(config)
    print(f"report saved: {report_path}")
    print(f"feed saved: {SITE_DIR / 'feed.xml'}")

    store.mark_processed(conn, selected_ids, today_str)
    store.record_report(conn, today_str, report_type, f"reports/{today_str}.md", len(selected_ids))
    updated_processed = set(state.get("processed", [])) | set(selected_ids)
    state["processed"] = sorted(updated_processed)
    state["last_run"] = dt.datetime.now(TZ).isoformat()
    save_state(state)

    try:
        delivered = deliver_report(
            config,
            report_path,
            no_email=args.no_email,
            no_deliver=args.no_deliver,
            subject_suffix=subject_suffix,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"delivery failed: {exc}", file=sys.stderr)
        print("report is saved; rerun with --deliver-only to retry delivery", file=sys.stderr)
        return 1
    if delivered:
        state["last_delivered"] = today_str
        state["initial_delivered"] = True
        save_state(state)
        store.mark_report_delivered(conn, today_str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
