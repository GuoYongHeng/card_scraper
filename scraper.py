import base64
import json
import logging
import os
import random
import re
import sqlite3
import time
import urllib.parse
from curl_cffi import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path: str):
    """读取 .env 并写入 os.environ（已存在的环境变量优先，不覆盖）"""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


load_dotenv(os.path.join(BASE_DIR, ".env"))

# ================= 0. 日志 =================
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("scraper")

# ================= 1. 凭证与代理配置（见 .env，需与本地拿 Cookie 环境一致） =================
COOKIE_STR = os.environ.get("COOKIE_STR", "")
USER_AGENT = os.environ.get("USER_AGENT", "")
PROXY_URL = os.environ.get("PROXY_URL", "")
IMPERSONATE = os.environ.get("IMPERSONATE", "chrome131")

LIST_URL = os.environ.get("LIST_URL", "")
LIST_REFERER = os.environ.get("LIST_REFERER", "")
DETAIL_URL = os.environ.get("DETAIL_URL", "")
DETAIL_REFERER = os.environ.get("DETAIL_REFERER", "")
META_URL = os.environ.get("META_URL", "")
META_REFERER = os.environ.get("META_REFERER", "")
AVATAR_URL = os.environ.get("AVATAR_URL", "https://ella.janitorai.com/bot-avatars/{avatar}")
AVATAR_DIR = os.environ.get("AVATAR_DIR", "avatars")
if not os.path.isabs(AVATAR_DIR):
    AVATAR_DIR = os.path.join(BASE_DIR, AVATAR_DIR)

MAX_PAGES = int(os.environ.get("MAX_PAGES", "10"))
DB_PATH = os.environ.get("DB_PATH", "janitor_cards.db")
if not os.path.isabs(DB_PATH):
    DB_PATH = os.path.join(BASE_DIR, DB_PATH)

LIST_SLEEP_MIN = float(os.environ.get("LIST_SLEEP_MIN", "4.0"))
LIST_SLEEP_MAX = float(os.environ.get("LIST_SLEEP_MAX", "9.0"))
LIST_BATCH_SIZE = int(os.environ.get("LIST_BATCH_SIZE", "15"))
DETAIL_SLEEP_MIN = float(os.environ.get("DETAIL_SLEEP_MIN", "8.0"))
DETAIL_SLEEP_MAX = float(os.environ.get("DETAIL_SLEEP_MAX", "18.0"))
DETAIL_BATCH_SIZE = int(os.environ.get("DETAIL_BATCH_SIZE", "25"))
RATE_LIMIT_SLEEP = int(os.environ.get("RATE_LIMIT_SLEEP", "360"))
ERROR_SLEEP = int(os.environ.get("ERROR_SLEEP", "30"))

AVATAR_SLEEP_MIN = float(os.environ.get("AVATAR_SLEEP_MIN", "1.0"))
AVATAR_SLEEP_MAX = float(os.environ.get("AVATAR_SLEEP_MAX", "2.5"))
AVATAR_RETRIES = int(os.environ.get("AVATAR_RETRIES", "2"))

def extract_auth_token(cookie_str: str):
    """从 Supabase 的 sb-*-auth-token cookie（可能分片）中解出 access_token 与过期时间"""
    cookies = {}
    for part in cookie_str.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        cookies[k.strip()] = urllib.parse.unquote(v.strip())
    chunks = [
        (int(m.group(1)), v)
        for k, v in cookies.items()
        for m in [re.fullmatch(r"sb-.+-auth-token\.(\d+)", k)]
        if m
    ]
    if chunks:
        raw = "".join(v for _, v in sorted(chunks))
    else:
        raw = next((v for k, v in cookies.items() if re.fullmatch(r"sb-.+-auth-token", k)), "")
    if not raw:
        return "", None
    if raw.startswith("base64-"):
        raw = raw[len("base64-"):]
    try:
        padded = raw.replace("-", "+").replace("_", "/")
        padded += "=" * (-len(padded) % 4)
        obj = json.loads(base64.b64decode(padded).decode("utf-8"))
        return obj.get("access_token", ""), obj.get("expires_at")
    except Exception as e:
        logger.warning("解析 Cookie 中的 Supabase 会话失败: %s", e)
        return "", None


AUTH_TOKEN, AUTH_EXPIRES_AT = extract_auth_token(COOKIE_STR)
if not AUTH_TOKEN:
    AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "")


def log_startup_config():
    """启动时打印关键配置（不打印完整 Cookie / Token）"""
    cookie_state = "未填写" if (not COOKIE_STR or "粘贴" in COOKIE_STR) else f"已填写(长度 {len(COOKIE_STR)})"
    logger.info("=== 配置概览 ===")
    logger.info("Cookie: %s | Impersonate: %s | Proxy: %s", cookie_state, IMPERSONATE, PROXY_URL or "无")
    if AUTH_TOKEN:
        expired = bool(AUTH_EXPIRES_AT and AUTH_EXPIRES_AT < time.time())
        logger.info("Authorization: Bearer 已从 Cookie 会话中提取%s", "（已过期，请重新导出 Cookie）" if expired else "")
    else:
        logger.warning("未从 Cookie 中提取到会话 Token，详情接口可能不返回完整设定")
    logger.info("List URL: %s | Referer: %s", LIST_URL, LIST_REFERER)
    logger.info("Detail URL: %s | Referer: %s", DETAIL_URL, DETAIL_REFERER)
    logger.info("Meta URL: %s | Referer: %s", META_URL, META_REFERER)
    logger.info("Avatar URL: %s | 目录: %s", AVATAR_URL, AVATAR_DIR)
    logger.info("DB: %s | MAX_PAGES: %d | 日志级别: %s", DB_PATH, MAX_PAGES, LOG_LEVEL)
    if cookie_state == "未填写":
        logger.warning("COOKIE_STR 仍为占位符，请求大概率会被 Cloudflare 拦截(403)")


session = requests.Session(impersonate=IMPERSONATE)
session.headers.update({
    "User-Agent": USER_AGENT,
    "Cookie": COOKIE_STR,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
})
if AUTH_TOKEN:
    session.headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
if PROXY_URL:
    session.proxies = {"http": PROXY_URL, "https": PROXY_URL}

# ================= 2. SQLite 持久化队列初始化 =================
conn = sqlite3.connect(DB_PATH)
cursor = conn.cursor()
cursor.execute("""
    CREATE TABLE IF NOT EXISTS characters (
        char_id TEXT PRIMARY KEY,
        list_summary TEXT,
        detail_json TEXT,
        meta_json TEXT,
        status TEXT DEFAULT 'pending',
        updated_at INTEGER
    )
""")
# 兼容旧库：缺少 meta_json 列时自动补上
if "meta_json" not in [row[1] for row in cursor.execute("PRAGMA table_info(characters)")]:
    cursor.execute("ALTER TABLE characters ADD COLUMN meta_json TEXT")
conn.commit()


def human_sleep(step_count: int, min_sec: float, max_sec: float, batch_size: int = 25):
    """拟人化随机延迟 + 批次长休眠"""
    if step_count > 0 and step_count % batch_size == 0:
        long_rest = random.uniform(120, 240)
        logger.info("[拟人休眠] 已连续处理 %d 次，模拟离开休息 %.1f 秒...", step_count, long_rest)
        time.sleep(long_rest)
    else:
        wait = random.uniform(min_sec, max_sec)
        logger.debug("随机休眠 %.1f 秒", wait)
        time.sleep(wait)


def request_get(part: str, url: str, referer: str):
    """统一发请求并记录 URL / 状态码 / 耗时"""
    start = time.time()
    try:
        resp = session.get(url, headers={"Referer": referer}, timeout=15)
    except Exception as e:
        logger.error("[%s] 请求异常 %.2fs: %s | URL: %s", part, time.time() - start, e, url)
        raise
    logger.info("[%s] GET %s -> %s (%.2fs)", part, url, resp.status_code, time.time() - start)
    return resp


def body_snippet(resp, limit: int = 300) -> str:
    try:
        text = " ".join(resp.text.split())
    except Exception:
        return "<无法读取响应体>"
    return text[:limit] + ("..." if len(text) > limit else "")


def parse_json(part: str, resp):
    try:
        return resp.json()
    except Exception as e:
        logger.error("[%s] JSON 解析失败: %s | 响应片段: %s", part, e, body_snippet(resp))
        return None


# ================= 3. 第一阶段：慢速收集列表 ID =================
def stage_1_collect_ids(max_pages: int = 20):
    logger.info("=== 开始第一阶段：列表 ID 收集（最多 %d 页） ===", max_pages)
    for page in range(1, max_pages + 1):
        list_url = LIST_URL.format(page=page)
        try:
            resp = request_get("list", list_url, LIST_REFERER)
        except Exception:
            logger.error("[列表第 %d 页] 请求失败，终止第一阶段。", page)
            return False

        if resp.status_code in (403, 429):
            logger.error("[第一阶段中断] 状态码 %s，响应片段: %s", resp.status_code, body_snippet(resp))
            return False
        if resp.status_code != 200:
            logger.error("[第一阶段中断] 异常状态码 %s，响应片段: %s", resp.status_code, body_snippet(resp))
            return False

        data = parse_json("list", resp)
        if not isinstance(data, dict):
            logger.error("[列表第 %d 页] 响应不是 JSON 对象，终止第一阶段。", page)
            return False

        items = data.get("data", [])
        if not isinstance(items, list):
            logger.error("[列表第 %d 页] 响应中 data 字段不是数组，顶层字段: %s", page, list(data.keys()))
            return False
        if not items:
            logger.info("[第一阶段完成] 列表第 %d 页已无更多数据，顶层字段: %s", page, list(data.keys()))
            break

        if page == 1:
            logger.info("[列表第 1 页] 响应顶层字段: %s", list(data.keys()))
            logger.info("[列表第 1 页] 首条字段: %s", list(items[0].keys()) if isinstance(items[0], dict) else type(items[0]))

        new_count = 0
        duplicate_count = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            char_id = item.get("id")
            if not char_id:
                continue
            # 注意：列表接口的 showdefinition 字段不可靠（实测恒为 False），不在此过滤；
            # 未公开设定的角色在第二阶段拿到 detail 后再按 detail.showdefinition 过滤。
            cursor.execute(
                """
                INSERT OR IGNORE INTO characters (char_id, list_summary, status, updated_at)
                VALUES (?, ?, 'pending', ?)
                """,
                (char_id, json.dumps(item, ensure_ascii=False), int(time.time())),
            )
            if cursor.rowcount > 0:
                new_count += 1
            else:
                duplicate_count += 1

        conn.commit()
        logger.info(
            "[列表第 %d 页] 获取 %d 条，新增入库 %d 条，已存在 %d 条",
            page, len(items), new_count, duplicate_count,
        )
        human_sleep(page, min_sec=LIST_SLEEP_MIN, max_sec=LIST_SLEEP_MAX, batch_size=LIST_BATCH_SIZE)
    return True


# ================= 4. 第二阶段：低频拟人拉取详情 =================
def stage_2_fetch_details():
    logger.info("=== 开始第二阶段：详情页慢速采集 ===")
    cursor.execute("SELECT char_id FROM characters WHERE status = 'pending'")
    pending_ids = [row[0] for row in cursor.fetchall()]
    logger.info("当前待采集详情队列剩余: %d 条", len(pending_ids))
    if not pending_ids:
        return

    done_count = 0
    skip_count = 0
    failed_count = 0

    for idx, char_id in enumerate(pending_ids, start=1):
        payloads = {}
        skip = False
        for part, url, referer in (
            ("detail", DETAIL_URL.format(char_id=char_id), DETAIL_REFERER.format(char_id=char_id)),
            ("meta", META_URL.format(char_id=char_id), META_REFERER.format(char_id=char_id)),
        ):
            try:
                resp = request_get(part, url, referer)
            except Exception:
                logger.info("[%d/%d] [%s] 休眠 %d 秒后继续", idx, len(pending_ids), part, ERROR_SLEEP)
                time.sleep(ERROR_SLEEP)
                skip = True
                failed_count += 1
                break

            if resp.status_code == 403:
                logger.error(
                    "[%d/%d] [%s] 触发 403（Cookie 过期或 IP 校验失败），安全退出等待更新凭证。响应片段: %s",
                    idx, len(pending_ids), part, body_snippet(resp),
                )
                logger.info("=== 第二阶段中止：成功 %d 条，skip %d 条，失败/待重试 %d 条 ===", done_count, skip_count, failed_count)
                return

            if resp.status_code == 429:
                logger.warning(
                    "[%d/%d] [%s] 触发 429 速率限制，冷却 %d 秒... 响应片段: %s",
                    idx, len(pending_ids), part, RATE_LIMIT_SLEEP, body_snippet(resp),
                )
                time.sleep(RATE_LIMIT_SLEEP)
                skip = True
                failed_count += 1
                break

            if resp.status_code != 200:
                logger.warning(
                    "[%d/%d] [%s] 异常状态码 %s，跳过 %s | 响应片段: %s",
                    idx, len(pending_ids), part, resp.status_code, char_id, body_snippet(resp),
                )
                skip = True
                failed_count += 1
                break

            data = parse_json(part, resp)
            if data is None or (part == "detail" and (not isinstance(data, dict) or "id" not in data)):
                logger.warning(
                    "[%d/%d] [%s] 响应内容不符合预期，标记 skip: %s | 顶层字段: %s | 响应片段: %s",
                    idx, len(pending_ids), part, char_id,
                    list(data.keys()) if isinstance(data, dict) else type(data).__name__,
                    body_snippet(resp),
                )
                cursor.execute("UPDATE characters SET status = 'skip' WHERE char_id = ?", (char_id,))
                conn.commit()
                skip_count += 1
                skip = True
                break

            # 过滤不公开设定的角色（以 detail 接口的 showdefinition 为准）
            if part == "detail" and data.get("showdefinition") is False:
                logger.info(
                    "[%d/%d] [过滤] 未公开设定，跳过: %s | personality 长度=%d",
                    idx, len(pending_ids), char_id, len(data.get("personality") or ""),
                )
                cursor.execute("UPDATE characters SET status = 'skip' WHERE char_id = ?", (char_id,))
                conn.commit()
                skip_count += 1
                skip = True
                break

            payloads[part] = data

        if not skip:
            cursor.execute(
                """
                UPDATE characters
                SET detail_json = ?, meta_json = ?, status = 'done', updated_at = ?
                WHERE char_id = ?
                """,
                (
                    json.dumps(payloads["detail"], ensure_ascii=False),
                    json.dumps(payloads["meta"], ensure_ascii=False),
                    int(time.time()),
                    char_id,
                ),
            )
            conn.commit()
            done_count += 1
            logger.info("[%d/%d] 详情落盘成功: %s", idx, len(pending_ids), char_id)

        human_sleep(idx, min_sec=DETAIL_SLEEP_MIN, max_sec=DETAIL_SLEEP_MAX, batch_size=DETAIL_BATCH_SIZE)

    logger.info(
        "=== 第二阶段结束：成功 %d 条，skip %d 条，失败/待重试 %d 条 ===",
        done_count, skip_count, failed_count,
    )


# ================= 5. 第三阶段：低频下载角色头像 =================
def stage_3_download_avatars():
    logger.info("=== 开始第三阶段：头像下载 ===")
    os.makedirs(AVATAR_DIR, exist_ok=True)
    cursor.execute("SELECT char_id, detail_json FROM characters WHERE status = 'done' AND detail_json IS NOT NULL")
    rows = cursor.fetchall()
    total = len(rows)
    logger.info("待检查头像的角色: %d 条，保存目录: %s", total, AVATAR_DIR)
    if total == 0:
        return

    # 与接口请求分离：CDN 单独一个 session，不带 Cookie / Authorization
    cdn_session = requests.Session(impersonate=IMPERSONATE)
    cdn_session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    })
    if PROXY_URL:
        cdn_session.proxies = {"http": PROXY_URL, "https": PROXY_URL}

    downloaded = 0
    skipped = 0
    failed = 0

    for idx, (char_id, detail_json) in enumerate(rows, start=1):
        try:
            detail = json.loads(detail_json)
        except Exception as e:
            logger.warning("[%d/%d] detail_json 解析失败，跳过 %s: %s", idx, total, char_id, e)
            skipped += 1
            continue

        avatar = (detail or {}).get("avatar")
        if not avatar:
            logger.warning("[%d/%d] 无 avatar 字段，跳过: %s", idx, total, char_id)
            skipped += 1
            continue

        filename = os.path.basename(avatar)
        dest = os.path.join(AVATAR_DIR, filename)
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            skipped += 1
            logger.debug("[%d/%d] 已存在，跳过: %s", idx, total, filename)
            continue

        url = AVATAR_URL.format(avatar=avatar)
        ok = False
        for attempt in range(1, AVATAR_RETRIES + 1):
            start = time.time()
            try:
                resp = cdn_session.get(url, timeout=20)
            except Exception as e:
                logger.warning(
                    "[%d/%d] 头像请求异常(第 %d/%d 次) %.2fs: %s | URL: %s",
                    idx, total, attempt, AVATAR_RETRIES, time.time() - start, e, url,
                )
                time.sleep(ERROR_SLEEP)
                continue

            if resp.status_code == 200 and resp.content:
                tmp = dest + ".part"
                with open(tmp, "wb") as f:
                    f.write(resp.content)
                os.replace(tmp, dest)
                downloaded += 1
                ok = True
                logger.info(
                    "[%d/%d] 头像下载成功: %s -> %s (%d bytes, %.2fs)",
                    idx, total, char_id, filename, len(resp.content), time.time() - start,
                )
                break

            if resp.status_code == 404:
                logger.warning("[%d/%d] 头像 404，跳过: %s | URL: %s", idx, total, char_id, url)
                skipped += 1
                ok = True  # 无需重试
                break

            if resp.status_code == 429:
                logger.warning("[%d/%d] 头像 429 限流，冷却 %d 秒...", idx, total, RATE_LIMIT_SLEEP)
                time.sleep(RATE_LIMIT_SLEEP)
                continue

            logger.warning(
                "[%d/%d] 头像异常状态码 %s(第 %d/%d 次) | URL: %s",
                idx, total, resp.status_code, attempt, AVATAR_RETRIES, url,
            )
            time.sleep(ERROR_SLEEP)

        if not ok:
            failed += 1
            logger.warning("[%d/%d] 头像下载失败: %s | URL: %s", idx, total, char_id, url)

        time.sleep(random.uniform(AVATAR_SLEEP_MIN, AVATAR_SLEEP_MAX))

    logger.info(
        "=== 第三阶段结束：下载 %d 张，跳过/已存在 %d 张，失败 %d 张 ===",
        downloaded, skipped, failed,
    )


if __name__ == "__main__":
    log_startup_config()
    if stage_1_collect_ids(max_pages=MAX_PAGES):
        stage_2_fetch_details()
    stage_3_download_avatars()
    conn.close()
    logger.info("=== 全部结束 ===")
