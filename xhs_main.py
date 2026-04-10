import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests


def run_step(cmd, required: bool = True):
    print(f"[RUN] {' '.join(cmd)}")
    completed = subprocess.run(cmd, check=False)
    if completed.returncode != 0 and required:
        raise SystemExit(completed.returncode)
    if completed.returncode != 0 and not required:
        print(f"[WARN] step failed but ignored: {' '.join(cmd)}")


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


def preflight_checks(root: Path) -> None:
    load_env_file(root / ".env")

    required_env = [
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_USER",
        "MYSQL_PASSWORD",
        "MYSQL_DATABASE",
        "SILICONFLOW_API_KEY",
    ]
    missing = [k for k in required_env if not os.getenv(k, "").strip()]
    if missing:
        raise SystemExit(f"[PREFLIGHT] Missing env: {', '.join(missing)}")

    mysql_host = os.getenv("MYSQL_HOST", "127.0.0.1").strip()
    mysql_port = int(os.getenv("MYSQL_PORT", "3306").strip())
    sf_host = "api.siliconflow.cn"

    try:
        socket.getaddrinfo(sf_host, 443)
    except Exception as e:
        raise SystemExit(f"[PREFLIGHT] DNS failed for {sf_host}: {e}")

    try:
        socket.getaddrinfo(mysql_host, mysql_port)
    except Exception as e:
        raise SystemExit(f"[PREFLIGHT] DNS failed for MySQL host {mysql_host}: {e}")

    api_key = os.getenv("SILICONFLOW_API_KEY", "").strip()
    try:
        r = requests.get(
            "https://api.siliconflow.cn/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=12,
        )
        if r.status_code >= 500:
            raise SystemExit(f"[PREFLIGHT] SiliconFlow server error: {r.status_code}")
        if r.status_code in (401, 403):
            raise SystemExit(f"[PREFLIGHT] SiliconFlow auth failed: {r.status_code}")
    except requests.RequestException as e:
        raise SystemExit(f"[PREFLIGHT] SiliconFlow connectivity failed: {e}")

    print("[PREFLIGHT] OK: env, DNS, and network checks passed.")


def ensure_ocr_file(py: str, root: Path, crawler_json: Path) -> Path:
    out_dir = crawler_json.parent
    max_retries = 3
    for attempt in range(1, max_retries + 1):
        print(f"[PIPELINE] OCR -> {crawler_json.name} (attempt {attempt}/{max_retries})")
        out_path = out_dir / f"ocr_{crawler_json.stem}_{int(time.time())}.json"
        run_step(
            [
                py,
                str(root / "xhs_ocr.py"),
                "--input",
                str(crawler_json),
                "--output",
                str(out_path),
            ]
        )
        if out_path.exists():
            return out_path
        print(f"[WARN] OCR output missing after attempt {attempt}: {crawler_json.name}")
    raise SystemExit(f"[ERROR] Failed to generate OCR output for {crawler_json}")


def main() -> None:
    root = Path(__file__).resolve().parent
    py = sys.executable
    preflight_checks(root)
    run_start_ts = time.time()

    run_step([py, str(root / "xhs_clawer.py")])

    crawler_files = sorted(
        [
            p
            for p in (root / "output").rglob("xhs_*.json")
            if p.is_file()
            and not p.name.startswith("ocr_")
            and p.stat().st_mtime >= run_start_ts - 5
        ],
        key=lambda p: p.stat().st_mtime,
    )

    if not crawler_files:
        raise SystemExit(
            "[ERROR] No new crawler files generated in this run. "
            "Stop to avoid importing old files."
        )

    print(f"[PIPELINE] 本次待处理 crawler 文件数: {len(crawler_files)}")
    for crawler_json in crawler_files:
        if not crawler_json.exists():
            raise SystemExit(f"[ERROR] Missing crawler json in current run: {crawler_json}")

        ocr_json = ensure_ocr_file(py, root, crawler_json)

        print(f"[PIPELINE] MYSQL -> {crawler_json.name} + {ocr_json.name}")
        run_step(
            [
                py,
                str(root / "xhs_to_mysql.py"),
                "--crawler-json",
                str(crawler_json),
                "--ocr-json",
                str(ocr_json),
            ]
        )

    run_step([py, str(root / "xhs_keep_decider.py")], required=False)

    print("[DONE] Pipeline finished.")


if __name__ == "__main__":
    main()
