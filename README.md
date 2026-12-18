# JanitorAI 角色卡片采集脚本

一个无浏览器的低频采集脚本：通过 `curl_cffi` 模拟 Chrome 的 TLS/HTTP2 指纹，携带从本地 Chrome 导出的登录 Cookie，抓取 JanitorAI 角色卡片的列表、完整设定、评论元数据和头像，落盘到 SQLite 和本地目录。支持断点续传。

> 设计背景与选型说明见 [desc.md](desc.md)。

## 功能概览

分三个阶段顺序执行：

1. **阶段一 · 列表采集**：翻 `sort=popular` 分页，把角色 ID 和列表摘要入库（主键去重，状态 `pending`）。
2. **阶段二 · 详情采集**：从 `pending` 队列逐个请求角色定义（`detail`）和评论（`meta`）。
   - 未公开设定的角色（`detail.showdefinition=false`）标记 `skip`，不保存定义；
   - 两个请求都成功才写入并标 `done`；
   - 403 立即中止（等待更新凭证），429 冷却后继续，其他错误保持 `pending` 下次重试。
3. **阶段三 · 头像下载**：对 `done` 的角色，从 CDN 下载头像到 `avatars/`，已存在则跳过。

## 环境准备

需要 **Python >= 3.10**（最新 `curl_cffi` 的要求；macOS 自带的 `/usr/bin/python3` 一般是 3.9，不够用）。本机已有 Python 3.11，可用它建虚拟环境：

```bash
cd /Users/yonghengguo/work/own/card_scraper
python3.11 -m venv .venv
source .venv/bin/activate
pip install curl_cffi
```

唯一依赖是 `curl_cffi`。

## 配置 `.env`

所有配置都在 `.env` 中（脚本自带解析器，无需 `python-dotenv`；同名系统环境变量优先于 `.env`）。

### 凭证与网络

| 变量 | 说明 |
|---|---|
| `COOKIE_STR` | 本地 Chrome 登录 JanitorAI 并过掉 Cloudflare 后导出的**完整** Cookie，必须包含 `cf_clearance` 和 `sb-*-auth-token.*` 会话分片 |
| `USER_AGENT` | 与导出 Cookie 的浏览器完全一致的 User-Agent（F12 → Network → 任意请求 → Request Headers 复制） |
| `PROXY_URL` | 代理地址，格式 `http://127.0.0.1:7897`（当前本机 Clash）；直连留空。**出口 IP 必须与导出 Cookie 时一致**，否则 403 |
| `IMPERSONATE` | `curl_cffi` 指纹伪装版本，当前 `chrome154`（`curl_cffi` 支持的最高 Chrome 指纹；本机 Chrome 159 没有对应项，取最接近的） |

> 会话令牌提取：解密 `COOKIE_STR` 里的 `sb-*-auth-token.0/1` 分片即可得到 Supabase `access_token`，脚本自动解析并附加 `Authorization: Bearer <token>`。该接口**没有这个头时详情不返回设定**（`personality` 等字段为 `null`）。令牌会过期，启动日志会提示，过期后需要重新导出 Cookie。也可用环境变量 `AUTH_TOKEN` 手动覆盖。

> **网络一致性的重要提示**：提取 Cookie 的那台浏览器的网络环境，和运行本脚本的网络环境**最好是同一个网络**——即相同的出口 IP（同一个代理/同一个 Clash 节点、或都直连）、一致的 `USER_AGENT`。Cloudflare 的 `cf_clearance` 与生成时的出口 IP 和 UA 绑定，换了网络或节点通常立刻 403；反过来，在本地浏览器导出 Cookie 后，脚本也应留在同一网络环境运行（不要换了 Wi-Fi/VPN/节点再跑）。部署到服务器时，要么给浏览器和服务器配置相同的代理出口，要么在服务器所在网络重新登录导出 Cookie。

### 接口地址

| 变量 | 默认值 / 说明 |
|---|---|
| `LIST_URL` | `https://janitorai.com/hampter/characters?page={page}&language=en&sort=popular&mode=all&count_mode=bounded&include_top_custom_tags=false` |
| `LIST_REFERER` | `https://janitorai.com/` |
| `DETAIL_URL` | `https://janitorai.com/hampter/characters/{char_id}`（角色定义信息，12KB 左右） |
| `DETAIL_REFERER` | `https://janitorai.com/characters/{char_id}` |
| `META_URL` | `https://janitorai.com/hampter/reviews/{char_id}?page=1&size=20&sortBy=likes`（评论列表，返回 JSON 数组） |
| `META_REFERER` | `https://janitorai.com/characters/{char_id}` |
| `AVATAR_URL` | `https://ella.janitorai.com/bot-avatars/{avatar}`（角色卡头像 CDN，注意不是 `/avatars/`，那是用户头像） |
| `AVATAR_DIR` | `avatars`（相对脚本目录；绝对路径也可） |

### 运行参数

| 变量 | 默认值 | 说明 |
|---|---|---|
| `MAX_PAGES` | `10` | 列表最大翻页数；想抓更多就调大 |
| `DB_PATH` | `janitor_cards.db` | SQLite 路径，相对路径按脚本目录解析 |
| `LOG_LEVEL` | `INFO` | `DEBUG` 会打印每次随机休眠秒数 |
| `LIST_SLEEP_MIN/MAX` | `4.0 / 9.0` | 列表每页随机间隔（秒） |
| `LIST_BATCH_SIZE` | `15` | 每翻多少页触发一次 2~4 分钟长休（默认 10 页不触发） |
| `DETAIL_SLEEP_MIN/MAX` | `8.0 / 18.0` | 每条角色随机间隔（秒） |
| `DETAIL_BATCH_SIZE` | `25` | 每处理多少条触发一次 2~4 分钟长休 |
| `RATE_LIMIT_SLEEP` | `360` | 遇到 429 的冷却秒数 |
| `ERROR_SLEEP` | `30` | 网络异常后的等待秒数 |
| `AVATAR_SLEEP_MIN/MAX` | `1.0 / 2.5` | 头像下载间隔（秒） |
| `AVATAR_RETRIES` | `2` | 头像下载重试次数 |

## 运行

### 正式运行

```bash
cd /Users/yonghengguo/work/own/card_scraper
source .venv/bin/activate
python scraper.py
```

耗时较长（默认限速每条 8~18 秒 + 批次长休），建议放 `tmux` 或后台运行。中断后重新执行会从 `pending` 队列继续，已存在的头像不会重下。

### 冒烟测试（小规模验证）

利用系统环境变量覆盖 `.env`，只抓 1 页并写入临时库：

```bash
MAX_PAGES=1 DB_PATH=/tmp/janitor_test.db DETAIL_SLEEP_MIN=2 DETAIL_SLEEP_MAX=3 \
  .venv/bin/python scraper.py
```

只测试头像阶段（针对已有库）：

```bash
DB_PATH=/tmp/janitor_test.db AVATAR_DIR=/tmp/janitor_test_avatars \
  .venv/bin/python -c "import scraper; scraper.stage_3_download_avatars(); scraper.conn.close()"
```

### 查看日志

日志输出到标准输出，格式 `时间 [级别] 内容`，包括：

- 启动配置概览（Cookie 只打长度，不泄露内容）
- 每个请求的 URL、状态码、耗时
- 非 200 / JSON 解析失败时的响应片段（前 300 字符）
- 列表响应顶层字段与首条字段
- 过滤、成功、skip、失败计数汇总

## 输出

### SQLite 数据库

默认路径 `janitor_cards.db`，表结构：

```sql
CREATE TABLE characters (
    char_id TEXT PRIMARY KEY,   -- 角色 UUID
    list_summary TEXT,          -- 列表接口返回的摘要 JSON
    detail_json TEXT,           -- 详情接口完整响应 JSON
    meta_json TEXT,             -- 评论数组 JSON（最多 20 条）
    status TEXT,                -- pending / done / skip
    updated_at INTEGER          -- Unix 时间戳
);
```

- `status = done`：成功采集，`detail_json` 含 `name`、`description`、`personality`、`first_message`、`scenario`、`example_dialogs`、`avatar`、`tags`、`stats`、`creator_name`、`token_counts` 等。
- `status = skip`：未公开设定（`detail.showdefinition = false`）或响应格式异常。

常用查询：

```bash
sqlite3 janitor_cards.db "select status, count(*) from characters group by status;"
sqlite3 janitor_cards.db "select char_id, json_extract(detail_json,'$.name'), json_extract(detail_json,'$.stats.chat') from characters where status='done' limit 10;"
sqlite3 janitor_cards.db "select detail_json from characters where char_id='<id>';" | python3 -m json.tool
```

### 头像文件

存放在 `AVATAR_DIR`（默认 `avatars/`），文件名为 `detail_json.avatar`。注意部分 `.jpg` 文件的实际内容是 WebP（CDN 原始返回），不影响浏览和使用。

### 导出示例

仓库里的 `smoke_test_export.json` 是一次冒烟测试的导出示例（22 条角色，每条包含 `detail` 与 `meta_reviews`），可直接打开查看数据结构。

## 注意事项与排障

- **403 拦截**：核心原则是"提取 Cookie 的浏览器网络"与"脚本运行网络"保持一致。按顺序检查 ① 脚本的出口网络（`PROXY_URL` / Clash 节点）是否与导出 Cookie 时浏览器所在网络一致（同一出口 IP）；② `USER_AGENT` 是否与导出 Cookie 的浏览器一致；③ Cookie / 令牌是否过期（重新从浏览器复制）。切换 Wi-Fi、VPN、代理节点通常都会导致 403。
- **普通 `curl` 直接探接口返回 403 是正常的**：Cloudflare 会拦无 Cookie 请求，不代表地址错误；以脚本日志为准。
- **详情设定为空**：确认启动日志里有 `Authorization: Bearer 已从 Cookie 会话中提取`；没有说明 Cookie 缺少 `sb-*-auth-token.*` 分片或格式不对。
- **列表 `showdefinition` 不可靠**：实测列表接口该字段恒为 `false`，所以未公开设定过滤放在第二阶段依据详情响应判断，不要改回第一阶段过滤。
- **想抓更多数据**：调大 `MAX_PAGES` 重跑即可。`sort=popular` 列表顺序会变化，脚本从第 1 页重翻、靠主键去重，属于预期设计。
- **未公开设定角色**：`skip` 记录仍在数据库，不会被重复请求（因为不是 `pending`）。
- **Cookie 安全**：`.env`、`*.db`、`avatars/` 均已在 `.gitignore` 中，不要提交或泄露 Cookie。

## 文件说明

| 文件 | 说明 |
|---|---|
| `scraper.py` | 主脚本（配置加载、三阶段采集、日志） |
| `.env` | 运行配置（含 Cookie，不要提交） |
| `.env.example` | 配置模板，不含真实 Cookie，可复制为 `.env` 后填写 |
| `desc.md` | 原始技术方案设计文档 |
| `README.md` | 本文档 |
| `CLAUDE.md` | 给 Claude Code 的开发说明 |
| `janitor_cards.db` | 正式数据库（运行后生成） |
| `avatars/` | 头像目录（运行后生成） |
| `smoke_test_export.json` | 冒烟测试数据导出示例 |
