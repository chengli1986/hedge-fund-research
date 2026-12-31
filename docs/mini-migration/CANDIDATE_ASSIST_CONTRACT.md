# Mini 代办（gmia-candidate-assist）数据约定

配合任务书 `DISCOVERY-FALLBACK.md` §4.1–§4.2（第 1 期）。本文件只写两台机器之间的字段，设计和理由以任务书为准。

## 1. 候选上的字段（只由 EC2 发现链写，随 03:20 快照到 Mini）

```json
"access_block": {
  "stage": "discover|screen|entrypoint|agent|backfill",
  "http_status": 403,            // 429；200 表示拦截页；未知为 null
  "block_title": null,           // 拦截页标题，或 null
  "url": "https://…",            // 被拦的那个网址
  "at": "2026-12-31T09:05:00+08:00",
  "mini_exhausted": true,         // 可选：Mini 已试满 3 晚，这一步不再派单
  "mini_result": {"run_id": "…", "outcome": "answered", "at": "…"}  // 可选：Mini 的结果已用上、请求已关；块保留到 EC2 自己成功
},
"mini_request": {
  "id": "<candidate_id>:<stage>:<requested_at>",
  "kind": "page|article_texts",
  "stage": "discover|screen|entrypoint|agent|backfill",
  "urls": ["https://…"],          // page：discover=首页，screen/entrypoint=研究页；article_texts=研究页
  "requested_at": "…+08:00",
  "attempts": 0,                   // EC2 按北京业务日计
  "counted_days": [],              // 已计过的北京日期，同一天只计一次
  "result": {"run_id": "…", "dir": "…"}   // 可选：article_texts 有结果、等代理打分时由 EC2 写
}
```

一家候选同时只挂一个 `mini_request`。Mini 只读这些字段，从不写候选文件。

## 2. Mini 送回的 `assist.json`（report 通道，任务名 `gmia-candidate-assist`）

```json
{
  "schema": 1,
  "snapshot_id": "S20261231-01",
  "assist_date": "2026-12-31",      // Mini 运行时的北京日期
  "stale": false,                    // 快照日期 ≠ assist_date：true，且 requests 为空，没有访问任何网站
  "started_at": "…", "finished_at": "…",
  "navigations": 7, "max_navigations": 30, "budget_s": 1500,
  "stopped": null,                   // 提前停下的原因：navigations | budget | attachments
  "requests": [ {
    "candidate_id": "blackstone",
    "request_id": "blackstone:backfill:…",   // 原样带回
    "kind": "page", "stage": "screen",
    "outcome": "answered|blocked|error|too_large|not_run",
    "pages": [ PAGE, … ],             // page：第 1 个是 urls[0]；entrypoint 另有最多 5 个导航页
    "index": PAGE,                    // article_texts：研究页
    "links": [{"url": "…", "title": "…", "date": "…"}],     // article_texts：研究页上带日期的同站链接
    "articles": [ ARTICLE, … ]        // article_texts：最多 2 篇
  } ]
}
```

`PAGE`：

```json
{"url": "请求的网址", "role": "main|nav", "final_url": "…", "http_status": 200,
 "content_type": "text/html; charset=utf-8", "title": "…", "block_title": "",
 "redirects": [{"status": 301, "url": "跳转前的网址"}],
 "body_file": "files/<candidate_id>/p0.html", "bytes": 12345,
 "too_large": false, "error": null}
```

`ARTICLE`：`{"url", "title", "date", "http_status", "block_title", "text_file": "files/<candidate_id>/a0.txt", "chars", "too_large", "error"}`

### outcome 的判法（按 `pages[0]` 或 `index`）
- `blocked`：403、429，或标题是拦截页（词表 `gmia_browser_fetch._BLOCK_TITLES`）。
- `error`：超时、连不上、5xx。
- `too_large`：主文档超过 4 MiB（不送，不截断）。
- `answered`：其余有 HTTP 响应的情况（含 404 等）；EC2 照原来那一步的规则判。
- `not_run`：因为导航数、预算或附件上限，没有轮到。EC2 不计这一晚。

### 上限
- 每晚最多 30 次导航、1500 秒；每个网址每晚最多一次，不重试。
- 单个附件 ≤ 4 MiB；一次合计 ≤ 28 MiB、≤ 100 个文件（接收端 32 MiB、200 个）。每个请求开始前按最坏情况核对：页面每次导航算一个 4 MiB 文件，文章正文算 12 KB（3000 字）；放不下就从这个请求起整晚 `not_run`，按顺序停。
- 同一请求里导航页或文章被拒，这家当晚不再开后面的页。带 `result` 的请求（等代理打分）不再打开。
- 顺序：`trial`（第 2 期）→ `backfill` → 其余按 `requested_at` 从早到晚。

## 3. EC2 收存与使用
- 07:50 `handoff_reports.py` 收当前 live epoch 的回执，原样放进 `data/candidate-assist/<run_id>/`（不进 git），按 run id 只处理一次。
- 09:03 发现链第一步 `scripts/apply_candidate_assist.py`：按 `request_id` 对结果；`answered` 交给原来那一步的「判定＋写入」函数（`via: "mini"`）；`article_texts` 写 `mini_request.result` 留给代理；其余按北京日期计一晚，满 3 晚撤单并写 `mini_exhausted`。
  - 状态文件 `data/candidate-assist/state.json`：`applied`（已用过的 run id，每个只用一次）、`nights`（北京日期 → `ok` 或 `stale`）。
  - 每次的小结 `data/candidate-assist/last-apply.json`（`date`、`applied`、`counted`、`late`、`overdue`），邮件「Mini 代办」段读它。
  - `overdue`：有请求等了 3 晚以上，且最近 3 个北京日期都没有 `ok` 的回执（没有回执或只有快照过期），邮件标红；不计数、不撤单。
  - Mini 的页面交给原函数时出错，按「这晚没成」计一晚（`outcome: error`），不让这家卡住。
- 发现代理：`scripts/candidate_block.py record|show|close`（手册「Refused sites」一节），代理不手改这两个字段。
- 回填：`scripts/backfill_access_block.py --apply`，6 家，`stage: backfill`，不改 `status`。
