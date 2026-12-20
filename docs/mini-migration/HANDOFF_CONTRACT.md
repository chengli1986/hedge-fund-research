# GMIA EC2 ↔ Mac Mini 交接契约（format 1）

配套任务书：`docs/mini-migration/TASKBOOK.md`（以它为准）。本文件写死两台机器之间传什么、怎么传、EC2 怎么判，供 Mini 侧 T7–T9 开发照做。EC2 侧代码：`handoff_export.py`（T5）、`handoff_import.py`（T4）、`scripts/gmia-handoff-receive.py`（T6）、`handoff_reports.py` 与监控改动（T10）。

## 1. 通道（T6）

- EC2 `~/.ssh/authorized_keys` 里一把 GMIA 专用钥匙（用户本人登记，§8-2）：
  `restrict,command="/usr/bin/python3 -I /home/ubuntu/hedge-fund-research/scripts/gmia-handoff-receive.py" ssh-ed25519 … gmia-mini`
- Mini 用 `ssh -i <专用钥匙> ubuntu@<EC2> '<命令>'` 调用；命令必须逐字是下表之一，否则 `REFUSED`。

| 命令 | 标准输入 | 标准输出 |
|---|---|---|
| `snapshot-latest` | — | 最新就绪快照 ID（一行） |
| `snapshot-get <快照ID>` | — | 该快照目录的 tar |
| `content-get` | JSON 列表，`<16位十六进制>.txt`，≤5000 个 | 这些 `content/` 文件的 tar（EC2 上不存在的跳过） |
| `batch-put <批次ID>` | 一个批次目录的 tar | 末行 `OK …` / `ACK imported|disabled`（已判，可删本地副本）/ `REFUSED: 原因` |
| `report-put <任务> <运行ID>` | 一个任务回执包的 tar（必须含 `receipt.json`） | 末行 `OK …` / `REFUSED: …` |
| `acks-get` | — | 所有确认，每行一个 JSON |

上传限制：只收普通文件和目录，名字为相对路径、不含 `..`、无链接；批次 ≤256 MB/2 万个文件，回执包 ≤32 MB/200 个文件。

## 2. 快照（EC2 → Mini，每晚 03:20 BJT）

目录 `S<YYYYMMDD>-<NN>/`（EC2 业务日期＋当日序号；**批次新旧只按它排，不用 Mini 时钟**）：

| 文件 | 内容 |
|---|---|
| `articles.jsonl` | 文章库原样字节 |
| `sources.json` | EC2 当前生效的 `config/sources.json`（Mini **只用这份**，不从 GitHub 取源配置） |
| `entrypoints.json` | `config/entrypoints.json` |
| `inspection_state.json` | `config/inspection_state.json`（有则带） |
| `fund_candidates.json` | `config/fund_candidates.json`（有则带）：健康探针 `--include-validated` 读它；Mini 放到工作目录 `config/`，不用 git 版本 |
| `ab-gate.jsonl` | `data/ab-gate.jsonl`（**总是带**，EC2 还没有时为空文件）：A/B 闸门历史；Mini 每次跑前放到工作目录 `data/`，跑完只回传本次新追加的行，自己不长期保留历史 |
| `msci-form-pause.json` | `data/msci-form-pause.json`（有则带）：EC2 设下的 MSCI 表单暂停；Mini 若其 `until` 晚于本地标记就覆盖本地（§4.8a 继承对方未到期的暂停） |
| `audit-baseline/*.txt` | 正文周审已接受基线 |
| `content-manifest.json` | `{文件名: sha256}`，EC2 `content/*.txt` 全量清单 |
| `pending-content.json` | EC2 判定的待抓正文 ID（仅提示，Mini 在 Stage 1/1b 后自行重算） |
| `manifest.json` | `snapshot_id`、`epoch`、`purpose`（shadow/live）、各文件 sha256 与字节数 |
| `READY` | `manifest.json` 的 sha256，最后写 |

Mini 取快照：下到临时目录 → 校验 READY 与每个文件 sha256 → 再换入工作目录。正文镜像：按 `content-manifest.json` 删多余、用 `content-get` 补缺和补 sha 不符的，取回后再核 sha256（不符的下一晚再取）。

## 3. 批次（Mini → EC2）

批次 ID：`B-<快照ID>-<main|recovery>-<NN>`。`main`＝当晚主管线前段；`recovery`＝上一轮中断后封存的补收批次（§4.5 r4-04）。目录：

```
manifest.json   {"format":1,"batch_id","kind","snapshot_id","epoch","purpose","mini_code_sha",
                 "started_at","finished_at","stage_status":{"stage0":rc,"stage1":rc,"stage1b":rc,"stage2":rc},
                 "files":{"<相对路径>":{"sha256":"…","lines":n(仅 results.jsonl)}}}
results.jsonl   每篇文章一行（见下）
content/<id>.txt  本轮新写的正文
side/inspection_state.json         可选：Stage 1 的巡检状态
side/entrypoint-validation.json    可选：入口检查结果
side/content-failures.jsonl        可选：本轮 Stage 2 新增的失败流水行
side/refine-dates.jsonl            可选：本轮 Stage 1b 新增的报告行
DONE            manifest.json 的 sha256（最后写）
```

`epoch`、`purpose` 照抄所用快照的。目录里除 `manifest.json`、`DONE` 外，每个文件都必须列在 `files` 里，不许多也不许少。

### results.jsonl 每行

字段组（整组回传，整组应用）：

- 正文组：`content_status content_path content_attempts content_failure content_retry_after content_permafailed_at`
- 日期组：`date date_listed date_basis date_fetch_errors`

**已存文章**（快照里就有的 ID）：
```json
{"op":"update","id":"<16hex>",
 "base":{该文章在快照里的两组字段，缺的就不写},
 "after":{本轮结束时的两组字段，缺的就不写（＝要清空）},
 "content":{"file":"content/<id>.txt","sha256":"…"}   // 本轮写了正文才带
}
```
`base`/`after` 只能出现上面两组字段；本轮没动的文章不必写。附不附正文只看一条规则（与 §4 相同，T11 r2-03）：`after.content_status` 是 `ok`/`metadata_only` 且正文组与 `base` 不同 → 必须带 `content`，`content_path` 必须是 `content/<id>.txt`；其余情况（失败、permafail、正文组没变）**不许**带 `content`，失败结果可以原样保留 `base` 里的旧 `content_path`。

**新文章**：
```json
{"op":"new","id":"<Mini 算出的 ID>",
 "listing":{"url","title","date","date_raw",另带 summary/category/gsam_summary（有则带）},   // Stage 1 看到的列表项原样
 "row":{完整新行：id source_id source_name title url date_raw fetched_at summarized summary category gsam_summary ＋两组字段},
 "content":{…同上，可选}}
```
`row` 不许有摘要、分析、标签等其他字段。

## 4. EC2 怎么判（T4）

- 校验不过（缺 DONE、sha 不符、多/少文件、链接、越界字段、快照不是本机签发、epoch/purpose 与快照不符）→ 不导入、移到 `quarantine/rejected/`、确认 `rejected`、告警；Mini 应在下一晚**用同一 ID 重推**。
- 快照为影子或旧期号、或 EC2 不在 live → 确认 `disabled`，不导入；Mini 停止重推并清理。
- 新 ID：EC2 在锁内用 Stage 1 同一套判重（`fetch_articles.classify_listing_article`）对最新库再判一次；判为重复就不入库；EC2 可能换一个最终 ID（正文路径随之改）。
- 已存文章，每组：当前值＝base → 应用；当前值＝after → 已应用；当前值是之前导入写的 → 只有更好（ok > metadata_only > failed/permafail）或同级但快照更新才应用；其他（EC2 自己在快照后改过）→ 保留 EC2 值、记冲突。
- 成功结果必须带正文（T11 r1-05/07）：`after.content_status` 为 `ok`/`metadata_only` 且与 `base` 不同，就必须附 `content/<id>.txt`，`content.sha256` 与 manifest 一致，否则整包 `rejected`。失败结果（failed/permafail）**不附**正文，可以原样带回 `base` 里的旧 `content_path`（Stage 3 判失败时不清路径）。
- 结构不对（类型错、缺字段、side 文件不能解析、出现 manifest 以外的文件或 `content/`、`side/` 以外的路径）一律整包 `rejected`，不会挡住别的批次。
- 每个批次（含 recovery）的 manifest 必须写 `stage_status`，其中 `stage1`、`stage2` 是整数退出码，否则整包 `rejected`（T11 r2-02）；`listing` 与 `row` 里的标题、日期等文字字段必须是字符串或缺省。
- 当夜主批次 `stage_status` 里 stage1 或 stage2 非 0（§4.3）→ 不导入、确认 `disabled`、告警；同快照的 `recovery` 与更早快照的迟到批次照常导入。
- 正文文件：同名已存在且内容不同，只有 EC2 该行是 failed/permafail/无正文、或是没有任何行引用的孤立文件（且库完整可读）才替换（旧文件进 `quarantine/content/`）；否则该篇正文组不提交、记冲突。
- 确认（`acks-get`）：`imported`（含重放时重发）、`disabled`、`rejected`。Mini 收到 `imported`/`disabled` 才删本地批次；没收到确认的每晚重推。

## 5. 任务回执（Mini → EC2，`report-put`）

任务名：`gmia-fetch`（主管线前段）、`gmia-nightly-test`、`gmia-fetcher-health`、`gmia-content-audit`、`gmia-ab-gate`。运行 ID：`YYYYMMDDTHHMMSSZ`（UTC 开始时刻）。包里必须有：

```json
receipt.json  {"task","run_id","started_at","finished_at"(ISO，带时区),"exit_code":int,"timed_out":bool,"mini_code_sha",
               "purpose":"live"|"shadow","epoch":int}
```
`purpose`/`epoch` 照抄本次所用快照的 manifest（没用快照的任务取当晚最新快照的）。EC2 只认 `purpose=live` 且 `epoch` 等于当前期号的回执：影子期和旧期号的回执只存档，不装基线、不发信、不算存活（T11 r1-17）。

接收端在回 `OK` 前核对：回执 9 个字段齐全、类型对（`exit_code` 整数、`timed_out` 布尔、时间带时区）、`task`/`run_id` 与命令一致；附件须是普通文件；`site-probe.json` 的 `per_source`/`per_candidate` 是对象、`runtime_s` 是数字；成功（`exit_code=0` 且未超时）的运行必须带下表的附件，否则 `REFUSED`，Mini 修好后用**新的运行 ID** 重推（T11 r1-18）。

另按任务带：

| 任务 | 附带文件 | EC2 用途 |
|---|---|---|
| gmia-fetcher-health | `site-probe.json`：`scripts/gmia-fetcher-health.py --site-only <目录> --include-validated` 的输出（要带 `--include-validated`，否则候选一个都不探，T11 r1-20）；`per_source` 必须是对象 | EC2 `gmia-fetcher-health.py --from-mini --email` 读它、做库侧检查、管状态、发信 |
| gmia-content-audit | 例行周审：`content-audit-*.json`（`content_audit.py --report-dir` 的报告），可同时带 `baseline/*.txt`；人工 `--accept`：只带 `baseline/*.txt`（`--accept` 不出报告，T11 r1-23）。两者至少有一 | `handoff_reports.py` 存档、装基线、有告警时代发邮件 |
| gmia-ab-gate | `ab-gate.jsonl`：本次 `compare_fetchers.py` 追加的行 | `handoff_reports.py` 追加到 `data/ab-gate.jsonl`（健康页读） |
| gmia-fetch / gmia-nightly-test | 只要回执 | 存活审计按回执巡检 |

存活审计（05:02 BJT）在 live 模式下检查每个任务最新回执：超过周期（每日 1.5 天、每周 8 天）没有 → STALE（切 live 后还没到第一次的周任务不算）；非零退出或超时 → BAIL；连续 2 晚没有导入成功的批次 → BAIL（升级；按日历日数，当晚导入根本没跑也算一晚）。

## 6. Mini 运行环境（T7–T9 要做到）

- 所有迁到 Mini 的入口设 `GMIA_RUN_ENV=mini`（`known_block_env` 判定用，§4.8b）。
- §4.2 合规模式：不设 UA、视口、`storage_state`、init script；Playwright `launch(headless=False)`；遇挑战页/验证码停止该源并记录。功能性 Referer 与区域 Cookie 保留（§8-1）。
- 中断恢复（§4.5）：每轮工作目录带快照 ID；下一轮先把已逐源完整保存的成果封成 `recovery` 批次再开新一轮；半包不回传。

## 7. EC2 启停（都要用户当次同意）

- `python3 handoff_import.py --set-mode shadow|live|off`：每次切换开新期号；`--status` 查看。
- 影子期：EC2 crontab 加 `gmia-handoff-export`（03:20 BJT）和 `gmia-handoff-import`（04:25 BJT，`python3 handoff_import.py`：非 live 时只把批次移进 `shadow/` 并确认 `disabled`，不碰文章库，返回 0；T11 r1-14）。原 gmia-daily 不动。
- 正式切换，按顺序（T11 r1-15）；切换时间请避开北京时间 03:20～07:20（当晚影子快照会让首个周任务回执不被承认，T11 r3-3）：
  1. 在 EC2 crontab 注释掉原 gmia-daily（以及 `gmia-handoff-import`）；
  2. 等正在跑的 gmia-daily 结束：`flock /tmp/cron-locks/gmia-daily.lock true`（与 cron 包装同一把锁；拿到即表示没有在跑）；
  3. `--set-mode live`；
  4. 加新行：gmia-daily = `run_pipeline.sh --from-mini`（04:25 BJT）、`gmia-fetcher-health --from-mini --email`（排在 Mini 探针回传之后）、`gmia-handoff-reports`（`handoff_reports.py`，每天一次）；删 `gmia-nightly-test`、`gmia-content-audit`、`gmia-ab-gate`。
- 回退（§4.10），按顺序（T11 r2-05/06）：
  1. 在 Mini 上卸下 GMIA 的全部 launchd 任务，并确认没有在跑的 GMIA 进程（含 MSCI 表单路径）；Mini 动作由用户在 Mini 会话批准；
  2. 在 EC2 注释掉 `gmia-daily --from-mini`、`gmia-fetcher-health --from-mini`、`gmia-handoff-reports`、`gmia-handoff-export`，并等 `flock /tmp/cron-locks/gmia-daily.lock true`；
  3. `--set-mode off`（会等正在跑的导入和周报处理结束；旧期号批次此后一律 `disabled`）；
  4. 跑一次 `python3 handoff_import.py`：把 `incoming/` 里剩下的批次判为 `disabled` 并移进隔离区（返回 6 属正常）；
  5. 恢复原 crontab，**恢复的每一行 GMIA 任务都加 `GMIA_COMPLIANT=1`**（由 Mini 侧 T7 实现）。合规开关合并进 main 之前，「恢复原 crontab」不算可执行的回退：原入口带固定 UA，违反 §4.10 底线。
