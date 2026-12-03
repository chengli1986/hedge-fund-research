# P2a 交接当天清单与回退（GMIA 两页：hedge-fund-research.html、hedge-fund-research-health.html）

> 来源：live-pages P2a 任务书「交接当天清单」「中断与回退」两节定稿进仓（设计 V0.7 §7、§17 R7-B3/R7-B4/R7-M2）。
> 随 GMIA PR 一起送审。每一步「读回不成立 → 停，按第 2 节处理，报告用户」。凡标「须当次同意」的步骤，没有用户当次明确同意不做。
> 时刻一律 `date -u` 与 `TZ=Asia/Shanghai date` 各取一次写进证据（EC2 时区是 UTC）。
> 代码侧的新行为见 `docs/live-publish-runbook.md`。文中「实现选择第 N 条」指 P2a 任务书 `~/tmp/a-hygiene/p2a/P2a-taskbook.md` 的同名条目。
> GitHub `chengli1986/hedge-fund-research` main 没有分支保护（12-03 06:2x BJT `gh api …/branches/main/protection` 返回 404 Branch not protected），所以部署走「`deploying` 之后从 Kg 快进推送 main」（第 4 步）；交接当天第 0 步再只读查一次，变了就停下问用户。

## 1. 交接当天清单（设计 §7 九步展开；以文档站 `docs/livepub/handover-ticket-runbook.md` §3 为底稿）

**crontab 安装/恢复一律用加锁工具**（docs-site 闸门分支 `fix/live-pages-gate-stopped-window` `ffef5daf` 定名）：`python3 $A/tools/site-deploy/cron_swap.py install --file <要装的文件> --expect-current-sha256 <此刻应有的摘要> --expect-new-sha256 <该文件的摘要> [--wait 60]`。在锁 `~/.local/state/docs-publish/cron-swap.lock` 里核当前表摘要、装入同一份字节、读回；switch_a 在带停旧摘要的票下推 B、切 A 时持同一把锁。退出码：0 已装入且读回一致；2 拒绝（表未改：当前摘要或文件摘要不符）→ 停，查原因；3 锁忙（表未改）→ 等一会儿重跑；4 状态不确定 → 停，`crontab -l | sha256sum` 人工读回后报告用户。下文每处安装/恢复都写成这条命令，**不再直接用 crontab 命令装文件**。

**约定**：`LP="python3 -I /home/ubuntu/.local/lib/livepub/releases/33194de587e41ad57cdd89de93c30980df421937/tools/livepub/livepub.py"`；每条 `$LP ticket …` 都带 `--a /home/ubuntu/docs-site`（下文省略）。`G=/home/ubuntu/hedge-fund-research`，`A=/home/ubuntu/docs-site`。时刻一律 `date -u` 与 `TZ=Asia/Shanghai date` 各取一次写进证据。每一步「读回不成立 → 停，按『中断与回退』处理，报告用户」。

**窗口**（V0.8 §2.1 沿用＋设计 §7）：离下一个 GMIA 定时任务 ≥60 分钟、离表 E 下一个 A 写入者 ≥60 分钟、`deploy_gate.py --min-lead 15` 通过。GMIA 各行 UTC 时刻（crontab 12-02 实读）：:100 周六 18:00、:103 每天 18:30、:86 每天 19:30、:88 每天 19:45（运行约 6～12 分钟，`ops-status.jsonl` 实测 382/740/577 秒）、:94 每天 20:30、:164 每天 20:50（约 1 秒）、:134 每天 21:02、:96 周六 22:05、:153 周日 23:20、:159 每月 1 日 23:40、:92 每天 01:03（timeout 960 秒）、:125 每月 1 日 01:20。表 E 研报：每天 09:00，工作日 13:05/13:20，周一 00:45。**建议窗口**：北京时间 10:30～15:30（02:30～07:30Z）之间连续 2 小时；12-03（周四）或 12-04（周五）都可。

### 第 0 步（同意前，只读）
- docs-site 两项前置都已进 A：`git -C $A merge-base --is-ancestor <fix/live-pages-gate-stopped-window 合并提交> HEAD` 与 `… <fix/live-pages-rollback-tr 合并提交> HEAD` 都成立；任一不成立 → 不开窗口。
- **真实闸门联跑（Codex r6；开窗硬条件）**：闸门合入、A 已取到后，须用 A 里真实的 `tools/site-deploy/deploy_gate.py` 跑隔离的 `switch_a start/resume`（测试根、停旧版 crontab、获批停旧窗口的票），**正向和回退各一遍，两条都通过才可开窗**；任一条没跑或没过 → 不开窗口。结果（闸门版本、命令、退出码、原始输出路径）写进同意请求。
- livepub 已安装且自检过：`$LP status`（退出 0），`$LP ticket status`（没有非终态票）。
- **同一时间只做一次交接（Codex r6c）**：从第 1 步停旧到本票 `released` 且 crontab 读回为恢复版，期间**不得为任何页面（含 tdrpm.html、hirpm.html）开票**；P2b/P2c 交接只在 P2a 票终态之后开始。`open_ticket` 只查页面交集、建票读表不取 `cron-swap.lock`，这条靠流程保证；同意请求里写明「此期间无其他交接会话」。
- GMIA PR 已过审，锁定审定 SHA `S_g`；Kg 全量测试绿。
- A：`git -C $A --no-optional-locks status --porcelain -- pages/hedge-fund-research.html pages/hedge-fund-research-health.html metadata/live-pages.json` 为空；`git -C $A rev-parse HEAD`＝`ls-remote origin refs/heads/main`（A＝B，记 H）；a-status 报告无 `local_ahead`、无冻结告警。
- G：`git -C $G --no-optional-locks status --porcelain` 为空、`rev-parse HEAD`＝`ls-remote origin refs/heads/main`（记 P0；有未推提交先报告用户，不在窗口里处理）。
- 其他 GMIA 检出清单（§3.4「GMIA 人工运行旧检出」证据）：12-02 实查只有 `$G` 一个 git 检出（`git worktree list` 只有 main）；另有两份导出树 `/tmp/claude-1000/-home-ubuntu/1f08959b-d1eb-4b9b-9e5d-b39d014cff66/scratchpad/{pr4-clean-662c5e3,main-73f68f5}/`（含旧 `publish_health.py`，可被人工运行）；`~/software-copyright-materials/hedge-fund-research` 只是材料，没有代码。当天重跑 `find / -xdev -name publish_health.py -not -path '/proc/*' 2>/dev/null` 与 `find ~/ -maxdepth 3 -path '*docs-site*' -name publish.sh` 并列入同意请求。
- **候选 T**（Codex r1 必核项 12；r2：脚本核 H 两页树项须是普通文件，checker 用 Kd 中**锁定 SHA**（默认＝H）的版本导出后跑；H/T 实证、单文件 diff、两页有效变化、checker 原始输出在交接当天生成并写进交接记录）：同意请求前在 Kd 用当时的 origin/main 作 H 跑 `make_registry_commit.py --dry-run` 得到候选 diff 放进同意请求；第 1′ 步按停旧后的实际 H 正式生成 T，H 变了或 diff 不同 → 重新给用户看并确认。
- **同意请求**（一次，列全）：窗口起止与截止时刻；停旧的 6 行原文与备份路径；GMIA 部署 SHA 与部署方式（实现选择第 11 条）；登记提交 T 的 diff（实现选择第 12 条）、V0.8 L-1 要列的 D、待推集合、截止时刻、「把 T 取进 A」；票的种类、页面、H、T、获批操作 `start,resume`；`--baseline-live` 两次；第 7 步恢复 crontab；第 9 步手工首发两次（建议，见下）；回退路径；用户确认此刻没有 HIRPM/TDRPM 发布或部署会话、没有人工运行 GMIA。

### 第 1 步 停旧（建票前；**改 crontab 须当次同意**）
1. 备份：`U=$(date -u +%Y%m%dT%H%M%SZ); crontab -l > ~/backups/crontab.pre-p2a-$U && sha256sum ~/backups/crontab.pre-p2a-$U`，记为 `CRON_RESTORE`。
2. 生成停旧版（按任务名精确匹配，**不按行号**；每个名字必须恰好命中一条未注释行，否则停）：在行首加 `#P2A-STOP `：`--name gmia-daily `（:88）、`--name gmia-health-page `（:164）、`--name gmia-profile-refresh `（:125）、`--name gmia-auto-promote `（:103）、`--name gmia-fetcher-synthesis `（:100）、`--name gmia-candidate-discovery `（:92）。写到 `~/tmp/a-hygiene/p2a/crontab.stopped-$U`；`diff` 只许这 6 行变化。
3. 装入并读回：先 `sha256sum ~/tmp/a-hygiene/p2a/crontab.stopped-$U` 记为 `CRON_STOPPED`；然后 `python3 $A/tools/site-deploy/cron_swap.py install --file ~/tmp/a-hygiene/p2a/crontab.stopped-$U --expect-current-sha256 <CRON_RESTORE> --expect-new-sha256 <CRON_STOPPED>` 必须退 0；再 `crontab -l | sha256sum`＝`CRON_STOPPED`。
4. **其余启用的 GMIA 行逐行判定**（R7-B3；12-03 开发期间按代码 grep 定稿：各脚本的写目标常量与写调用逐个列出，都落在 `.gitignore` 覆盖的 `logs/`、`data/`、`config/inspection_state.json`，没有 `import publish`、没有 git 提交/推送、没有 `/var/www`）：

| 行 | 任务 | 写什么（代码依据） | 判定 |
|---|---|---|---|
| :86 | gmia-nightly-test 19:30 | 在 `$G` 跑 pytest（`-m nightly`），pytest 自己写 `.pytest_cache`（全局忽略）；**实时页写入类用例在生产检出里一律 skip**（conftest 按检出路径判定，在 Kg/CI 覆盖），审计钩子只是尽力而为的第二道防线，不作为「不写生产」的依据 | 不写跟踪文件、不写 C → 保留；窗口离它 ≥60 分钟 |
| :94 | gmia-fetcher-health 20:30 | `logs/gmia-fetcher-health.json`（`STATE_FILE`，原子写）、`config/inspection_state.json`（被忽略）、`logs/entrypoint-validation.json`；正文探测走 `isolated_content_dir` | 保留 |
| :96 | gmia-content-audit 周六 22:05 | `logs/content-audit/`（`REPORT_DIR`、`BASELINE_DIR`） | 保留 |
| :134 | gmia-liveness-audit 21:02 | `logs/liveness-alerted.json`（`ALERT_STATE`）；读 `crontab -l` | 保留（停旧期间它会看到 6 行被注释，可能报「任务缺失」类告警，属预期） |
| :153 | gmia-ab-gate 周日 23:20 | `data/ab-gate.jsonl`（`HISTORY`，追加） | 保留 |
| :159 | gmia-census 每月 1 日 23:40 | `data/template-census.jsonl`（`HISTORY`，追加） | 保留 |
| :90 | gmia-discover | 已 `#PAUSED` | 不涉及 |

5. **读回（全部成立才建票；证据带时刻写进 `open --evidence`）**：
   - `crontab -l | grep -n 'gmia-'`：上表 6 行都以 `#P2A-STOP` 开头；其余 GMIA 行原样；GMIA 各行都没有 `--retry`（12-02 实读：cron-wrapper 的 `--retry ` 只出现在 :60、:65、:106、:128、:197、:198、:200、:201，都不是 GMIA；GMIA 行计数为 0）。
   - 进程：`ps -eo pid,ppid,lstart,args` 中没有匹配 `--name gmia-(daily|health-page|profile-refresh|auto-promote|fetcher-synthesis|candidate-discovery)`、`run_pipeline.sh`、`python3 publish.py`、`publish_health.py`、`wrapper-(profile-refresh|auto-promote|fetcher-synthesis|candidate-discovery).sh`、`timeout --kill-after=30` 且其子进程属上述任务的行；另扫 `/proc/*/cwd` 指向 `$G` 下的进程（cron-wrapper、`timeout`、`claude` 代理等子孙都算），必须为空。
   - 锁：`flock -n ~/.local/state/gmia-publish/lock true` 成功；`/tmp/cron-locks/` 下上述 6 个任务名的锁文件存在时 `flock -n` 都成功。
   - 用户确认：没有人工运行 GMIA、没有 GMIA 开发会话在 `$G` 里操作。

### 第 1′ 步 定部署 SHA 与登记提交 T（只读＋Kg/Kd 本地操作）
- G 读回：HEAD＝P0、干净（第 1 步之后不会再有定时提交）。
- Kg：`git fetch origin`；`git merge-base --is-ancestor P0 S_g` 成立 → 部署 SHA `D=S_g`；不成立 → 在 Kg 把分支 rebase 到 P0 得 `D`，`git range-diff P0..D <原基>..S_g` 只许上游提交差异、PR 内容不变，Kg 全量测试再跑一遍（不接管道），D 写进同意请求补充件并经用户确认（已在同意请求里预告这种情况）。
- Kd：`git fetch origin`；`origin/main`＝H；`python3 ~/tmp/a-hygiene/p2a/make_registry_commit.py --k ~/tmp/ds-pkg1 --h H` 得 T；核实现选择第 12 条的三项。

### 第 2 步 建票 `open`
```
$LP ticket open --kind handover \
  --pages hedge-fund-research.html,hedge-fund-research-health.html \
  --H <H> --T <T> --deploy-sha <D> --deploy-repo /home/ubuntu/hedge-fund-research \
  --approved-ops start,resume \
  --cron-stopped-sha256 <CRON_STOPPED> --cron-restore-sha256 <CRON_RESTORE> \
  --quiesce 'run_pipeline.sh' --quiesce 'python3 publish.py' --quiesce 'publish_health.py' \
  --quiesce 'wrapper-profile-refresh.sh' --quiesce 'wrapper-auto-promote.sh' \
  --quiesce 'wrapper-fetcher-synthesis.sh' --quiesce 'wrapper-candidate-discovery.sh' \
  --quiesce='--name gmia-' \
  --evidence "<第 1 步读回：时刻、crontab 摘要、进程与 cwd 扫描结果、锁、用户确认>"
```
- `--quiesce 'python3 publish.py'` 刻意带 `python3 ` 前缀：日报与月度都是在 `$G` 里 `python3 publish.py`（`run_pipeline.sh:121`、`wrapper-profile-refresh.sh:219`），单写 `publish.py` 会误中 HIRPM 的 `nav_daily_publish.py`（crontab :190）。`--name gmia-` 会连带命中保留的 6 行，窗口离它们 ≥60 分钟，正常不会命中；命中就说明窗口算错，停。
- 读回：`$LP ticket status --tid <TID>`，固定字段与上面逐项一致，阶段 `open`。从此两页所有新入口退 2（旧入口已停）。

### 第 3 步 排空 `drained`
- `$LP ticket drain --tid <TID>`（站点锁 → GMIA 锁各拿放一次，最多 300 秒）。读回：票里 `barrier` 有两把锁的时刻，阶段 `drained`。超时 → 票留 `open`（照样停发），报告用户由用户定重试或撤（撤前先恢复 crontab）。

### 第 3′ 步 进入 `deploying`（**部署之前**，R7-B4）
- 紧邻重核（R7-B3「部署前紧邻重核一次」）：第 1 步第 5 项的进程、cwd、锁扫描再做一遍；G 仍＝P0 且干净；`deploy_gate.py --min-lead 15` 通过。
- **前置依赖（Codex P2a 代码 r1 B2）**：停旧后 crontab 里 `gmia-daily`、`gmia-health-page`、`gmia-profile-refresh` 三行是注释，现行 `deploy_gate` 解析时跳过注释、缺必备任务即退 1——**第 3′ 步与第 5 步（switch_a 内部还会再跑闸门）在现行代码下必拒绝**。依赖 docs-site 分支 `fix/live-pages-gate-stopped-window`（deploy_gate 认可**获批停旧窗口**：有覆盖两页的非终态票、当前 crontab sha256＝票里的停旧版摘要（远端分支实现还核票里的恢复版摘要）、被注释的恰好是第 1 步那 6 个任务名时，认可这几行已停；其余时间、任务、进程检查照常）。**该分支合入 docs-site main 且 A 已取到之前，不开交接窗口**；第 0 步核 A 里 `tools/site-deploy/deploy_gate.py` 已含该支持（T10 留有用真实 deploy_gate 的用例骨架，合入后启用）。
- 读回（docs-site 闸门分支）：`deploy_gate.py --min-lead 15` 退 0，且输出含 `approved stop window: [...] stopped under ticket <TID> (...); crontab <CRON_STOPPED 前 12 位>=stopped, restore <CRON_RESTORE 前 12 位>`；摘要或 TID 不一致 → 停（输出格式以该分支最终版为准）。
- `$LP ticket advance --tid <TID> --to deploying`。从此不能撤票，只能回退票接替。

### 第 4 步 部署 → `deployed`（**须当次同意**）
- 实现选择第 11 条：`git -C ~/tmp/gmia-p2a push origin <D>:refs/heads/main`（快进；被拒 → 停，`ls-remote` 只读重判，不重推）；然后 `git -C $G pull --ff-only`。
- 读回：`git -C $G rev-parse HEAD`＝D；`git -C $G status --porcelain` 为空；`crontab -l | sha256sum`＝`CRON_STOPPED`；`ls-remote origin refs/heads/main`＝D。
- `$LP ticket advance --tid <TID> --to deployed`。部署后再读回一次进程扫描（R7-B3「部署后再读回」）。

### 第 5 步 落登记 → `registry_landed`（**须当次同意**；V0.8 L-1＋票）
- V0.8 §5 第 1～3 步（P-1 读回、把 T 取进 A、a-status 重出证据、补查闸门不覆盖的任务）照做；`$LP ticket needs --H <H> --T <T>` 必须恰好打印两页。`switch_a` 内部的 deploy_gate 同样依赖 `fix/live-pages-gate-stopped-window`（见第 3′ 步）。
- `python3 <Kd>/tools/site-deploy/switch_a.py start <T> <H> <R> <提交列表文件> --ticket <TID>`（`--ticket` 必须是最后两个参数，`L2-ticketed-fast-forward.md:102`；运行位置照 V0.8 §5 与该文 §2，【未核】首次真跑）。非 0 → V0.8 §5 第 5 步只读重判，再按 `L2-ticketed-fast-forward.md` §2 的提示 `op-settle`／`resume`。
- 读回：`switch_a` 的输出里 `approved stop window` 出现两次（推 B 前、快进前各跑一次闸门）；`$LP ticket status` 最后一个操作 `done`；`git -C $A rev-parse HEAD`＝T；`python3 $A/scripts/check_live_pages.py --repo $A` 与 `--a-frozen` 都通过。
- `$LP ticket advance --tid <TID> --to registry_landed`。

### 第 6 步 底稿 → `baselined`
- `python3 $G/publish.py --baseline-live`；`python3 $G/scripts/publish_health.py --baseline-live`（在票下，不带 `--consent`）。两页状态目录 `~/.local/state/gmia-publish/<页>/` 在这一步首次创建。
- 读回：两页 `records.jsonl` 最后一行 `result=baseline`、时刻晚于 `registry_landed`；`sha256sum /var/www/overview/hedge-fund-research{,-health}.html{,.gz}` 等于记录里的摘要；`handover/<运行ID>/SHA256SUMS` 存在。
- `$LP ticket advance --tid <TID> --to baselined`。

### 第 7 步 验证＋恢复定时行 → `verified`（**恢复 crontab 须当次同意**）
- §3.4 GMIA 相关各行证据（写进 evidence）：
  - 「当前版本 `publish.sh`」：T10 沙箱用例结果；生产**两页分别**跑 `env -u PUBLISH_LIB_TEST_PAUSE_AT REPO_DIR=$A DEPLOY_DIR=/var/www/overview PAGE_LIST=<页> bash $A/scripts/publish.sh --dry-run`，每页都要同时满足（Codex r1 D3：preflight、冻结检查、plan 失败也是 2，不能只看码）：退出码 2；输出有 `PASS: live-pages A 冻结检查`；stderr 恰有 `REFUSE: live-pages: ['<页>'] 已交接（direct_c，登记提交 <T 前 12 位>），只由主人直写 C，publish.sh 不再写`（沙箱实测原文，`dev/t10-publish-sh-dryrun.txt`）。任一不符 → 停，报告用户。
  - 「旧版 K 里的 `publish.sh`」（Q6）：第 0 步 `find` 清单。
  - 「GMIA 旧代码」：`$G` HEAD＝D 且 `git diff --quiet`。
  - 「GMIA 人工运行旧检出」（Q6）：第 0 步检出与导出树清单；用户确认不会运行。
  - 「GMIA 新代码人工运行」：T10 用例；生产此刻手工 `python3 $G/scripts/publish_health.py`（票未放行）必须退 2、不写 C——**这一步也要当次同意**，可省（沙箱已证）。
  - 「docs-codebase-sync 技能」（Q6）：技能文件加一句「这 4 页不由本技能写」（见待用户定第 2 条）。
- 恢复：`python3 $A/tools/site-deploy/cron_swap.py install --file ~/backups/crontab.pre-p2a-$U --expect-current-sha256 <CRON_STOPPED> --expect-new-sha256 <CRON_RESTORE>` 必须退 0；读回 `crontab -l | sha256sum`＝`CRON_RESTORE`，`grep -c '#P2A-STOP'`＝0。
- `$LP ticket advance --tid <TID> --to verified --evidence "<上述证据、时刻>"`。代码另核：A HEAD 与登记、`$G` HEAD＝D 且干净、crontab＝restore 版、底稿＝C、无 running/planned 操作。

### 第 8 步 放行 `released`
- 10 分钟内 `$LP ticket release --tid <TID>`；超时 → `ticket reverify --tid <TID> --evidence …` 后再 release（`handover-ticket-runbook.md` §7）。读回阶段 `released`。

### 第 9 步 首发
- 建议在窗口内**经同意手工各跑一次**（比等到夜里早发现问题）：`cd $G && python3 publish.py`（只第 4 阶段：用现有数据生成并发布，不抓取、不调 LLM）；`python3 $G/scripts/publish_health.py`。各须退出 0；读回记录 `result=done`、C＝记录摘要、`archive/<今日>.html.gz` 与边车存在、A 没有新提交（`git -C $A log -1` 仍是 T 或之后别人的提交，没有 `sync: hedge-fund-research*`）。
- 失败按退出码分（`docs/live-publish-runbook.md` §3；Codex r1 D3）：4（只日报入口）→ 业务预检不过，C 没动、昨天的页留着，按 stderr 的预检问题修数据或代码后重跑；2 → 读 `REFUSE:` 原因（票没到终态、登记、pin/自检），C 没动，修原因后重跑；5 → C 没动，授权内重跑一次；6 → `cd $G && python3 -I -c 'import sys; sys.path.insert(0, "."); import live_gate; sys.exit(live_gate.diagnose())'` 看现场（与发布端同一条可信加载，不直接执行 pin 内容），再按 runbook §4 选 `--resolve-live --run`／`--mismatch`（当次同意）；7 → C 已是新版，`--resolve-live --run <ID> --action accept`；健康页 1 → 页面已发、输入陈旧，不是发布失败，不处置。窗口内处置不完 → 回退票（下节，`--follows`）。
- 当晚 19:45Z、20:50Z 的定时运行即验收第 1 次。

### 收尾（窗口后）
- 写交接记录到 `~/tmp/a-hygiene/p2a/handover-record-<UTC>.md`（TID、H、T、D、两个 crontab 摘要、各步时刻与读回）；更新 GMIA 与 docs-site 的项目记忆和当天日志；GMIA README 测试数（post-commit 清单）。

---

## 2. 中断与回退

**`open`／`drained` 中断（没部署、没登记过操作）**
0. **撤票前先跑可执行核对**（Codex r1 M6；固定版本的 abort 只核阶段、操作与恢复版 crontab，不核部署）：
   `python3 ~/tmp/gmia-p2a/scripts/p2a_handover_checks.py abort-precheck --g $G --p0 <P0> --a $A --h <H> --tid <TID>` 必须打印 `OK`：GMIA 本地 HEAD＝P0 且干净、GMIA 远端 main＝P0（防「已推未拉」）、A HEAD＝B＝H、票在 open/drained 且没登记过操作。**任一不成立或读不出 → 不得 abort**：维持停旧，`advance --to deploying`、`--to deployed`（部署真实情况与票一致之后），再按下面「`deploying` 及以后」开回退票。
   **部署没发生、但预检因 A/B 不符（例如别人推了 B）而不 OK**：不撤票；维持停旧，`advance --to deploying`（不部署），然后从 `deploying` 按下面「`deploying` 及以后」开回退票接替（（乙）分支，`--T` 用 H，`--old-sha`＝P0）。
   该脚本从**审定检出**（Kg，或部署 SHA 的导出）执行——撤票时 `$G` 还在 P0，那里没有这个脚本。它用固定读端读票，`--g` 必须＝票里的 `deploy_repo`、`--a` 必须＝实际的 A，否则不 OK。恢复 crontab 前紧邻再跑一次。`open` 票先 `drain` 再推进；部署结果读不出 → 维持停旧，不撤。
1. 恢复 crontab（当次同意）：`python3 $A/tools/site-deploy/cron_swap.py install --file ~/backups/crontab.pre-p2a-$U --expect-current-sha256 <CRON_STOPPED> --expect-new-sha256 <CRON_RESTORE>` 退 0，读回＝`CRON_RESTORE`。
2. `$LP ticket abort --tid <TID> --evidence "abort-precheck OK <时刻>；crontab 已恢复并读回 <摘要> <时刻>"`。
3. GitHub main 没动（实现选择第 11 条的好处），GMIA 旧代码照常当晚运行。

**`deploying` 及以后（不论登记落没落、底稿做了几页、crontab 恢复没有）→ 回退票**（docs-site `handover-ticket-runbook.md` §5、§5.2；计划 §5 ①～⑤）
0. **先结案原票的操作，再选分支**（Codex r1 B3）：`$LP ticket status --tid <原TID>` 里有 `planned`/`running` 的快进操作 → 先按 `L2-ticketed-fast-forward.md` §2 `op-settle`（结果不明）或 `resume`（未完成），直到没有活动操作（固定版本 `supersede` 也要求这一条）。再按**实际** A HEAD 与操作结果选：原票落过登记（`registry_landed` 时刻存在，或操作 `done`）→ 需要 T_r；没落过 → 不需要 T_r，但第 5 项仍要推进 `registry_restored`（代码只核登记仍是 legacy）。
1. crontab 必须是停旧版：若第 7 步已恢复，先（当次同意）`python3 $A/tools/site-deploy/cron_swap.py install --file ~/tmp/a-hygiene/p2a/crontab.stopped-$U --expect-current-sha256 <CRON_RESTORE> --expect-new-sha256 <CRON_STOPPED>` 退 0 并读回＝`CRON_STOPPED`；随后照第 1 步第 5 项重做进程、cwd、锁读回。
> 回退分两支（与 docs-site 手册 §5.2–5.3 新版一致；依据 `~/tmp/a-hygiene/p2a/rollback-tr-fix.md` §8）：**（甲）原票落过登记** → 做 T_r；**（乙）原票没落登记** → 不做 T_r，`--T` 用 H。前提：docs-site 分支 `fix/live-pages-rollback-tr` 已合进 main、A 已取到。

2. **准备 T_r**（只读 C；在 Kd 做提交，不建票）。
   - （甲）、（乙）都先做：第 1 项 crontab 读回＝`CRON_STOPPED` 之后，记 `date -u`；读 C 两页及各自 `.gz` 的 sha256（`sha256sum /var/www/overview/<页> /var/www/overview/<页>.gz`）并记下；读 A HEAD 记为 H（用 `a-status-report` 的输出，不手跑会刷新 index 的 git 命令）。
   - （乙）：核 `git -C ~/docs-site show H:metadata/live-pages.json` 里两页是 `legacy/not_handed_over/null`。到此为止，不做 T_r。
   - （甲）：在 Kd 里从 H 出发做**一个**提交 T_r，它的唯一父提交就是 H。
     - 两页登记改回 `legacy/not_handed_over/null`。
     - 每页：C 字节与 H 里 `pages/<页>` 不同 → 同一提交把 `pages/<页>` 换成 C 此刻的字节，必须是普通文件，不能是链接。C 字节恰好等于 H 里的冻结副本（H 里该页是普通文件、blob＝登记的 `frozen_blob`）→ `pages/<页>` 不动（等字节例外）。
     - 提交说明**不写**保全路径。
     - 不用合并提交，H 与 T_r 之间也不插别的提交。
     - 在 Kd 给 T_r 建一个本地分支 `p2a-rollback-<UTC>`，让对象能按 SHA 取。
   - （甲）**把 T_r 取进 A**（当次同意内，在 A 里第一次读 T_r 之前做；按完整 SHA，不更新任何引用、不剪枝、不触发维护，写法同 V0.8 §3.1 第 3 条，来源换成 Kd）：
     `git -C ~/docs-site -c fetch.prune=false -c fetch.pruneTags=false -c maintenance.auto=false -c gc.auto=0 fetch --no-tags --no-write-fetch-head --no-recurse-submodules --refmap= /home/ubuntu/tmp/ds-pkg1 <T_r>`
     然后读回：
     - `git -C ~/docs-site cat-file -e <T_r>^{commit}`；
     - `a-status-report --cra-expected <E>` 显示 A 的 HEAD 仍＝H、分支 main、工作区与先前快照相同（取对象不动 HEAD 和工作区）。
     【未核：从本地路径按 SHA 取能否成功，首次执行前在测试仓演练一次】
3. **定回退 SHA → 建票 → 排空 → 接替前核对 → 接替 → 保全 → 验收**
   - **先定 `--old-sha`**（就是第 6 项要把 `$G` 回到的 SHA）：用户当次选定。选 revert 提交 → 先在 Kg 做好 revert 提交，`--old-sha`＝它的 SHA；选强推 P0 → `--old-sha`＝P0。建票后改不了；第 6 项读回的 HEAD 必须等于它。
   - `$LP ticket open --kind rollback --pages <同原票> --H <H> --T <（甲）T_r；（乙）H> --supersedes <原TID> --old-sha <上面定的 SHA> --deploy-repo /home/ubuntu/hedge-fund-research --cron-stopped-sha256 <CRON_STOPPED> --cron-restore-sha256 <CRON_RESTORE> --quiesce …（与第 2 步完全相同的 8 个片段，含 `--quiesce='--name gmia-'`） [--approved-resolve 页:动作:备份身份 …]` → `ticket drain --tid <R>`。
   - **接替前核对**（只读；逐页都成立才继续，见手册 §5.2「接替前先核 T_r」）：
     - （甲）四项：
       - ① `git -C ~/docs-site show <T_r>:metadata/live-pages.json` 里两页是 legacy，且 `$LP ticket needs --H <H> --T <T_r>` 恰好打印两页；
       - ② `git -C ~/docs-site rev-list --parents -n 1 <T_r>` 恰好是「T_r H」；`ls-tree` 比 H 与 T_r 的 `pages/<页>`：改了，或符合等字节例外；模式为 100644/100755；
       - ③ C 两页（含 `.gz`）的 sha256 仍等于第 2 项记下的值，且页面 sha256＝T_r 里 `pages/<页>` 的 sha256。
       - ④ **GMIA 附加核对**（Codex r4：必须在 `supersede` 之前、与①②③一起做完）：`python3 ~/tmp/gmia-p2a/scripts/p2a_handover_checks.py check-tr --kd ~/tmp/ds-pkg1 --h <H> --t <T_r> --tid <R> --pages hedge-fund-research.html,hedge-fund-research-health.html` 必须 `OK`（固定读端读票核 H、T、页面集合；T_r 树项 100644/100755；C 原件是普通文件；（乙）不跑）。
     - （乙）：A 的 HEAD 仍＝H，`ticket needs --H <H> --T <H>` 打印 `[]`，H 的登记两页仍 legacy。
     - 任一项不成立 → 不接替：先恢复 crontab 并读回＝`CRON_RESTORE`（`abort` 的要求；接替式下原票仍挡着发布），`ticket abort --tid <R> --evidence …`，再停旧、读回，回第 2 项。
   - 都成立 → `ticket supersede --tid <R>`（`--follows` 票跳过这步）→ `ticket preserve --tid <R>`（C 两件＋两页状态目录复制到 `handover/rollback-<UTC>/`，目录与清单摘要记进票）。
   - **保全后验收**（只有（甲））：`a-status-report --cra-expected <E> --target <T_r>`，逐页必须判「单页切回」（或「单页切回（页面未改，字节等于保全原件）」），不得有「★ 异常」；退出 3 → 停，报告用户。（乙）跳过。
   - **`--follows` 分支**：没有 `supersede`；接替前核对在 `preserve` 之前做；不成立而撤票时**没有任何票挡着**：撤票、重做 T_r、重开要连着做并避开定时任务，重开前重新停旧读回、重读 C。
4. 处置（都在回退票 `preserved`、处置关闭之前）：
   - 原票只做了部分底稿（或一页都没做）而登记已落：缺底稿的页登记是 direct_c 却没有记录，`close-disposal` 会因采样 `bad_record` 拒绝——对**这些页**在回退票下补做 `--baseline-live`（不带 `--consent`）。代码只在「`preserved`、未关闭处置、本页没有任何记录、C 两件＝本票保全清单」时允许（Codex r1 M1）；**已有记录的页不能借补底稿**，C 偏离记录只能按获批清单 `--resolve-live … --ticket <R>`。
   - 有未处置运行或不符：`python3 $G/publish.py --resolve-live … --ticket <R>`（健康页用 `publish_health.py`），只能做获批清单里的；孤立意图件用 `--clear-orphans-live --ticket <R>`（代码条件同 livepub clear-orphans：回退票 `preserved`、未关闭处置、无其他未结案运行或处置、C＝最近合格记录；不查获批清单）。
   - 然后 `ticket close-disposal --tid <R>` → `advance --to disposed`（之后 `--resolve-live`、`--baseline-live` 一律 2）。推进后记下 C 两页四件 sha256 作「处置后摘要」写进交接记录；某页与 T_r 里 `pages/<页>` 不同（获批 `restore` 改过 C）→ 记明，旧代码首发会用旧逻辑重新生成并覆盖这一页，覆盖前须经用户确认（写进同意请求）。
5. **恢复登记**：
   - （甲）按 V0.8 L-1 带票落地（`switch_a.py start … --ticket <R>`；L-1 自带的 `a-status-report --target <T_r>` 必须判「单页切回」「可以快进」），然后 `advance --to registry_restored`。
   - （乙）不快进，直接 `advance --to registry_restored`。代码核：原票没落登记、本票没有操作时只核 A 的登记两页都不是 `direct_c`。
6. `$G` 回到 P0（当次同意）：GitHub 上已是 D 的话，先在 Kg 做 revert 提交（或经同意 `push --force-with-lease=main:D origin P0:main`，二选一由用户当次定），再 `git -C $G pull --ff-only`／`reset` 到对应 SHA；读回 HEAD＝`--old-sha`、干净；`advance --to code_restored`（crontab 仍为停旧版）。读回的 HEAD 必须等于第 3 项建票前定好的 `--old-sha`（revert 提交或 P0）。
7. 旧代码验证（Codex r1 B4：**不在生产 HOME 跑 P0 的 `publish.py` CLI**——P0 的 main 在 `--output` 之后仍无条件同步 `~/docs-site` 并推送）：脚本自己在前后各取一次 A 与 C 的独立快照（Codex r3 B4：`p2a_handover_checks.py snapshot`——A 的 HEAD、分支、index 即 `git ls-files -s`、**工作树逐文件 sha256**（不经 git，含未跟踪与忽略的文件）、status、B，C 两页四件 sha256），任何一项不同或读不出 → 退 5、不打印「完成」。操作员另可手工 `python3 ~/tmp/gmia-p2a/scripts/p2a_handover_checks.py snapshot --out <临时>/before.json`、事后 `snapshot --out <临时>/after.json` 与 `snapshot-compare` 存证。然后 `cp $G/data/articles.jsonl <临时>/articles.jsonl && bash ~/tmp/gmia-p2a/scripts/p2a_p0_verify.sh ~/tmp/gmia-p2a <P0> <临时>/articles.jsonl`（P0 用 git archive 导出到临时目录、隔离 HOME，只调 `load_articles`/`generate_html`/`_precheck`，打印「前后快照一致」与「P0 生成与预检完成」，退 0；退 5 → A 或 C 在验证期间变了，停，报告用户）。旧 `publish.py` 不读记录（12-02 读 `publish.py:2385-2445` 已核：旧 `_record` 只追加），所以 GMIA 不需要「重建旧记录基线」。`python3 -m pytest tests/ -q -p no:cacheprovider` 在 Kg 的 P0 上绿。`advance --to verified --evidence …`（写上前后四项相同）。
8. **恢复 crontab 与放行**：
   - 恢复定时行**之前**重读 C 两页及各自 `.gz` 的 sha256，与第 4 项的「处置后摘要」逐个比对；有不同 → 停，不恢复，报告用户。
   - （甲）里处置后 C 与 T_r 的 `pages/<页>` 不同的页：按手册 §5.3 第 8 行，写明旧 GMIA 首发会覆盖什么（旧 `publish.py` 以 A 里的 `pages/<页>` 为底稿，还是重新生成后写 A 与 C），并取得用户当次同意。没写明或没同意 → 不恢复 crontab、不放行，报告用户。【未核：旧 GMIA 首发的覆盖与告警行为】
   - 然后按下面三步（当次同意）恢复 crontab 并放行。旧定时行恢复后，第一个到点的 gmia-daily 会重新往 A 提交并推送（旧行为）。
   - 下面三步当作一个操作连续做（Codex r1 M5／r3）：
   1. 恢复前重核：先核 `ticket status` 里 `stage_at.verified` 距现在还有余量（不足就先 `reverify`）；C 两页四件 sha256 仍＝第 4 项记下的处置后摘要；照第 1 步第 5 项重做进程、cwd、锁扫描（结果写进 evidence）；`crontab -l | sha256sum`＝`CRON_STOPPED`（**当前表恰是停旧版**，没被别人改过；不是 → 停，不整表覆盖）。
   2. 放行前最后一步恢复 crontab 并放行（当次同意），**一条命令**（Codex r3 M5）：
      `python3 ~/tmp/gmia-p2a/scripts/p2a_handover_checks.py restore-and-release --tid <R> --restore-file ~/backups/crontab.pre-p2a-$U --stopped-file ~/tmp/a-hygiene/p2a/crontab.stopped-$U`
      它先用固定读端读票（两文件 sha256＝票里的两个 crontab 摘要；**`<R>` 必须是票目录里最新的那张票**，有更新的票 → 退 1、表不动，Codex r5），**按当下时刻重核离下一个旧 GMIA 任务的余量**（从恢复版 crontab 的 `--name gmia-` 行算；不足 60 分钟 → 不恢复、退 1，那次任务过后再来），然后 `cron_swap.py install`（当前＝`CRON_STOPPED` → 恢复版）→ 独立读回＝`CRON_RESTORE` → 固定版本 `ticket release --tid <R>`（与 `$LP` 同一固定版本，经可信加载）→ **联合读回持久票与 crontab**（Codex r4）：票 `released` 且表＝恢复版 → 退 0（release CLI 报错也算完成，只警告）；票 `released` 而表不是恢复版 → 不重新停旧，退 2，**停下报用户**；票仍 `verified` 或读不出 → 立即装回停旧版并读回，退 1。cron_swap 锁忙按 `--busy-retries`（默认 3 次、每次等 60 秒）重试，仍忙或拒绝 → 退 1、表未改、没有放行；**cron_swap 退 4（安装结果不明）** → 命令读回表与票：仍是停旧版 → 退 1、可重跑；已是恢复版而票非终态 → 立即装回停旧版、退 1（之后同第 3 项）；读不出或别的版本 → 退 2，人工 `crontab -l | sha256sum` 读回。命令里所有读表都在 cron_swap 的同一把锁（cron-swap.lock）下做；锁 `--wait` 秒内拿不到（安装子进程可能在途）→ **退 4，结果不确定**：稍后先跑第 4 项 restop，按它的结果处理（Codex r5）。
   3. 退 1 且输出「已重新装回停旧版」：release 没成功（超 10 分钟、重核不过、读不出票），命令已立即把停旧版装回并读回。照第 1 步第 5 项实际重扫进程、cwd、锁（结果写进 evidence）→ `$LP ticket reverify --tid <R> --evidence "重新停旧并读回；进程/cwd/锁重核 <时刻>"` → 从 8.1 重来。票当时读不出、事后读到其实已 `released`：**不再自动恢复**——命令遇到「票已 released、表仍是停旧版」一律退 1，打印「STOP：票已放行但定时行仍停旧，人工处置，报用户」，表不动、票不动；停下报用户，由用户当次决定怎么恢复（r6c）。退 2 → 停，人工立即处理（T10 `test_m5_*`、`test_r4_*`、`test_r6*`）。
   4. 恢复 crontab 之后会话中断：新会话**第一件事**跑 `python3 ~/tmp/gmia-p2a/scripts/p2a_handover_checks.py restop --tid <R> --stopped-file ~/tmp/a-hygiene/p2a/crontab.stopped-$U --cron-stopped-sha256 <CRON_STOPPED> --cron-restore-sha256 <CRON_RESTORE>`：票已终态 → 退 0，不动；票非终态**或读不出** → 恢复版就装回停旧版并读回，退 1（之后同第 3 项）；表是别的版本或装不回 → 退 2，人工；cron-swap 锁拿不到（安装子进程可能在途）→ 退 4，**不算已停旧**，稍后重跑 restop（读表在同一把锁下，Codex r5）。新会话晚于下一个旧 GMIA 定时任务的启动时刻（旧入口可能已写 C、已往 A 提交）：restop 之后再重读 C 两页四件 sha256 与第 4 项「处置后摘要」比，查 `git -C $A log` 有没有新的 `sync: hedge-fund-research*` 提交；有不同 → 停，报告用户（不 reverify、不重放）。窗口要求离下一个旧 GMIA 定时任务 ≥60 分钟，就是给这种中断留的处置余量；每次 `reverify` 之前都实际重扫进程、cwd、锁，结果写进 evidence。
   - 旧定时行恢复之后第一个到点的 gmia-daily 会重新往 A 提交并推送（旧行为）。

**首发失败（原票已 `released`）**：窗口内按 §2.5 处置；超出窗口 → `ticket open --kind rollback … --follows <原TID>`，其余同上（不走 `supersede`）。
