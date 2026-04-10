import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Tuple

import pymysql
import requests


API_URL = "https://api.siliconflow.cn/v1/chat/completions"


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


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Decide whether to keep each raw_posts row by SiliconFlow chat model."
    )
    p.add_argument("--env-file", default=".env")
    p.add_argument("--host", default=os.getenv("MYSQL_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=env_int("MYSQL_PORT", 3306))
    p.add_argument("--user", default=os.getenv("MYSQL_USER", "root"))
    p.add_argument("--password", default=os.getenv("MYSQL_PASSWORD", ""))
    p.add_argument("--database", default=os.getenv("MYSQL_DATABASE", ""))
    p.add_argument("--source-table", default=os.getenv("SOURCE_TABLE", "raw_posts"))
    p.add_argument("--target-table", default=os.getenv("TARGET_TABLE", "final_posts"))
    p.add_argument("--prompt-file", default=os.getenv("PROMPT_FILE", "prompts/keep_prompt.txt"))
    p.add_argument("--model", default=os.getenv("SILICONFLOW_CHAT_MODEL", "Qwen/Qwen3-8B"))
    p.add_argument("--threshold", type=float, default=env_float("KEEP_THRESHOLD", 0.58))
    p.add_argument("--limit", type=int, default=env_int("DECIDER_LIMIT", 0), help="0 means all rows")
    p.add_argument("--batch-size", type=int, default=env_int("DECIDER_BATCH_SIZE", 1))
    return p.parse_args()


def make_text(title: str, content: str, ocr_clean_text: str) -> str:
    parts = [title or "", content or "", ocr_clean_text or ""]
    text = "\n".join(p.strip() for p in parts if p and p.strip())
    return text[:12000]


def extract_json_block(text: str) -> str:
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    m = re.search(r"\{[\s\S]*\}", text)
    return m.group(0) if m else text


def request_decision(
    api_key: str, model: str, rule_prompt: str, content_text: str, timeout: int = 60
) -> Tuple[str, float, str]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    user_prompt = (
        "请依据规则判断是否保留该条内容。\n"
        "输出严格 JSON，不要输出其它内容："
        '{"category":"keep|discard","score":0-1,"summary":"不超过80字"}\n\n'
        "内容如下：\n"
        f"{content_text}"
    )
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": rule_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    r = requests.post(API_URL, headers=headers, json=payload, timeout=timeout)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:500]}")
    r.raise_for_status()
    content = (
        r.json()
        .get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
        .strip()
    )
    raw = extract_json_block(content)
    obj = json.loads(raw)
    category = str(obj.get("category", "discard")).strip().lower()
    if category not in {"keep", "discard"}:
        category = "discard"
    try:
        score = float(obj.get("score", 0.0))
    except Exception:
        score = 0.0
    score = max(0.0, min(1.0, score))
    summary = str(obj.get("summary", "")).strip()[:200]
    return category, score, summary


def ensure_final_table(conn, table: str) -> None:
    target_columns = {
        "raw_post_id": "BIGINT NOT NULL",
        "note_id": "VARCHAR(64) NOT NULL",
        "category": "VARCHAR(50) NULL",
        "summary": "TEXT NULL",
        "score": "FLOAT NULL",
        "status": "VARCHAR(50) NULL",
        "key_words": "VARCHAR(255) NULL",
        "clean_content": "LONGTEXT NULL",
        "clean_OCR_content": "LONGTEXT NULL",
        "publish_region": "VARCHAR(64) NULL",
    }

    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS `{table}` (
                id BIGINT AUTO_INCREMENT PRIMARY KEY,
                raw_post_id BIGINT NOT NULL,
                note_id VARCHAR(64) NOT NULL,
                category VARCHAR(50),
                summary TEXT,
                score FLOAT,
                status VARCHAR(50),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uniq_raw_post_id (raw_post_id),
                INDEX idx_note_id (note_id),
                INDEX idx_category (category)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )

        cur.execute(f"SHOW COLUMNS FROM `{table}`")
        existing_cols = {row.get("Field") for row in cur.fetchall()}
        for col_name, col_def in target_columns.items():
            if col_name not in existing_cols:
                cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{col_name}` {col_def}")

    conn.commit()


def infer_keywords(text: str) -> str:
    vocab = [
        "科研助理",
        "研究助理",
        "RA",
        "Research Assistant",
        "课题组助理",
        "实验室助理",
    ]
    t = text or ""
    found: List[str] = []
    for w in vocab:
        if w.lower() in t.lower():
            found.append(w)
    return "|".join(found)


def load_raw_posts(conn, table: str, limit: int) -> List[Dict]:
    with conn.cursor() as cur:
        cur.execute(f"SHOW COLUMNS FROM `{table}`")
        cols = {row.get("Field") for row in cur.fetchall()}

    kw_col = None
    for cand in ("key_words", "query_keyword", "search_keyword", "keyword"):
        if cand in cols:
            kw_col = cand
            break

    kw_expr = f"`{kw_col}` AS source_keywords" if kw_col else "'' AS source_keywords"
    sql = (
        f"SELECT id, note_id, title, content, ocr_clean_text, publish_region, {kw_expr} "
        f"FROM `{table}` ORDER BY id ASC"
        + (f" LIMIT {int(limit)}" if limit > 0 else "")
    )
    with conn.cursor() as cur:
        cur.execute(sql)
        return list(cur.fetchall())


def upsert_final_posts(conn, table: str, rows: List[Tuple]) -> None:
    sql = f"""
    INSERT INTO `{table}` (
        raw_post_id, note_id, category, summary, score, status,
        key_words, clean_content, clean_OCR_content, publish_region
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON DUPLICATE KEY UPDATE
        note_id=VALUES(note_id),
        category=VALUES(category),
        summary=VALUES(summary),
        score=VALUES(score),
        status=VALUES(status),
        key_words=VALUES(key_words),
        clean_content=VALUES(clean_content),
        clean_OCR_content=VALUES(clean_OCR_content),
        publish_region=VALUES(publish_region);
    """
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    conn.commit()


def main() -> None:
    # First pass to load .env before parsing all defaults.
    bootstrap = argparse.ArgumentParser(add_help=False)
    bootstrap.add_argument("--env-file", default=".env")
    bootstrap_args, _ = bootstrap.parse_known_args()
    load_env_file(Path(bootstrap_args.env_file))
    args = parse_args()

    api_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing SILICONFLOW_API_KEY in .env")
    if not args.database:
        raise RuntimeError("Missing MYSQL_DATABASE in .env")

    prompt_text = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    if not prompt_text:
        raise RuntimeError("Prompt file is empty")

    conn = pymysql.connect(
        host=args.host,
        port=args.port,
        user=args.user,
        password=args.password,
        database=args.database,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )
    try:
        ensure_final_table(conn, args.target_table)
        raw_rows = load_raw_posts(conn, args.source_table, args.limit)
        print(f"[LOAD] raw_posts={len(raw_rows)}")

        texts = [make_text(r.get("title", ""), r.get("content", ""), r.get("ocr_clean_text", "")) for r in raw_rows]

        upsert_rows: List[Tuple] = []
        keep_count = 0
        pending_count = 0
        ai_unavailable = False
        for row, text in zip(raw_rows, texts):
            raw_id = row.get("id")
            note_id = row.get("note_id", "")
            raw_content = row.get("content", "") or ""
            raw_ocr_content = row.get("ocr_clean_text", "") or ""
            publish_region = row.get("publish_region", "") or ""
            source_keywords = (row.get("source_keywords", "") or "").strip()
            key_words = source_keywords if source_keywords else infer_keywords(
                "\n".join([row.get("title", "") or "", raw_content, raw_ocr_content])
            )
            if ai_unavailable:
                category, score, summary, status = "keep", 0.0, "ai unavailable; keep by fallback", "pending_ai"
                pending_count += 1
            else:
                try:
                    category, score, summary = request_decision(
                        api_key=api_key,
                        model=args.model,
                        rule_prompt=prompt_text,
                        content_text=text,
                    )
                    if category == "keep" and score < args.threshold:
                        category = "discard"
                    status = "processed"
                except Exception as e:
                    # AI 中断时保留数据，后续可重跑补判
                    ai_unavailable = True
                    category, score, summary, status = "keep", 0.0, f"ai error: {e}", "pending_ai"
                    pending_count += 1
            if category == "keep":
                keep_count += 1
            upsert_rows.append(
                (
                    raw_id,
                    note_id,
                    category,
                    summary,
                    score,
                    status,
                    key_words,
                    raw_content,
                    raw_ocr_content,
                    publish_region,
                )
            )
            time.sleep(0.2)

        upsert_final_posts(conn, args.target_table, upsert_rows)
        print(
            f"[DONE] processed={len(upsert_rows)} keep={keep_count} "
            f"discard={len(upsert_rows) - keep_count} pending_ai={pending_count} "
            f"threshold={args.threshold}"
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
