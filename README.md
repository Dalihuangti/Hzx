# 巨潮资讯 A 股动态简报（云端自动化版）

抓取巨潮资讯网（cninfo.com.cn）公开公告，针对 **大金重工（002487）**、**燕东微（688172）** 与 **均胜电子（600699）** 近期动态生成分析，自动通过邮件或 Webhook 推送，并生成可订阅的 RSS/Atom 源。

**完全云端运行**：不需要保持本机或 DSH 客户端开启，也不创建本机定时任务；由 GitHub Actions 定时执行分析、投递和发布静态订阅源。整个项目仍然自包含在单个文件夹中，本地也保留了便携运行环境用于手动测试。

## 目录

```text
cninfo-brief/
├─ run.cmd / run.sh              本地手动运行入口
├─ run_brief.py                  主流程：抓取 → 提取文本 → AI 分析 → 报告/HTML/RSS → 邮件/Webhook
├─ fetch_cninfo.py               巨潮资讯公告查询（公开接口，无需 Key）
├─ market_data.py                东方财富公开行情/板块数据（可选，失败不阻塞）
├─ store.py                      SQLite 数据库：公告库、行情快照、报告和每日更新统计
├─ download_text.py              下载公告 PDF 并用内置 pypdf 提取文本
├─ config.json                   公司、回溯天数、模型、邮件与 Webhook 配置
├─ .env.example                  本地测试用的环境变量模板
├─ .gitignore                    忽略 .env、PDF/文本缓存和本地运行时
├─ vendor/pypdf/                 内置 pypdf（云端的 Ubuntu Python 直接可用）
├─ runtime/python/               Windows x64 便携 Python（仅本地手动测试用，不提交 git）
├─ .github/workflows/
│  ├─ brief-analyze.yml          北京时间 00:30 自动抓取+AI 分析，提交报告和 feed
│  ├─ brief-deliver.yml          北京时间 08:00 自动投递（缺当天报告会先补分析）
│  └─ pages.yml                  把 site/ 发布到 GitHub Pages（RSS 订阅源）
├─ data/                         公告 JSON、PDF、提取文本、增量状态 state.json
│  └─ cninfo_brief.db            持久化 SQLite 数据库（随仓库提交）
├─ reports/                      Markdown 简报（当前含 2026-12-17 完整研究跟踪报告）
└─ site/                         生成的 HTML 与 Atom/RSS 订阅源 feed.xml
```

## 云端部署步骤（GitHub Actions）

### 1. 创建并推送仓库

在 GitHub 新建一个空仓库（建议公开仓库，GitHub Pages 和 Actions 免费额度更方便），然后在本文件夹执行：

```bash
git init -b main
git add -A
git commit -m "init cninfo brief cloud workflow"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

### 2. 开启 Actions 写权限

在仓库页面打开 **Settings → Actions → General → Workflow permissions**，选择 **Read and write permissions** 并保存。否则工作流无法把生成的报告和 `site/feed.xml` 提交回仓库。

### 3. 配置仓库 Secrets

在 **Settings → Secrets and variables → Actions → New repository secret** 添加：

模型（必需）：

| Secret | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek 或 OpenAI 兼容接口的 API Key（接口地址/模型在 `config.json` 的 `llm` 中配置） |

邮件投递（可选，二选一或都配）：

| Secret | 说明 |
|---|---|
| `SMTP_HOST` | SMTP 服务器，如 `smtp.qq.com` |
| `SMTP_PORT` | `465` 用 SSL，`587` 用 STARTTLS |
| `SMTP_USER` | 发件账号 |
| `SMTP_PASS` | 密码或授权码 |
| `MAIL_FROM` | 发件地址（一般同 SMTP_USER） |
| `MAIL_TO` | 收件地址，多个用英文逗号分隔 |

Webhook 推送（可选）：

| Secret | 说明 |
|---|---|
| `WEBHOOK_URL` | 飞书/钉钉/企业微信机器人地址或自建接口地址 |

`config.json` 中邮件和 Webhook 默认都已开启；未配置对应 Secrets 的渠道会自动跳过，不会导致任务失败。只需要添加你实际使用的渠道 Secrets 即可。如需使用 Webhook，按机器人类型把 `config.json` 的 `webhook.format` 改为 `generic`（发送 `{title, text}`）、`feishu`、`dingtalk` 或 `wecom` 并提交。如需临时关闭某渠道，把对应 `enabled` 改为 `false`。

### 4. 开启 GitHub Pages（用于 RSS/Atom 订阅）

在 **Settings → Pages → Build and deployment** 把 **Source** 设为 **GitHub Actions**。首次推送后 `pages.yml` 会自动发布 `site/`，订阅地址为：

```text
https://<你的用户名>.github.io/<仓库名>/feed.xml
```

把该地址填到 `config.json` 的 `rss.link` 并提交（当前为占位地址），以便 feed 内链接正确。

### 5. 手动触发一次验证

打开仓库 **Actions** 页面，分别运行：

1. `CNINFO Brief - Deliver (08:00 Asia/Shanghai)` 或 `CNINFO Brief - Analyze (00:30 Asia/Shanghai)` 的 **Run workflow** 测试；
2. 确认报告和 `feed.xml` 已更新、邮件/Webhook 已收到。

## 首次完整版与后续每日增量

- **首次投递**：发送完整版研究跟踪报告（当前为 `reports/2026-12-17.md`），并标记 `initial_delivered`；如果当天已有增量报告，会合并到同一次完整版投递中。
- **后续每日投递**：只读取数据库中尚未分析的新增公告，生成约 600—1200 字的简短增量更新报告，只分析新增内容及其对原有判断的影响，不重复完整历史。
- **数据库**：`data/cninfo_brief.db` 保存公告元数据、提取文本（压缩）、东方财富行情快照、报告记录和每日统计；每次运行会更新数据库并随仓库提交。没有新增公告时生成简短的“今日无新增”通知。

## 自动运行时间

GitHub Actions 使用 UTC，已按北京时间换算：

| 工作流 | Cron（UTC） | 北京时间 | 作用 |
|---|---|---|---|
| `brief-analyze.yml` | `30 16 * * *` | 每天 00:30 | 抓取并写入数据库、对新增内容做简短 AI 增量分析、生成报告与 feed，不投递 |
| `brief-deliver.yml` | `0 0 * * *` | 每天 08:00 | 首次投递完整版；之后投递当天增量报告，没有当天报告时先补做增量分析 |
| `pages.yml` | 推送 `site/**` 时触发 | 自动 | 把 `site/` 发布为 GitHub Pages |

说明：

- GitHub Actions 的定时触发可能有几分钟延迟；对分钟级严格性要求高时，可改用云服务器 cron。
- 公开仓库若长期无仓库活动，GitHub 可能暂停 scheduled workflow；发生提交/推送即可恢复。
- 全程不需要本机开机或 DSH 客户端运行，定时工作流使用 GitHub 的 `ubuntu-latest` 运行器和系统 Python 3.12；`pypdf` 已在 `vendor/` 内，无需额外 pip 安装。

## 本地手动测试（可选）

本地运行仅用于调试，不注册任何本机任务。Windows 直接运行 `run.cmd`：

```bat
run.cmd --render-only
run.cmd --days 30 --dry-run
run.cmd --deliver-only
```

本地测试时可以把 `.env.example` 复制为 `.env` 填入 Key/邮箱配置；`.env` 不会被提交到 git。Linux/macOS 使用系统 Python 3.11+ 执行 `sh run.sh`。

## 输出说明

- 分析采用机构研究底稿框架：财务与经营、业务与行业、公司治理与股本、估值与风险四个维度；大金重工按“合同→交付→毛利→回款”核对，燕东微按“产线投产→利用率→毛利率→现金流”核对，均胜电子按“订单→量产→毛利率→现金流”核对，并加入市场相对表现和跟踪表。
- 数据来自巨潮资讯网公开公告，不保证实时；PDF 解析可能因版式产生误差。
- 输出为基于公开信息的初步分析，不构成投资建议。
