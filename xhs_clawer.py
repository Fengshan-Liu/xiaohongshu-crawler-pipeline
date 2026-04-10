# xhs_playwright_crawler.py
# 用途：
# 1. 打开小红书搜索页
# 2. 搜索关键词
# 3. 自动滚动，收集帖子链接
# 4. 进入帖子详情，提取标题/正文/图片
# 5. 保存为 JSON
#
# 安装：
#   pip install playwright
#   playwright install chromium
#
# 运行：
#   python xhs_playwright_crawler.py
#
# 说明：
# - 首次运行建议 headless=False，并使用持久化 profile 手动登录一次。
# - 这是“可见页面采集”版本，不依赖逆向签名，不做隐藏接口绕过。
# - 仅适合低频、个人研究用途，避免高频抓取。

import json
import os
import random
import re
import time
from pathlib import Path
from typing import List, Dict, Optional
from urllib.parse import quote, urlsplit, urlunsplit, parse_qs

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# =========================
# 配置区
# =========================
SEARCH_KEYWORDS = [
    "科研助理",
    "研究助理",
    "RA",
    "Research Assistant",
    "课题组助理",
    "实验室助理",
]
# None 表示尽量抓取搜索页可加载出的全部帖子
MAX_NOTES: Optional[int] = None
# 搜索页时间筛选（如 "一周内"）。设为 None 表示不筛选时间
TIME_FILTER_LABEL: Optional[str] = "一天内"
# 是否通过接口参数强制时间筛选（推荐）
FORCE_TIME_FILTER_IN_API = True
# 对 content/publish_time 为空的记录，回退到详情页补抓
ENRICH_MISSING_FIELDS = True
# 详情补抓分批限流：每批最多处理 20 条，然后等待 15-30 分钟
DETAIL_BATCH_SIZE = 20
DETAIL_BATCH_WAIT_MIN_SEC = 15 * 60
DETAIL_BATCH_WAIT_MAX_SEC = 30 * 60
# 命中 300013 后，立即冷却 30-60 分钟并停止后续详情补抓
RATE_LIMIT_COOLDOWN_MIN_SEC = 30 * 60
RATE_LIMIT_COOLDOWN_MAX_SEC = 60 * 60
# 详情页前做一次 AI 预筛（不确定默认保留）
AI_PREFILTER_ENABLED = True
AI_PREFILTER_MODEL = "Qwen/Qwen3-8B"
AI_PREFILTER_PROMPT_FILE = Path("prompts/keep_prompt.txt")
# 自动筛选失败时，允许手动在页面点筛选后回车继续
ALLOW_MANUAL_TIME_FILTER_FALLBACK = True
# 连续多少轮没有新增链接则认为已到底
MAX_IDLE_ROUNDS = 3
# 兜底上限，避免页面异常导致无限滚动
MAX_SCROLL_ROUNDS = 30
HEADLESS = False
PROFILE_DIR = "xhs_profile"
OUTPUT_BASE_DIR = Path("output")
OUTPUT_DIR = OUTPUT_BASE_DIR / time.strftime("%Y%m%d")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

SEARCH_WAIT_MS = 2500
DETAIL_WAIT_MS = 2500

# 过滤图片 URL 的简单规则
IMAGE_HOST_KEYWORDS = (
    "xhscdn",
    "sns-webpic",
    "xhsimg",
    "redbook",
    "xiaohongshu",
)

# 可能的帖子链接形式
NOTE_LINK_PATTERNS = (
    "/explore/",
    "/discovery/item/",
)

VALID_NOTE_ID_RE = re.compile(r"^[0-9a-z]{24}$")
SILICONFLOW_CHAT_API = "https://api.siliconflow.cn/v1/chat/completions"

# =========================
# 工具函数
# =========================
def sleep_random(a: float = 1.2, b: float = 2.8) -> None:
    time.sleep(random.uniform(a, b))


def sleep_with_progress(total_sec: int, prefix: str = "[暂停]") -> None:
    total_sec = int(max(0, total_sec))
    if total_sec <= 0:
        return
    step = 60
    remaining = total_sec
    while remaining > 0:
        chunk = min(step, remaining)
        mins = remaining // 60
        secs = remaining % 60
        print(f"{prefix} 剩余 {mins} 分 {secs} 秒...")
        time.sleep(chunk)
        remaining -= chunk


def clean_text(text: Optional[str]) -> str:
    if not text:
        return ""
    text = text.replace("\u200b", " ").replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text


def unique_keep_order(items: List[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def normalize_note_url(url: str) -> str:
    # 小红书详情页常依赖 query 中的 xsec_token，不能粗暴删除 query
    # 这里只去掉 hash，保留 query 参数
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    except Exception:
        return url.split("#", 1)[0]


def is_probably_note_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        if parts.netloc and "xiaohongshu.com" not in parts.netloc:
            return False
        return any(parts.path.startswith(p) for p in NOTE_LINK_PATTERNS)
    except Exception:
        return False


def extract_note_key(url: str) -> str:
    try:
        path = urlsplit(url).path
    except Exception:
        path = url
    m = re.search(r"/(?:explore|discovery/item)/([a-zA-Z0-9]+)", path)
    if m:
        return m.group(1)
    return url


def has_xsec_token(url: str) -> bool:
    try:
        qs = parse_qs(urlsplit(url).query)
        return bool(qs.get("xsec_token", [""])[0])
    except Exception:
        return False


def safe_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"\s+", "_", name).strip("_")
    return name[:80] or "xhs_notes"


def dedupe_notes_by_note_id(notes: List[Dict]) -> List[Dict]:
    seen = set()
    result: List[Dict] = []
    for n in notes:
        note_id = clean_text(str(n.get("note_id", "")))
        if not note_id:
            continue
        if note_id in seen:
            continue
        seen.add(note_id)
        result.append(n)
    return result


def dedupe_notes_by_global_seen(notes: List[Dict], global_seen: set) -> List[Dict]:
    result: List[Dict] = []
    for n in notes:
        note_id = clean_text(str(n.get("note_id", "")))
        if not note_id:
            continue
        if note_id in global_seen:
            continue
        global_seen.add(note_id)
        result.append(n)
    return result


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        key = k.strip()
        value = v.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def extract_json_block(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    m = re.search(r"\{[\s\S]*\}", text)
    return m.group(0) if m else "{}"


def ai_prefilter_decision(api_key: str, prompt: str, note: Dict) -> str:
    title = clean_text(str(note.get("title", "")))
    desc = clean_text(str(note.get("content", "")))
    user_text = (
        "请判断该帖子是否是“科研助理/研究助理/RA/Research Assistant/课题组助理/实验室助理”的招人信息。\n"
        "仅输出 JSON：{\"decision\":\"keep|discard|uncertain\"}\n\n"
        f"title: {title}\n"
        f"desc: {desc}\n"
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": AI_PREFILTER_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_text},
        ],
    }
    r = requests.post(SILICONFLOW_CHAT_API, headers=headers, json=payload, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    content = (
        r.json()
        .get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
    )
    obj = json.loads(extract_json_block(content))
    decision = str(obj.get("decision", "uncertain")).strip().lower()
    if decision not in {"keep", "discard", "uncertain"}:
        decision = "uncertain"
    return decision


def prefilter_notes_with_ai(notes: List[Dict]) -> List[Dict]:
    load_env_file(Path(".env"))
    api_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    if not api_key:
        print("[预筛] 未配置 SILICONFLOW_API_KEY，跳过 AI 预筛。")
        return notes
    if not AI_PREFILTER_PROMPT_FILE.exists():
        print(f"[预筛] 找不到提示词文件: {AI_PREFILTER_PROMPT_FILE}，跳过 AI 预筛。")
        return notes

    prompt = AI_PREFILTER_PROMPT_FILE.read_text(encoding="utf-8").strip()
    kept: List[Dict] = []
    keep_cnt = 0
    discard_cnt = 0
    uncertain_cnt = 0
    for idx, note in enumerate(notes, start=1):
        try:
            decision = ai_prefilter_decision(api_key, prompt, note)
        except Exception as e:
            print(f"[预筛] {idx}/{len(notes)} 调用失败，按 uncertain 保留: {e}")
            decision = "uncertain"

        # 不确定默认保留，避免误杀
        if decision == "discard":
            discard_cnt += 1
            continue
        if decision == "keep":
            keep_cnt += 1
        else:
            uncertain_cnt += 1
        kept.append(note)
        time.sleep(0.15)

    print(
        f"[预筛] 总数={len(notes)} 保留={len(kept)} "
        f"(keep={keep_cnt}, uncertain={uncertain_cnt}) 丢弃={discard_cnt}"
    )
    return kept


# =========================
# 搜索页采集
# =========================
def collect_note_links(
    page,
    max_notes: Optional[int],
    max_idle_rounds: int,
    max_scroll_rounds: int,
) -> List[str]:
    collected: List[str] = []
    idle_rounds = 0
    last_scroll_height = 0

    for round_idx in range(max_scroll_rounds):
        sleep_random(1.0, 1.8)

        links = page.evaluate(
            """
            () => {
                const anchors = Array.from(document.querySelectorAll('a[href]'));
                return anchors
                    .map(a => a.href)
                    .filter(href => href.includes('/explore/') || href.includes('/discovery/item/'));
            }
            """
        )

        links = [normalize_note_url(x) for x in links if is_probably_note_url(x)]
        if links:
            collected.extend(links)

        try:
            current_scroll_height = page.evaluate(
                "() => Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
            )
        except Exception:
            current_scroll_height = last_scroll_height

        if current_scroll_height > last_scroll_height:
            idle_rounds = 0
            last_scroll_height = current_scroll_height
        else:
            idle_rounds += 1

        print(
            f"[搜索页] 第 {round_idx + 1}/{max_scroll_rounds} 次滚动，"
            f"本轮链接: {len(links)}，累计链接: {len(collected)}，"
            f"页面高度: {current_scroll_height}，"
            f"已收集: {len(collected)}，连续无新增: {idle_rounds}/{max_idle_rounds}"
        )

        if max_notes is not None and len(collected) >= max_notes:
            print(f"[搜索页] 达到数量上限，停止滚动: {max_notes}")
            break
        if idle_rounds >= max_idle_rounds:
            print("[搜索页] 连续多轮无新增，判定当前结果已抓完。")
            break

        # 向下滚动
        page.mouse.wheel(0, 2500)
        sleep_random(1.5, 2.5)

    if max_notes is None:
        return collected
    return collected[:max_notes]


def extract_search_note_from_item(item: Dict) -> Optional[Dict]:
    note_card = item.get("note_card") or item.get("noteCard") or {}
    if not isinstance(note_card, dict):
        return None

    note_id = ""
    for candidate in (
        note_card.get("note_id"),
        note_card.get("id"),
        item.get("note_id"),
        item.get("id"),
    ):
        text = clean_text(str(candidate or ""))
        if VALID_NOTE_ID_RE.fullmatch(text):
            note_id = text
            break

    if not note_id:
        for candidate in (
            note_card.get("note_url"),
            note_card.get("url"),
            item.get("target_url"),
            item.get("jump_url"),
            item.get("url"),
        ):
            text = clean_text(str(candidate or ""))
            m = re.search(r"/explore/([0-9a-z]{24})", text)
            if m:
                note_id = m.group(1)
                break

    if not note_id:
        return None

    title = clean_text(
        note_card.get("display_title")
        or note_card.get("title")
        or item.get("display_title")
        or item.get("title")
        or ""
    )
    content = clean_text(
        note_card.get("desc")
        or note_card.get("description")
        or item.get("desc")
        or item.get("description")
        or ""
    )

    user = note_card.get("user") or {}
    author = clean_text(
        user.get("nickname")
        or note_card.get("user_name")
        or item.get("user_name")
        or item.get("author")
        or ""
    )

    xsec_token = clean_text(
        note_card.get("xsec_token") or item.get("xsec_token") or ""
    )
    xsec_source = clean_text(
        note_card.get("xsec_source") or item.get("xsec_source") or "pc_search"
    )

    note_url = f"https://www.xiaohongshu.com/explore/{note_id}"
    if xsec_token:
        note_url = (
            f"{note_url}?xsec_token={quote(xsec_token, safe='')}"
            f"&xsec_source={quote(xsec_source, safe='')}"
            "&source=web_explore_feed"
        )

    images: List[str] = []
    image_list = note_card.get("image_list") or note_card.get("images_list") or []
    if isinstance(image_list, list):
        for img in image_list:
            if not isinstance(img, dict):
                continue
            candidate = (
                img.get("url_default")
                or img.get("url")
                or img.get("info_list", [{}])[0].get("url")
            )
            if isinstance(candidate, str) and candidate:
                images.append(candidate.split("?")[0])

    if not images:
        cover = (
            note_card.get("cover")
            or note_card.get("cover_info", {}).get("url")
            or item.get("cover")
            or ""
        )
        if isinstance(cover, str) and cover:
            images = [cover.split("?")[0]]

    return {
        "note_id": note_id,
        "url": note_url,
        "title": title,
        "content": content,
        "author": author,
        "publish_time": "",
        "images": unique_keep_order(images),
    }


def crawl_notes_via_search_api(
    page,
    max_notes: Optional[int],
    max_idle_rounds: int,
    max_scroll_rounds: int,
) -> List[Dict]:
    notes: List[Dict] = []
    idle_rounds = 0
    last_count = 0
    warmup_rounds = 3
    resp_count = 0

    def on_response(resp):
        if "/api/sns/web/v1/search/notes" not in resp.url:
            return
        if resp.request.method.upper() != "POST":
            return
        nonlocal resp_count
        resp_count += 1

        try:
            payload = resp.json()
        except Exception:
            try:
                payload = json.loads(resp.text())
            except Exception:
                print(f"[接口] 第{resp_count}个响应解析失败，status={resp.status}")
                return

        items = payload.get("data", {}).get("items", [])
        if not items and isinstance(payload.get("items"), list):
            items = payload.get("items", [])
        if not isinstance(items, list):
            print(f"[接口] 第{resp_count}个响应无items数组，status={resp.status}")
            return

        added = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            note = extract_search_note_from_item(item)
            if note:
                notes.append(note)
                added += 1

        print(
            f"[接口] 响应#{resp_count} status={resp.status} items={len(items)} "
            f"新增={added} 累计={len(notes)}"
        )
        if len(items) > 0 and added == 0 and isinstance(items[0], dict):
            print(f"[接口调试] 首条item字段: {list(items[0].keys())[:10]}")

    page.on("response", on_response)
    try:
        # 监听器挂好后先刷新一次，确保能捕获第一页搜索响应
        try:
            page.reload(wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(SEARCH_WAIT_MS)
        except Exception as e:
            print(f"[警告] 触发首批搜索请求失败: {e}")

        for round_idx in range(max_scroll_rounds):
            sleep_random(2.0, 5.0)
            page.mouse.wheel(0, 3000)
            page.wait_for_timeout(random.randint(2000, 5000))

            current_count = len(notes)
            if current_count > last_count:
                idle_rounds = 0
                last_count = current_count
            else:
                # 冷启动阶段给接口返回一点时间，避免过早停止
                if round_idx + 1 > warmup_rounds:
                    idle_rounds += 1

            print(
                f"[搜索接口] 第 {round_idx + 1}/{max_scroll_rounds} 次滚动，"
                f"累计帖子: {current_count}，连续无新增: {idle_rounds}/{max_idle_rounds}"
            )

            if max_notes is not None and current_count >= max_notes:
                print(f"[搜索接口] 达到数量上限，停止: {max_notes}")
                break
            if idle_rounds >= max_idle_rounds:
                print("[搜索接口] 连续多轮无新增，停止滚动。")
                break
    finally:
        page.remove_listener("response", on_response)

    if max_notes is None:
        if not notes:
            print("[提示] 搜索接口返回为空。请确认关键词在PC端网页搜索下是否有结果。")
        return notes
    if not notes:
        print("[提示] 搜索接口返回为空。请确认关键词在PC端网页搜索下是否有结果。")
    return notes[:max_notes]


def enrich_missing_fields_from_detail_page(context, notes: List[Dict]) -> bool:
    missing_idx = []
    for idx, n in enumerate(notes):
        if not n.get("content") or not n.get("publish_time"):
            missing_idx.append(idx)

    if not missing_idx:
        print("[补抓] 所有记录已含 content/publish_time，无需补抓。")
        return True

    print(f"[补抓] 需要回填 content/publish_time 的记录: {len(missing_idx)}")
    for i, idx in enumerate(missing_idx, start=1):
        if (
            i > 1
            and DETAIL_BATCH_SIZE > 0
            and (i - 1) % DETAIL_BATCH_SIZE == 0
        ):
            wait_sec = random.randint(DETAIL_BATCH_WAIT_MIN_SEC, DETAIL_BATCH_WAIT_MAX_SEC)
            print(
                f"[补抓限流] 已处理 {i - 1} 条，暂停 {wait_sec // 60} 分钟后继续..."
            )
            sleep_with_progress(wait_sec, prefix="[补抓限流]")

        note = notes[idx]
        url = note.get("url", "")
        if not url:
            continue

        detail_page = context.new_page()
        try:
            detail = extract_note_detail(detail_page, url)
            if not note.get("title") and detail.get("title"):
                note["title"] = detail.get("title", "")
            if not note.get("content") and detail.get("content"):
                note["content"] = detail.get("content", "")
            if not note.get("author") and detail.get("author"):
                note["author"] = detail.get("author", "")
            if not note.get("publish_time") and detail.get("publish_time"):
                note["publish_time"] = detail.get("publish_time", "")
            if (not note.get("images")) and detail.get("images"):
                note["images"] = detail.get("images", [])
            print(f"[补抓] {i}/{len(missing_idx)} 成功 -> {note.get('note_id', '')}")
        except Exception as e:
            print(f"[补抓失败] {url} -> {e}")
            err = str(e)
            if "300013" in err or "rate_limited" in err or "访问频繁" in err:
                wait_sec = random.randint(RATE_LIMIT_COOLDOWN_MIN_SEC, RATE_LIMIT_COOLDOWN_MAX_SEC)
                print(
                    f"[风控] 命中 300013，冷却 {wait_sec // 60} 分钟后停止本轮详情补抓。"
                )
                sleep_with_progress(wait_sec, prefix="[风控冷却]")
                return False
        finally:
            detail_page.close()
        sleep_random(1.2, 2.2)
    return True


def apply_time_filter_on_search_page(page, time_label: Optional[str]) -> None:
    if not time_label:
        return

    aliases = [time_label]
    if time_label == "一周内":
        aliases = ["一周内", "近一周", "最近一周"]
    elif time_label == "一天内":
        aliases = ["一天内", "近一天", "最近一天"]

    def click_text_js(candidates: List[str]) -> bool:
        try:
            return bool(
                page.evaluate(
                    """
                    (texts) => {
                      const norm = (s) => (s || '').replace(/\\s+/g, '').trim();
                      const isVisible = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        const st = window.getComputedStyle(el);
                        return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
                      };
                      const clickable = (el) => {
                        if (!el) return null;
                        return el.closest('button,[role="button"],li,a,div,span') || el;
                      };
                      const all = Array.from(document.querySelectorAll('button,[role="button"],li,a,div,span'));
                      for (const txt of texts) {
                        const target = all.find(el => isVisible(el) && norm(el.innerText).includes(norm(txt)));
                        if (target) {
                          const c = clickable(target);
                          c.scrollIntoView({block:'center', inline:'center'});
                          c.click();
                          return true;
                        }
                      }
                      return false;
                    }
                    """,
                    candidates,
                )
            )
        except Exception:
            return False

    clicked = False
    for _ in range(3):
        # 先尝试打开筛选面板
        for trigger in ["时间", "筛选", "发布时间", "排序"]:
            try:
                page.get_by_text(trigger, exact=False).first.click(timeout=2500)
                page.wait_for_timeout(500)
                break
            except Exception:
                pass
            if click_text_js([trigger]):
                page.wait_for_timeout(500)
                break

        for text in aliases:
            try:
                page.get_by_text(text, exact=False).first.click(timeout=3000)
                clicked = True
                break
            except Exception:
                if click_text_js([text]):
                    clicked = True
                    break
        if clicked:
            break
        page.wait_for_timeout(800)

    if clicked:
        print(f"[筛选] 已应用时间筛选: {time_label}")
        page.wait_for_timeout(SEARCH_WAIT_MS)
    else:
        print(f"[警告] 自动应用时间筛选失败: {time_label}")
        if ALLOW_MANUAL_TIME_FILTER_FALLBACK:
            print(f"[提示] 请在页面手动选择时间筛选“{time_label}”，完成后回车继续抓取。")
            input()
            page.wait_for_timeout(SEARCH_WAIT_MS)
        else:
            print("[提示] 将继续抓取全部时间范围。")


def setup_search_time_filter_via_api(page, time_label: Optional[str]) -> None:
    if not time_label:
        return

    def handler(route):
        req = route.request
        if req.method.upper() != "POST":
            route.continue_()
            return

        body = req.post_data or ""
        if not body:
            route.continue_()
            return

        try:
            payload = json.loads(body)
        except Exception:
            route.continue_()
            return

        filters = payload.get("filters")
        if not isinstance(filters, list):
            filters = []

        replaced = False
        for f in filters:
            if isinstance(f, dict) and f.get("type") == "filter_note_time":
                f["tags"] = [time_label]
                replaced = True
                break

        if not replaced:
            filters.append({"tags": [time_label], "type": "filter_note_time"})

        payload["filters"] = filters
        route.continue_(post_data=json.dumps(payload, ensure_ascii=False))

    page.route("**/api/sns/web/v1/search/notes", handler)
    print(f"[筛选] 已启用接口时间筛选: {time_label}")


def build_preferred_visit_map(links: List[str]) -> Dict[str, str]:
    preferred: Dict[str, str] = {}
    for link in links:
        key = extract_note_key(link)
        existing = preferred.get(key, "")
        if (
            not existing
            or (has_xsec_token(link) and not has_xsec_token(existing))
            or (len(link) > len(existing))
        ):
            preferred[key] = link
    return preferred


def resolve_visit_url(link: str, preferred_map: Dict[str, str]) -> str:
    key = extract_note_key(link)
    candidate = preferred_map.get(key, link)
    # 只在候选链接更有可能可访问时替换（例如带 xsec_token）
    if has_xsec_token(candidate) and not has_xsec_token(link):
        return candidate
    return link


# =========================
# 详情页提取
# =========================
def get_first_text(page, selectors: List[str]) -> str:
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            if locator.count() > 0:
                text = clean_text(locator.inner_text(timeout=1500))
                if text:
                    return text
        except Exception:
            continue
    return ""


def get_meta_content(page, selector: str) -> str:
    try:
        value = page.locator(selector).first.get_attribute("content", timeout=1500)
        return clean_text(value)
    except Exception:
        return ""


def extract_note_id(url: str) -> str:
    try:
        path = urlsplit(url).path
    except Exception:
        path = url
    m = re.search(r"/(?:explore|discovery/item)/([a-zA-Z0-9]+)", path)
    return m.group(1) if m else ""


def try_get_404_reason(url: str) -> str:
    try:
        parts = urlsplit(url)
        if not parts.path.startswith("/404"):
            return ""
        qs = parse_qs(parts.query)
        msg = qs.get("error_msg", [""])[0]
        code = qs.get("error_code", [""])[0]
        if msg and code:
            return f"error_code={code}, error_msg={msg}"
        return msg or code or "404 page"
    except Exception:
        return "404 page"


def try_get_rate_limit_reason(url: str) -> str:
    try:
        parts = urlsplit(url)
        if "/website-login/error" not in parts.path:
            return ""
        qs = parse_qs(parts.query)
        code = qs.get("error_code", [""])[0]
        msg = qs.get("error_msg", [""])[0]
        if code == "300013":
            return f"error_code=300013, error_msg={msg}" if msg else "error_code=300013"
        return ""
    except Exception:
        return ""


def extract_images(page) -> List[str]:
    urls = page.evaluate(
        """
        () => {
            const imgs = Array.from(document.images)
                .map(img => img.src || img.getAttribute('src'))
                .filter(Boolean);

            return imgs.filter(url => {
                const u = url.toLowerCase();
                return (
                    u.startsWith('http') &&
                    (
                        u.includes('xhscdn') ||
                        u.includes('sns-webpic') ||
                        u.includes('xhsimg') ||
                        u.includes('redbook') ||
                        u.includes('xiaohongshu')
                    )
                );
            });
        }
        """
    )
    cleaned = []
    for u in urls:
        if isinstance(u, str):
            cleaned.append(u.split("?")[0])
    return unique_keep_order(cleaned)


def extract_note_detail(page, url: str) -> Dict:
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    sleep_random(1.8, 3.0)

    # 如果页面慢，再等一点
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass

    current_url = page.url
    rate_limit_reason = try_get_rate_limit_reason(current_url)
    if rate_limit_reason:
        raise RuntimeError(f"rate_limited: {rate_limit_reason}")

    reason_404 = try_get_404_reason(current_url)
    if reason_404:
        raise RuntimeError(f"note unavailable: {reason_404}")

    title = ""
    content = ""
    author = ""
    publish_time = ""

    # 1) 优先读 meta
    title = get_meta_content(page, 'meta[property="og:title"]')
    if not title:
        title = get_meta_content(page, 'meta[name="og:title"]')
    content = get_meta_content(page, 'meta[name="description"]')
    if not content:
        content = get_meta_content(page, 'meta[property="og:description"]')

    # 2) fallback：页面文本
    if not title:
        title = get_first_text(page, ["h1", '[class*="title"]', '[data-v-*] h1'])
    if not content:
        content = get_first_text(
            page,
            [
                '[class*="content"]',
                '[class*="desc"]',
                '[class*="note-content"]',
                "article",
                "main",
            ],
        )

    # 3) 继续尝试作者和时间
    author = get_first_text(page, ['[class*="author"]', '[class*="user"]'])
    publish_time = get_first_text(page, ['time', '[class*="date"]', '[class*="time"]'])

    # 4) 最后的 fallback：title 标签
    if not title:
        try:
            page_title = clean_text(page.title())
            if page_title:
                title = page_title.replace(" - 小红书", "").replace("_小红书", "")
        except Exception:
            pass

    # 5) 若仍为空，尝试从页面 JSON 文本中兜底提取
    if not title or not content:
        try:
            raw = clean_text(page.inner_text("body", timeout=2000))
            if not title:
                t = re.search(r'"title"\s*:\s*"([^"]{1,200})"', raw)
                if t:
                    title = t.group(1)
            if not content:
                c = re.search(r'"desc"\s*:\s*"([^"]{1,2000})"', raw)
                if c:
                    content = c.group(1)
        except Exception:
            pass

    images = extract_images(page)

    return {
        "note_id": extract_note_id(current_url),
        "url": current_url,
        "title": title,
        "content": content,
        "author": author,
        "publish_time": publish_time,
        "images": images,
    }


# =========================
# 主流程
# =========================
def run():
    if not SEARCH_KEYWORDS:
        raise ValueError("SEARCH_KEYWORDS 不能为空")
    first_search_url = (
        f"https://www.xiaohongshu.com/search_result/?keyword={quote(SEARCH_KEYWORDS[0])}&type=51"
    )

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            PROFILE_DIR,
            headless=HEADLESS,
            viewport={"width": 1440, "height": 960},
        )
        page = context.new_page()

        print(f"[启动] 打开搜索页: {first_search_url}")

        try:
            page.goto(first_search_url, wait_until="commit", timeout=60000)
            page.wait_for_load_state("domcontentloaded", timeout=60000)
            page.wait_for_timeout(3000)
        except Exception as e:
            print(f"[警告] 首次打开搜索页异常: {e}")
            page.wait_for_timeout(3000)

        print(
            "\n[提示] 如果你还没登录小红书，请现在在打开的浏览器里手动登录。\n"
            "登录完成后，回到终端按回车继续。\n"
        )
        input()

        sleep_random(2.0, 3.5)

        if FORCE_TIME_FILTER_IN_API and TIME_FILTER_LABEL:
            setup_search_time_filter_via_api(page, TIME_FILTER_LABEL)

        all_count = 0
        global_seen_note_ids = set()
        enrich_enabled_runtime = ENRICH_MISSING_FIELDS
        # 分关键词逐个搜索
        for keyword in SEARCH_KEYWORDS:
            search_url = (
                f"https://www.xiaohongshu.com/search_result/?keyword={quote(keyword)}&type=51"
            )
            print(f"\n[关键词] 开始搜索: {keyword}")

            # 有时候搜索页需要再次刷新
            try:
                page.goto(search_url, wait_until="commit", timeout=60000)
                page.wait_for_load_state("domcontentloaded", timeout=60000)
                page.wait_for_timeout(SEARCH_WAIT_MS)
            except Exception as e:
                print(f"[警告] 刷新搜索页异常: {e}")
                page.wait_for_timeout(SEARCH_WAIT_MS)

            print(f"[当前URL] {page.url}")
            if not FORCE_TIME_FILTER_IN_API:
                apply_time_filter_on_search_page(page, TIME_FILTER_LABEL)

            results = crawl_notes_via_search_api(
                page,
                max_notes=MAX_NOTES,
                max_idle_rounds=MAX_IDLE_ROUNDS,
                max_scroll_rounds=MAX_SCROLL_ROUNDS,
            )
            raw_count = len(results)
            results = dedupe_notes_by_note_id(results)
            keyword_dedup_count = len(results)
            results = dedupe_notes_by_global_seen(results, global_seen_note_ids)
            print(
                f"\n[完成] 关键词[{keyword}] 抓取={raw_count}，"
                f"关键词内去重后={keyword_dedup_count}，跨关键词去重后={len(results)}"
            )
            if AI_PREFILTER_ENABLED and results:
                results = prefilter_notes_with_ai(results)
            if enrich_enabled_runtime:
                ok = enrich_missing_fields_from_detail_page(context, results)
                if not ok:
                    enrich_enabled_runtime = False
                    print("[补抓] 本轮后续关键词将跳过详情补抓，仅保留搜索接口数据。")

            output_name = safe_filename(f"xhs_{keyword}_{int(time.time())}.json")
            output_path = OUTPUT_DIR / output_name
            output_path.write_text(
                json.dumps(results, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            all_count += len(results)
            print(f"\n[保存] 关键词[{keyword}] 已写入: {output_path.resolve()}")
            sleep_random(1.0, 2.0)

        print(f"\n[总计] 全部关键词抓取完成，总帖子数(含重复): {all_count}")

        context.close()


if __name__ == "__main__":
    run()
