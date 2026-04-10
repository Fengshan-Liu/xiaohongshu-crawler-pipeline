import argparse
import inspect
import json
import os
import re
import time
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Stabilize Paddle CPU runtime on some Windows builds.
os.environ.setdefault("FLAGS_enable_pir_api", "0")
os.environ.setdefault("FLAGS_use_mkldnn", "0")

import numpy as np
import requests
from paddleocr import PaddleOCR
from PIL import Image


OUTPUT_BASE_DIR = Path("output")
OUTPUT_DIR = OUTPUT_BASE_DIR / time.strftime("%Y%m%d")


def load_notes(json_path: Path) -> List[Dict]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Input JSON must be a list of notes.")
    return data


def find_latest_crawl_json(output_dir: Path) -> Optional[Path]:
    candidates = sorted(
        (
            p
            for p in output_dir.rglob("xhs_*.json")
            if not p.name.startswith("ocr_") and p.is_file()
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def download_image(session: requests.Session, url: str, timeout: int) -> bytes:
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.content


def fix_cjk_ascii_spacing(text: str) -> str:
    # Add spaces between CJK and ASCII tokens.
    text = re.sub(r"([\u4e00-\u9fff])([A-Za-z0-9])", r"\1 \2", text)
    text = re.sub(r"([A-Za-z0-9])([\u4e00-\u9fff])", r"\1 \2", text)
    return text


def clean_line_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\u200b", " ").replace("\ufeff", " ")
    text = re.sub(r"[\t\r]+", " ", text)
    # Keep common Chinese/English punctuation and symbols, remove most noise chars.
    text = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9\s.,;:!?%()\-_/+&@#，。；：！？、（）【】《》“”‘’·…]", " ", text)
    text = fix_cjk_ascii_spacing(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def dedupe_lines(lines: List[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for line in lines:
        norm = re.sub(r"\s+", "", line).lower()
        if not norm:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        result.append(line)
    return result


def reorder_lines(lines: List[str]) -> List[str]:
    # If lines are numbered, reorder by the numeric prefix.
    numbered = []
    normal = []
    for line in lines:
        m = re.match(r"^\s*(\d{1,3})[\.、\-\)]\s*(.+)$", line)
        if m:
            numbered.append((int(m.group(1)), m.group(2).strip(), line))
        else:
            normal.append(line)
    if numbered and len(numbered) >= max(2, len(lines) // 2):
        numbered.sort(key=lambda x: x[0])
        return [x[2] for x in numbered] + normal
    return lines


def clean_ocr_block(texts: List[str]) -> str:
    cleaned = [clean_line_text(x) for x in texts]
    cleaned = [x for x in cleaned if x]
    cleaned = dedupe_lines(cleaned)
    cleaned = reorder_lines(cleaned)
    return "\n".join(cleaned).strip()


def dedupe_blocks(blocks: List[str]) -> List[str]:
    seen = set()
    result: List[str] = []
    for block in blocks:
        norm = re.sub(r"\W+", "", block).lower()
        if not norm:
            continue
        if norm in seen:
            continue
        seen.add(norm)
        result.append(block)
    return result


def create_ocr_engine() -> PaddleOCR:
    base_kwargs = {"lang": "ch", "use_angle_cls": True, "show_log": False}
    optional_kwargs = {"ocr_version": "PP-OCRv4", "enable_mkldnn": False, "use_gpu": False}

    # Keep only kwargs supported by the installed paddleocr version.
    try:
        sig = inspect.signature(PaddleOCR.__init__)
        supported = set(sig.parameters.keys())
    except Exception:
        supported = set()

    kwargs = dict(base_kwargs)
    if supported:
        for k, v in optional_kwargs.items():
            if k in supported:
                kwargs[k] = v
    else:
        kwargs.update(optional_kwargs)

    # Fallback strategy across inconsistent versions.
    for candidate in (
        kwargs,
        {"lang": "ch", "use_angle_cls": True},
        {"lang": "ch"},
    ):
        try:
            return PaddleOCR(**candidate)
        except Exception:
            continue

    # Last try: plain constructor, let version defaults decide.
    return PaddleOCR()


def ocr_image(ocr_engine: PaddleOCR, image_bytes: bytes) -> Tuple[List[str], float]:
    image = Image.open(BytesIO(image_bytes)).convert("RGB")
    np_img = np.array(image)
    try:
        # Newer paddleocr versions may not accept cls argument.
        result = ocr_engine.ocr(np_img)
    except TypeError:
        result = ocr_engine.ocr(np_img, cls=True)
    except AttributeError:
        # Some versions expose predict() as primary API.
        result = ocr_engine.predict(np_img)

    if not result:
        return [], 0.0

    texts: List[str] = []
    scores: List[float] = []
    candidate_rows = []
    if isinstance(result, list):
        # Classic format: [[ [box, [text, score]], ... ]]
        if result and isinstance(result[0], list):
            candidate_rows = result[0]
        else:
            candidate_rows = result
    else:
        candidate_rows = [result]

    for row in candidate_rows:
        # format A: [box_points, [text, score]]
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            text_info = row[1]
            if isinstance(text_info, (list, tuple)) and len(text_info) >= 2:
                text = str(text_info[0]).strip()
                if text:
                    texts.append(text)
                try:
                    scores.append(float(text_info[1]))
                except Exception:
                    pass
                continue

        # format B: {"rec_texts": [...], "rec_scores": [...]}
        if isinstance(row, dict):
            rec_texts = row.get("rec_texts") or []
            rec_scores = row.get("rec_scores") or []
            if isinstance(rec_texts, list):
                for t in rec_texts:
                    t = str(t).strip()
                    if t:
                        texts.append(t)
            if isinstance(rec_scores, list):
                for s in rec_scores:
                    try:
                        scores.append(float(s))
                    except Exception:
                        pass

    if not scores:
        return texts, 0.0
    return texts, sum(scores) / len(scores)


def build_output_path(input_path: Path, output_path: Optional[str]) -> Path:
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        return out
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    return OUTPUT_DIR / f"ocr_{input_path.stem}_{ts}.json"


def process_notes(
    notes: List[Dict],
    timeout: int,
    max_notes: Optional[int],
    max_images_per_note: Optional[int],
) -> List[Dict]:
    ocr_engine = create_ocr_engine()
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/130.0.0.0 Safari/537.36"
            )
        }
    )

    total = len(notes) if max_notes is None else min(len(notes), max_notes)
    output: List[Dict] = []

    for idx, note in enumerate(notes[:total], start=1):
        note_images = note.get("images") or []
        if not isinstance(note_images, list):
            note_images = []
        if max_images_per_note is not None:
            note_images = note_images[:max_images_per_note]

        image_results = []
        merged_text_parts: List[str] = []

        print(f"[OCR] {idx}/{total} note_id={note.get('note_id', '')} images={len(note_images)}")
        for image_url in note_images:
            item = {
                "image_url": image_url,
                "texts": [],
                "full_text": "",
                "score_avg": 0.0,
                "error": "",
            }
            try:
                image_bytes = download_image(session, str(image_url), timeout=timeout)
                texts, score_avg = ocr_image(ocr_engine, image_bytes)
                item["texts"] = texts
                item["full_text"] = clean_ocr_block(texts)
                item["score_avg"] = score_avg
                if item["full_text"]:
                    merged_text_parts.append(item["full_text"])
            except Exception as e:
                item["error"] = str(e)
            image_results.append(item)

        merged_text_parts = dedupe_blocks(merged_text_parts)
        merged_text = "\n\n".join(merged_text_parts).strip()

        output.append(
            {
                "note_id": note.get("note_id", ""),
                "url": note.get("url", ""),
                "title": note.get("title", ""),
                "author": note.get("author", ""),
                "publish_time": note.get("publish_time", ""),
                "image_count": len(note_images),
                "ocr_images": image_results,
                "ocr_merged_text": merged_text,
                "ocr_clean_text": merged_text,
            }
        )

    return output


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="OCR images from xiaohongshu crawl JSON.")
    parser.add_argument(
        "--input",
        type=str,
        default="",
        help="Input crawl JSON path. Default: latest output/xhs_*.json",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="",
        help="Output OCR JSON path. Default: output/ocr_<input>_<ts>.json",
    )
    parser.add_argument("--timeout", type=int, default=20, help="HTTP timeout seconds")
    parser.add_argument("--max-notes", type=int, default=0, help="0 means no limit")
    parser.add_argument(
        "--max-images-per-note",
        type=int,
        default=0,
        help="0 means no limit",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    input_path = Path(args.input) if args.input else find_latest_crawl_json(OUTPUT_BASE_DIR)
    if not input_path or not input_path.exists():
        raise FileNotFoundError("No crawl JSON found. Use --input to specify one.")

    max_notes = None if args.max_notes <= 0 else args.max_notes
    max_images_per_note = None if args.max_images_per_note <= 0 else args.max_images_per_note

    notes = load_notes(input_path)
    print(f"[LOAD] input={input_path} notes={len(notes)}")
    ocr_output = process_notes(
        notes=notes,
        timeout=args.timeout,
        max_notes=max_notes,
        max_images_per_note=max_images_per_note,
    )

    output_path = build_output_path(input_path, args.output)
    output_path.write_text(
        json.dumps(ocr_output, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[SAVE] {output_path.resolve()}")


if __name__ == "__main__":
    main()
