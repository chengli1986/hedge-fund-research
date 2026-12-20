# 影子期监测（T13 附件，小任务书 v0.1）

## §0 当前进度
- 12-20 用户定：做影子期监测，写小任务书并入现有计划，交 Codex 审，无阻断即开发（MINI-WEBDEV 起草，分支 `feat/shadow-monitor`，基于 main bf1ca8c）。
- 下一步：Codex 审本任务书（第 1 轮）。部署与 EC2 crontab 须用户当次同意。

## §1 背景与目标
影子期（TASKBOOK §6.1，至少 5 晚）Mini 每晚抓取并交批次，EC2 只收进 `~/gmia-handoff/shadow/`、不导入，**也不告警**：`gmia_liveness_audit.check_handoff` 只在 live 模式看回执与缺批次，影子期 Mini 没跑、批次没到、回执报错，都没人知道。现在靠两个会话的人工核对（04:36、04:41），会话一关就没了。

目标：影子期每天早上**一封邮件**，告诉用户「昨晚 Mini 正常没有」，并攒下 §6.1 切换所需的逐源对比。

用户能看到的：每天北京时间 05:05 左右收到一封「GMIA 影子期日报」，标题前缀 `[正常]` 或 `[异常]`；正文三段：
1. 运转：快照、批次、回执逐项 ✅/❌；
2. 逐源对比：每个源 EC2 与 Mini 当晚新增文章数、正文成功数、Mini 少抓的 ID；
3. §6.1 进度：已过几晚、四个关各自累计结果。

## §2 范围（做 / 不做）
**做（一个新脚本 `scripts/gmia_shadow_check.py` ＋ EC2 一条 cron）：**
- 只在交接模式为 `shadow` 时工作；`off`/`live` 时什么都不做、退出 0（live 后由现有 liveness audit 接手回执与缺批次告警，§4.7 已实现）。
- 运转检查（当晚 = 北京业务日 `hc.business_date`）：
  - a. 当晚快照：`outbox/snapshots/S<今天>-NN` 有 READY；
  - b. 当晚主批次：`shadow/` 下有 `B-<当晚快照>-main-*`，登记表状态为 disabled 且 detail 含 `purpose=shadow`；记到达时间（目录 mtime 或登记表 at），是否早于 04:25；
  - c. 批次里 Mini 报的各阶段退出码（manifest 的 stage_status）是否全为 0、有无超时；
  - d. 回执：用 `gmia_liveness_audit.receipt_problems` 的判定口径，读本期（epoch 与 purpose=shadow 一致）的回执；当晚应到的日任务（nightly-test、fetch、fetcher-health）缺失或非 0 → 异常；周任务只在到期日判；
  - e. 当晚有无 rejected 批次（`inbox` 拒收记录）。
- 逐源对比（同一快照为基线，§6.1「记快照 ID」）：
  - Mini 当晚新增 = 批次 results.jsonl 中 `base` 为空（快照里没有）的行，按 source 分组；
  - EC2 当晚新增 = EC2 `data/articles.jsonl` 中 id 不在该快照 articles.jsonl、且 `fetched_at` 落在当晚（快照时间 ~ 07:20 BJT）的行，按 source 分组；
  - 每源列：EC2 新增数、Mini 新增数、Mini 少抓的 ID（EC2 有、Mini 无）与多抓的 ID；正文 ok 数（两边各自 content_status）；
  - PIMCO、Rothschild、Cohen & Steers 三源单列「Mini 列表有无结果」（§6.1 第 2 关；判定口径：该源在 Mini 批次 side 或 stage 日志里列表返回 >0 条，若批次无此信息则按「当晚新增 >0 或 health 回执里该源 listing ok」，以实现时能拿到的为准，并在邮件注明口径）。
- §6.1 累计：本脚本每晚把当晚结论追加到 `~/gmia-handoff/state/shadow-nights.jsonl`（一行一晚，可重跑覆盖同一晚），邮件末尾汇总已过几晚与四关结果。
- 发信：复用 `scripts/gmia-fetcher-health.py` 的 `send_email`（EC2 现有 SMTP 配置）；发信失败退出 2（cron-wrapper 记录），检查本身崩溃退出 1。
- cron：EC2 北京时间每天 05:05（04:25 导入、04:30 health 之后，留 35 分钟给 health 回执）；影子期结束（切 live）时由切换步骤删除这一行。

**不做：**
- 不改 Mini 侧代码，不改导入/导出逻辑，不改 liveness audit 的 live 行为。
- 不做网页看板、不做手机推送；不自动重跑、不自动回退。
- 不判断「Mini 为什么少抓」（只列 ID，人工看）。
- 不把影子数据写进文章库。

## §3 已定决定
- 放在 EC2 不放 Mini：EC2 有邮件配置；Mini 不存邮件密码；Mini 整机趴下时只有 EC2 能发现「没批次」。
- 每天都发（不只出问题时发）：影子期只 5～7 晚，用户要看对比；标题前缀区分正常/异常。
- 切 live 后本脚本停用，Mini 的回执与缺批次告警由现有 `gmia_liveness_audit`（live 模式，§4.7）负责。

## §4 最小可交付与验收
1. 离线测试：用临时 HANDOFF_ROOT 造一晚完整数据（快照＋shadow 批次＋回执＋EC2 文章库），日报 `[正常]`，逐源数字与造的数据一致；
2. 各缺一项（无快照 / 无批次 / 批次晚于 04:25 / stage 非 0 / 回执缺或非 0 / 有拒收）各得 `[异常]` 且正文点名；
3. 模式 off/live：不发信、退出 0；
4. 发信失败退出 2；同一晚重跑不重复累计；
5. 部署后第一封真实日报用户收到，内容与当晚两会话人工核对一致。

## §5 影响面、风险与回退
- 只读 `~/gmia-handoff/` 与 `data/articles.jsonl`；只写 `state/shadow-nights.jsonl` 与日志。不碰文章库与批次。
- 风险：判定口径与实际数据结构不符 → 误报 `[异常]`。处理：首晚人工核对对照，口径不对就改脚本，不影响 pipeline。
- 回退：删 cron 一行。

## §6 已知限制
- 05:05 才发信：当晚 03:45 起的问题最晚约 1 小时 20 分钟后才知道；影子期不影响线上，可接受。
- EC2 当晚新增按 `fetched_at` 窗口取，EC2 Stage 1 若跨过 07:20 会少算（目前 32 分钟内跑完）。

## §7 待定问题
- 「Jobs Monitor」：用户问切换后能否由 Jobs Monitor 监控 Mini 的定时任务。现有的是 `gmia_liveness_audit`（live 模式已看 Mini 回执与缺批次，发邮件）。Jobs Monitor 指什么、是否另一个系统，**未核**，待 ec2-health 确认后再定是否把 Mini 任务接进去（不在本任务书范围）。
