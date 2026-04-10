# Redbook Crawler Pipeline

[Home](./README.md) | [中文](./README.zh-CN.md)

This project is a local pipeline for Xiaohongshu crawling, OCR extraction, AI-based filtering, and MySQL ingestion.

## What's Included

- `xhs_clawer.py`: uses Playwright to crawl Xiaohongshu search results and post details
- `xhs_ocr.py`: runs OCR on downloaded post images
- `xhs_to_mysql.py`: merges crawler and OCR output, then writes records to MySQL
- `xhs_keep_decider.py`: calls a SiliconFlow model to decide whether a post should be kept
- `xhs_main.py`: orchestrates the full pipeline

## Requirements

- Python 3.13+
- MySQL
- Chromium / Playwright
- PaddleOCR runtime dependencies
- A SiliconFlow API key

## Installation

Using `uv` is recommended:

```bash
uv sync
uv run playwright install chromium
```

## Configuration

Create a local environment file first:

```bash
copy .env.example .env
```

Then fill in your values:

```env
SILICONFLOW_API_KEY=your_api_key
SILICONFLOW_CHAT_MODEL=Qwen/Qwen3-8B
KEEP_THRESHOLD=0.58

MYSQL_HOST=127.0.0.1
MYSQL_PORT=3306
MYSQL_USER=root
MYSQL_PASSWORD=your_mysql_password
MYSQL_DATABASE=xhs_data

SOURCE_TABLE=raw_posts
TARGET_TABLE=final_posts

DECIDER_LIMIT=0
DECIDER_BATCH_SIZE=1
PROMPT_FILE=prompts/keep_prompt.txt
```

## Run

Run the full pipeline:

```bash
uv run python xhs_main.py
```

You can also run each step separately:

```bash
uv run python xhs_clawer.py
uv run python xhs_ocr.py
uv run python xhs_to_mysql.py
uv run python xhs_keep_decider.py
```

## Directories

- `prompts/`: prompts used for AI filtering
- `output/`: crawler and OCR output files
- `xhs_profile/`: persistent browser profile data

## GitHub Safety Notes

- `.env` is excluded from Git
- `output/` and `xhs_profile/` are excluded from Git
- virtual environments, caches, and IDE files are ignored
- the repository README now documents setup and usage

## Important Notes

- `xhs_profile/` may contain login state, cookies, and browser-local data, so it should never be uploaded publicly
- `output/` may contain scraped content, image URLs, and OCR text, so review it carefully before sharing
- Make sure your crawling and downstream usage comply with platform rules and applicable laws
