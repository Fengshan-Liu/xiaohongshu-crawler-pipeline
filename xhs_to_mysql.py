import argparse
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pymysql


OUTPUT_DIR = Path("output")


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


def find_latest(pattern: str) -> Optional[Path]:
    files = sorted(OUTPUT_DIR.rglob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def find_ocr_for_crawler(crawler_path: Path) -> Optional[Path]:
    pattern = f"ocr_{crawler_path.stem}_*.json"
    return find_latest(pattern)


def load_json_list(path: Path) -> List[Dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path} is not a list json")
    return data


def normalize_key(note: Dict) -> Tuple[str, str]:
    return str(note.get("note_id", "")).strip(), str(note.get("url", "")).strip()


def align_records(crawler_notes: List[Dict], ocr_notes: List[Dict]) -> List[Dict]:
    ocr_map: Dict[Tuple[str, str], Dict] = {}
    ocr_by_id: Dict[str, Dict] = {}
    for o in ocr_notes:
        key = normalize_key(o)
        ocr_map[key] = o
        note_id = key[0]
        if note_id and note_id not in ocr_by_id:
            ocr_by_id[note_id] = o

    merged: List[Dict] = []
    for c in crawler_notes:
        key = normalize_key(c)
        o = ocr_map.get(key)
        if not o and key[0]:
            o = ocr_by_id.get(key[0])

        merged.append(
            {
                "note_id": c.get("note_id", ""),
                "url": c.get("url", ""),
                "title": c.get("title", ""),
                "content": c.get("content", ""),
                "author": c.get("author", ""),
                "publish_time": c.get("publish_time", ""),
                "images": c.get("images", []),
                "ocr_merged_text": (o or {}).get("ocr_merged_text", ""),
                "ocr_clean_text": (o or {}).get("ocr_clean_text", ""),
                "ocr_images": (o or {}).get("ocr_images", []),
            }
        )
    return merged


def split_publish_time(raw: str) -> Tuple[str, str]:
    raw = str(raw or "").strip()
    if not raw:
        return "", ""
    m = re.match(r"^(.*?)(?:\s+)([\u4e00-\u9fff]{2,20})$", raw)
    if not m:
        return raw, ""
    return m.group(1).strip(), m.group(2).strip()


def ensure_tables(conn, table_name: str) -> None:
    notes_table = table_name

    with conn.cursor() as cur:
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS `{notes_table}` (
              `id` BIGINT NOT NULL AUTO_INCREMENT,
              `note_id` VARCHAR(64) NOT NULL,
              `url` TEXT NOT NULL,
              `title` TEXT NULL,
              `content` LONGTEXT NULL,
              `author` VARCHAR(255) NULL,
              `publish_time_raw` VARCHAR(255) NULL,
              `publish_time_text` VARCHAR(255) NULL,
              `publish_region` VARCHAR(64) NULL,
              `images_json` LONGTEXT NULL,
              `ocr_merged_text` LONGTEXT NULL,
              `ocr_clean_text` LONGTEXT NULL,
              `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
              `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
              PRIMARY KEY (`id`),
              UNIQUE KEY `uk_note_id` (`note_id`),
              KEY `idx_publish_region` (`publish_region`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """
        )
    conn.commit()


def upsert_records(conn, records: List[Dict], table_name: str) -> None:
    notes_table = table_name

    note_sql = f"""
        INSERT INTO `{notes_table}`
        (`note_id`, `url`, `title`, `content`, `author`,
         `publish_time_raw`, `publish_time_text`, `publish_region`,
         `images_json`, `ocr_merged_text`, `ocr_clean_text`)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
          `url`=VALUES(`url`),
          `title`=VALUES(`title`),
          `content`=VALUES(`content`),
          `author`=VALUES(`author`),
          `publish_time_raw`=VALUES(`publish_time_raw`),
          `publish_time_text`=VALUES(`publish_time_text`),
          `publish_region`=VALUES(`publish_region`),
          `images_json`=VALUES(`images_json`),
          `ocr_merged_text`=VALUES(`ocr_merged_text`),
          `ocr_clean_text`=VALUES(`ocr_clean_text`);
    """

    with conn.cursor() as cur:
        for r in records:
            publish_time_raw = r.get("publish_time", "")
            publish_time_text, publish_region = split_publish_time(publish_time_raw)
            cur.execute(
                note_sql,
                (
                    r.get("note_id", ""),
                    r.get("url", ""),
                    r.get("title", ""),
                    r.get("content", ""),
                    r.get("author", ""),
                    publish_time_raw,
                    publish_time_text,
                    publish_region,
                    json.dumps(r.get("images", []), ensure_ascii=False),
                    r.get("ocr_merged_text", ""),
                    r.get("ocr_clean_text", ""),
                ),
            )
    conn.commit()


def parse_args() -> argparse.Namespace:
    bootstrap = argparse.ArgumentParser(add_help=False)
    bootstrap.add_argument("--env-file", default=".env")
    bootstrap_args, _ = bootstrap.parse_known_args()
    load_env_file(Path(bootstrap_args.env_file))

    p = argparse.ArgumentParser(description="Align crawler and OCR json, then save to MySQL.")
    p.add_argument("--env-file", default=bootstrap_args.env_file)
    p.add_argument("--crawler-json", default="", help="Path to xhs_*.json")
    p.add_argument("--ocr-json", default="", help="Path to ocr_xhs_*.json")
    p.add_argument("--host", default=os.getenv("MYSQL_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=env_int("MYSQL_PORT", 3306))
    p.add_argument("--user", default=os.getenv("MYSQL_USER", "root"))
    p.add_argument("--password", default=os.getenv("MYSQL_PASSWORD", ""))
    p.add_argument("--database", default=os.getenv("MYSQL_DATABASE", ""))
    p.add_argument("--table-name", default=os.getenv("SOURCE_TABLE", "raw_posts"))
    return p.parse_args()


def main() -> None:
    args = parse_args()
    if not args.database:
        raise RuntimeError("Missing MYSQL_DATABASE in .env or --database")

    crawler_path = Path(args.crawler_json) if args.crawler_json else find_latest("xhs_*.json")
    if not crawler_path or not crawler_path.exists():
        raise FileNotFoundError("Crawler json not found. Use --crawler-json.")

    ocr_path = Path(args.ocr_json) if args.ocr_json else find_ocr_for_crawler(crawler_path)
    if not ocr_path or not ocr_path.exists():
        raise FileNotFoundError("OCR json not found. Use --ocr-json.")

    print(f"[LOAD] crawler={crawler_path}")
    print(f"[LOAD] ocr={ocr_path}")
    crawler_notes = load_json_list(crawler_path)
    ocr_notes = load_json_list(ocr_path)
    merged = align_records(crawler_notes, ocr_notes)
    print(f"[ALIGN] crawler={len(crawler_notes)} ocr={len(ocr_notes)} merged={len(merged)}")

    conn = pymysql.connect(
        host=args.host,
        port=args.port,
        user=args.user,
        password=args.password,
        database=args.database,
        charset="utf8mb4",
        autocommit=False,
    )
    try:
        ensure_tables(conn, args.table_name)
        upsert_records(conn, merged, args.table_name)
        print("[DONE] Saved to MySQL successfully.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
