# 小红书抓取与筛选流水线

[返回首页](./README.md) | [English](./README.en.md)

这是一个用于小红书内容抓取、OCR 识别、AI 筛选和 MySQL 入库的本地流水线项目。

## 项目包含什么

- `xhs_clawer.py`：使用 Playwright 抓取小红书搜索结果和详情内容
- `xhs_ocr.py`：对抓取图片执行 OCR
- `xhs_to_mysql.py`：把抓取结果和 OCR 结果合并后写入 MySQL
- `xhs_keep_decider.py`：调用 SiliconFlow 模型判断内容是否保留
- `xhs_main.py`：串联整个流程的主入口

## 依赖环境

- Python 3.13+
- MySQL
- Chromium / Playwright
- PaddleOCR 运行环境
- SiliconFlow API Key

## 安装

推荐使用 `uv`：

```bash
uv sync
uv run playwright install chromium
```

## 配置

先复制环境变量模板：

```bash
copy .env.example .env
```

然后填写以下配置：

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

## 运行方式

执行完整流水线：

```bash
uv run python xhs_main.py
```

也可以分步执行：

```bash
uv run python xhs_clawer.py
uv run python xhs_ocr.py
uv run python xhs_to_mysql.py
uv run python xhs_keep_decider.py
```

## 目录说明

- `prompts/`：AI 筛选提示词
- `output/`：抓取结果和 OCR 结果
- `xhs_profile/`：浏览器持久化用户数据目录

## 上传 GitHub 前已处理

- `.env` 不会被提交
- `output/` 和 `xhs_profile/` 不会被提交
- 虚拟环境、缓存和 IDE 文件已加入忽略规则
- README 已补齐项目说明和使用方式

## 注意事项

- `xhs_profile/` 可能包含登录状态、Cookies 和浏览器本地数据，严禁公开上传
- `output/` 可能包含抓取内容、图片链接和 OCR 文本，公开前应谨慎处理
- 请确保你的抓取和使用方式符合目标平台规则与适用法律
