# 影子期监测（T13 附件，小任务书 v0.1）

## §0 当前进度
- **12-20 用户改定（办法 2）：停做影子日报脚本（下文 v0.1–v0.3 作废，仅留作记录）。** 「Mini 任务跑没跑成功」由 Jobs 监控台（jobs.html，Air 每 30 分钟收集，只显示不提醒）看；出问题的邮件提醒改为：EC2 现有 `gmia_liveness_audit` 在 shadow 模式也检查 Mini 回执。逐源对比（§6.1 依据）不做常驻脚本，5 晚后由 MINI-WEBDEV 一次性出报告。
- 用户同意为办法 2 再送 Codex 审 1 轮（本件第 4 轮，用户当面同意）。部署（EC2 拉代码）须用户当次同意，由 ec2-health 操作；不加新 cron。

## v1.0 办法 2：liveness audit 在影子期也看 Mini 回执

**目标**：影子期 Mini 停了、任务没跑或出错、回执没交到 EC2，用户在 05:02 的巡检后收到邮件（Air 停了看不出：回执不经过 Air，sm4-05）（复用现有通道：`gmia-liveness-audit` 北京 05:02，有问题才发，同一问题 REMIND_DAYS 内不重发）。

**改动（只改 `scripts/gmia_liveness_audit.py`，约十几行，加测试）**：
1. `check_handoff`：模式为 `shadow` 时不再直接返回空，改为：读 `purpose=shadow` 且 `epoch`=当前的回执，用现有 `receipt_problems(receipts, now, since=enable.changed_at)` 判（规则与 live 完全一样：日任务 1.5 天内无回执 → STALE；最新回执 exit≠0 或超时 → BAIL；首次到期加 3 小时宽限）。告警名前缀用 `mini(shadow e<期号>):<task>`，与 live 的 `mini:<task>` 分开计提醒，新一期影子的问题不会被上一期已发的提醒压住（sm4-02）；回执的 `finished_at` 先统一成 UTC 再排序（sm4-04）。
2. 不查缺批次（`nights.json` 只在 live 记）；不改 live 分支；不改 `receipt_is_current`（导入与周报仍只认 live）。
3. 模式 `off`：照旧返回空。

**验收（离线测试）**：
- shadow 模式：本期 shadow 回执全部正常 → 无告警；某日任务最新回执 exit≠0 或 timed_out → BAIL；超过 1.5 天无回执 → STALE；切入 shadow 后首次到期前 → OK（不误报）；
- live 期号或旧期号的回执不被 shadow 检查采用，反之亦然；
- live 模式行为与改前一致（现有测试全过）；off 模式无输出。

**已知限制**：
- 任务完全没交回执，要到超过 1.5 天才报（第二天早上），与 live 同规则；回执交回但出错/超时当天 05:02 就报。
- Stage 0（入口检查）、1b（补日期）失败不改变 fetch 的退出码，回执上看不出。
- 批次被 EC2 拒收：由 `gmia-handoff-import` 退出 4 → EC2 cron-wrapper 即时告警覆盖，不在本改动内。
- 只看 05:02 时最新且在有效期内的回执：回执 05:02 之后才到、下次巡检前又被一次成功覆盖，这次失败不会发信（sm4-03）。健康探针最晚约 04:48 结束，正常不会碰到。
- 影子期若在北京 03:20–07:20 之间开启，当晚的周任务可能没有本期快照可用，首个周任务会误报 STALE 一次（sm4-01）。本期 12-20 15:00 开启，不受影响；以后重开影子期照交接契约避开这个时段。

**审核（用户同意加的 1 轮，sol high，508,520 tok）**：需修改，阻断 4 条。重判：sm4-02、sm4-04 是一两行的事，已在代码里修；sm4-01、sm4-03 按现在的情况碰不到，记为已知限制（上文）；sm4-05 是措辞问题，已改。审核到此为止，不再送审。
**测试**：`tests/test_liveness_shadow.py` 6 个用例；在旧代码上跑，5 个失败（另 1 个是 off/live 不变，本来就通过）；连同 test_handoff、test_liveness_audit 共 134 个全过（本机要临时套上 PR #9 里 live_guard 的 macOS 补丁才能跑，CI 在 Linux 上不受影响）。

---
## 以下为 v0.1–v0.3（已停做，仅记录）

### 原 §0 当前进度
- 12-20 用户定：做影子期监测，写小任务书并入现有计划，交 Codex 审，无阻断即开发（MINI-WEBDEV 起草，分支 `feat/shadow-monitor`，基于 main bf1ca8c）。
- v0.1 Codex 第 1 轮（sol high，803,755 tok）：需修改，阻断 9 条。v0.2 处理：多数按最小修法改口径；**砍掉自动判定 §6.1 四关**（sm1-09），日报只给每晚事实，四关由人看 5 晚日报判（处理表见 §8）。
- v0.2 Codex 第 2 轮（sol medium，372,840 tok）：需修改，阻断 6 条，全为口径/字段名，v0.3 逐条按最小修法改（§8）。
- v0.3 Codex 第 3 轮（上限，sol medium，385,158 tok）：需修改，阻断 2 条（sm3-01、sm3-02）。**按规则停审**（停审不等于通过，原结论照记），回任务书核对见 §8「第 3 轮」：2 条阻断都是一句话的判定口径，影响日报能否如实报异常，等用户定是否直接写进任务书并进入开发。部署与 EC2 crontab 须用户当次同意。

## §1 背景与目标
影子期（TASKBOOK §6.1，至少 5 晚）Mini 每晚抓取并交批次，EC2 只收进 `~/gmia-handoff/shadow/`、不导入，**也不告警**：`gmia_liveness_audit.check_handoff` 只在 live 模式看回执与缺批次。现在靠两个会话的人工核对，会话一关就没了。

目标：影子期每天早上**一封邮件**，告诉用户「昨晚 Mini 正常没有」，并列出 §6.1 判断要用的逐源事实。**脚本不替人判 §6.1 是否通过**。

用户能看到的：每天北京时间 05:05 左右收到「GMIA 影子期日报」，标题前缀 `[正常]` / `[异常]` / `[未核实]`；正文两段：
1. 运转：快照、批次、阶段、回执、拒收逐项 ✅/❌/未核实；
2. 逐源事实：每个源 EC2 与 Mini 当晚新增文章 ID 的双向差集、正文 ok 数；PIMCO、Rothschild、Cohen & Steers 三源 Mini 列表条数。

## §2 范围（做 / 不做）
**做（一个新脚本 `scripts/gmia_shadow_check.py` ＋ EC2 一条 cron）：**
- 先读 `state/enable.json`：模式不是 `shadow` → 什么都不做、退出 0（live 后由 liveness audit 接手，§4.7）。记下当前 `epoch`。
- 当晚 = `hc.business_date(now)`（北京日期）。
- **a. 当晚快照**：在 `outbox/snapshots/` 里找业务日为当晚、manifest `purpose=shadow`、`epoch`=当前、READY 内容等于 manifest sha256 的快照；多份取最新序号，其余列出。找不到 → 异常。
- **b. 当晚主批次**：只认目录名与 manifest `batch_id` 一致、`kind=main`、`snapshot_id` 等于 a 的快照的批次（recovery 批次另列，不当主批），看它在哪：`shadow/`（已归档）、`inbox/incoming/`（已收待判）、都没有（未见完整包）。日报只报这三种状态和 Mini 封包时刻（manifest `finished_at`）；**不从 EC2 文件时间推断是否早于 04:25**。05:05 时仍「未见完整包」→ 异常；「已收待判」→ 异常（04:25 的导入没处理到它）。多份主批全部列出，用于对比的是序号最大的一份。
- **c. 阶段**：主批 manifest `stage_status`。`stage0`：0 成功、255 跳过（本周未到例行检查）、其余值异常、缺值未核实；`stage1`、`stage1b`、`stage2` 缺值、非 0 或 124（超时）→ 异常。
- **d. 回执**：直接读 `inbox/reports/gmia-<task>/*/receipt.json`，只认 `purpose=shadow` 且 `epoch`=当前的；**不复用** `_read_receipts`/`receipt_problems`（它们只认 live、且按 1.5 天间隔）。日任务 `gmia-nightly-test`、`gmia-fetch`、`gmia-fetcher-health`：枚举 `started_at` 落在当晚北京 03:00–05:05 的**全部**回执：一份都没有 → 异常；任一份 `exit_code`≠0 或 `timed_out` → 异常（同时列出重跑结果）。周任务 `gmia-content-audit`（周日 06:05）、`gmia-ab-gate`（周一 07:20）：只对 `enable.changed_at` 之后、本封日报之前已到期的计划时刻，查该时刻起的全部回执，同样判。健康探针附件取自这里列出的对应回执目录。
- **e. 拒收**：`state/batches.json` 里 `status=rejected` 且 `at` 在过去 24 小时内的全部条目（含旧快照、recovery）→ 异常并列出。接收端当场 `REFUSED`（未落地）的包 EC2 无持久记录，日报注明此限制。
- **逐源事实**（以 a 的快照为基线）：
  - Mini 当晚新增 = 主批 `results.jsonl` 中 `op=new` 且 id 不在快照 `articles.jsonl` 的行，按 `row.source_id` 分组；正文 ok = 其中 `row.content_status == "ok"`。
  - EC2 当晚新增：从 `~/logs/ops-status.jsonl` 取当晚唯一一条 `gmia-daily` 实际运行记录（排除告警事件、`locked`、`timeout`，判定口径同 `gmia_liveness_audit` 的运行记录判定），窗口 = [运行开始 `ts − duration`, 运行结束 `ts`]，且要求运行开始晚于快照 `created_at`；取正式库 `data/articles.jsonl` 中 id 不在快照、`fetched_at` 落在窗口内的行，按 `source_id` 分组。找不到唯一实际运行、或运行开始早于快照 → 该晚逐源对比与日报标题标 `[未核实]`。EC2 正文 ok 注明「取自 05:05 时的正式库」。
  - 每源列：两边新增数、EC2 有 Mini 无的 ID、Mini 有 EC2 无的 ID、两边正文 ok 数。差集只列不判。
  - 三源两栏：「Stage 1 过滤后计数」= 主批 `side/inspection_state.json` 中该源 `last_article_count`，仅当其 `last_inspected_at` 晚于该快照 `created_at`，否则「未核实」；「探针列表数」= 当晚所列健康回执附件 `site-probe.json` 的 `per_source[源 ID].articles_count`，缺值「未核实」。两栏不合并。
- **每晚记录**：把当晚结果（epoch、业务日、快照 ID、主批 ID、各项状态、逐源差集）写到 `state/shadow-nights/<epoch>-<业务日>.json`（覆盖写，重跑同一晚不累加）。邮件末尾列出本期已记录的各晚标题行，供人判 §6.1。
- **发信**：复用 `scripts/gmia-fetcher-health.py` 的 `send_email`；发信失败退出 2，脚本崩溃退出 1。
- **cron**：EC2 北京时间每天 05:05，cron-wrapper 任务名 `mini-shadow-report`（不以 `gmia` 开头，免得 liveness audit 把它当成未登记的 gmia 任务报 STALE，sm1-10）；切 live 时由切换步骤删掉这一行。

**不做：**
- **不自动判定 §6.1 四关**（launchd 触发、有界面启动、准时完成、ID 不少于 EC2）：证据有一部分只在 Mini 本地或要人工判断，由人看 5 晚日报与 Mini 侧核对来定。
- 不改 Mini 侧代码，不改导入/导出/接收逻辑，不改 liveness audit。
- 不做网页、推送、自动重跑、自动回退；不把影子数据写进文章库。

## §3 已定决定
- 放在 EC2 不放 Mini：EC2 有邮件配置；Mini 不存邮件密码；Mini 整机趴下时只有 EC2 能发现「没批次」。
- 每天都发（不只出问题时发）：影子期只 5～7 晚，用户要看对比；标题前缀区分正常/异常。
- 切 live 后本脚本停用，Mini 的回执与缺批次告警由现有 `gmia_liveness_audit`（live 模式，§4.7）负责。

## §4 最小可交付与验收
1. 离线测试：用临时 HANDOFF_ROOT 造一晚完整数据（快照＋shadow 主批＋三个日任务回执＋ops-status 记录＋EC2 文章库），日报 `[正常]`，逐源差集与造的数据一致；`op=update` 的旧文不计入新增；
2. 各出一项问题各得 `[异常]` 且正文点名：无当晚快照 / 未见主批 / 主批仍在 incoming / stage1 非 0 / stage0=255 **不**算异常 / 昨晚有回执但今晚缺 / 回执非 0 或超时 / 24 小时内有拒收；
3. 无 gmia-daily 记录时逐源对比为「未核实」；三源 `last_inspected_at` 早于快照时为「未核实」；
4. 模式 off/live：不发信、退出 0；发信失败退出 2；同一晚重跑覆盖同一文件；
5. 部署后第一封真实日报用户收到，内容与当晚两会话人工核对一致。

## §5 影响面、风险与回退
- 只读 `~/gmia-handoff/` 与 `data/articles.jsonl`；只写 `state/shadow-nights/<epoch>-<业务日>.json` 与日志。不碰文章库与批次。
- 风险：判定口径与实际数据结构不符 → 误报 `[异常]`。处理：首晚人工核对对照，口径不对就改脚本，不影响 pipeline。
- 回退：删 cron 一行。

## §6 已知限制
- 05:05 才发信：当晚 03:45 起的问题最晚约 1 小时 20 分钟后才知道；影子期不影响线上，可接受。
- 不判「批次是否早于 04:25 到达」：EC2 没有可靠的到达时刻，只报 Mini 封包时刻与 05:05 时的位置。
- 接收端当场拒绝（未落地）的包 EC2 无记录，日报看不到；Mini 侧日志可见。
- EC2 正文 ok 数取 05:05 时的正式库，Stage 3 之后的状态变化会算进去。

## §7 待定问题
- 「Jobs Monitor」：用户问切换后能否由 Jobs Monitor 监控 Mini 的定时任务。现有的是 `gmia_liveness_audit`（live 模式已看 Mini 回执与缺批次，发邮件）。Jobs Monitor 指什么、是否另一个系统，**未核**，待 ec2-health 确认后再定是否把 Mini 任务接进去（不在本任务书范围）。

## §8 审核处理记录
### 第 1 轮（sol high，审 13a58ea）：需修改，阻断 9 条
**本轮离交付近了哪一步：** 每项检查都对上了 EC2 上真实存在的文件和字段；去掉一个做不准的自动判定，脚本范围变小。

| 编号 | Codex | 我重判 | 处理 |
|---|---|---|---|
| sm1-01 快照与主批靠日期关联 | 阻断 | 阻断（会拿错基线） | 按业务日＋purpose＋epoch＋READY 选快照，主批按 manifest snapshot_id 精确匹配 |
| sm1-02 用文件时间判 04:25 | 阻断 | 阻断（迟包可能报正常） | 不再判到达时刻；只报 Mini 封包时刻和 05:05 时的位置（shadow / incoming / 未见） |
| sm1-03 stage0=255 会误报 | 阻断 | 阻断（每晚误报） | stage0=255 视为跳过；1/1b/2 非 0 或 124 → 异常 |
| sm1-04 复用 live 回执判定 | 阻断 | 阻断（昨晚成功掩盖今晚缺失） | 直接读 shadow 本期回执，按当晚 03:00–05:05 窗口；周任务到期后首封查 |
| sm1-05 拒收记录位置错 | 阻断 | 阻断（坏包漏报） | 读 batches.json 24 小时内 rejected；接收端当场拒绝记已知限制 |
| sm1-06 用空 base 判新增 | 阻断 | 阻断（多算新增） | 只计 op=new 且不在快照的行 |
| sm1-07 EC2 窗口混入别的运行 | 阻断 | 阻断（对比失真） | 用 ops-status 当晚 gmia-daily 记录定窗口；无记录或失败 → 未核实 |
| sm1-08 三源口径不定 | 阻断 | 阻断 | 用主批 side/inspection_state.json 且 last_inspected_at 晚于快照；探针另列 |
| sm1-09 四关累计缺证据 | 阻断 | 阻断 → **砍范围** | 不自动判四关；每晚记录只存事实，四关由人判 |
| sm1-10 cron 名被审计报 STALE | 非阻断 | 采纳（一行） | wrapper 名 `mini-shadow-report` |

### 第 2 轮（sol medium，审 84261b4）：需修改，阻断 6 条
**本轮离交付近了哪一步：** 字段名对上真实快照（created_at），主批/阶段/回执不再有漏报路径。

| 编号 | 我重判 | 处理 |
|---|---|---|
| sm2-01 快照时间字段是 created_at | 阻断 | 全文改 created_at |
| sm2-02 recovery 可能被当主批 | 阻断 | 只认 kind=main 且 ID 与 manifest 一致 |
| sm2-03 Stage 0 实跑失败漏报 | 阻断 | stage0 只有 0/255 正常，其余异常 |
| sm2-04 重跑成功掩盖失败 | 阻断 | 窗口内全部回执，任一失败即异常 |
| sm2-05 gmia-daily 被锁也写 exit 0 | 阻断 | 只认唯一实际运行（同 liveness 口径），窗口用 ts−duration，开始须晚于快照 |
| sm2-06 列表计数是过滤后计数 | 阻断 | 改名「Stage 1 过滤后计数」，探针列表数单列 |
| sm2-07 周任务在本期开始前到期 | 非阻断，采纳 | 只查 changed_at 之后到期的 |
| sm2-08 §5 路径不一致 | 非阻断，采纳 | 统一 |

### 第 3 轮（sol medium，审 4fb6f69，上限）：需修改，阻断 2 条 —— 按规则停审
**本轮离交付近了哪一步：** 第 2 轮 8 条全部确认解决；剩下 2 条判定口径。

回任务书核对：

| 编号 | 影响哪一步/功能 | 正常使用会不会碰到 | 结论 |
|---|---|---|---|
| sm3-01 gmia-daily 实跑但 exit≠0 仍拿来对比 | 逐源事实（§6.1 依据） | 少见：EC2 自己每晚失败时（其 cron-wrapper 另有即时告警） | 影响逐源事实是否可信；修法一句话：对比只用 exit==0 的唯一实跑，否则 `[未核实]` → 等用户定 |
| sm3-02 三源探针 FAIL 时默认 0 被当成实测 0 | 三源列表事实（§6.1 第 2 关） | 会：被拦源正是常失败的 | 影响「Mini 是否正常」的判断；修法一句话：探针 status=FAIL 时列明失败、标 `[异常]` → 等用户定 |
| sm3-03 周任务失败后续每封都报异常 | 日报标题 | 会，但只是多报 | 已知限制（多报不漏报） |
