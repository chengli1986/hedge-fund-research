# P2a 交接当天清单与回退（GMIA 两页：hedge-fund-research.html、hedge-fund-research-health.html）

> 来源：live-pages P2a 任务书「交接当天清单」「中断与回退」两节定稿进仓（设计 V0.7 §7、§17 R7-B3/R7-B4/R7-M2）。
> 随 GMIA PR 一起送审。每一步「读回不成立 → 停，按第 2 节处理，报告用户」。凡标「须当次同意」的步骤，没有用户当次明确同意不做。
> 时刻一律 `date -u` 与 `TZ=Asia/Shanghai date` 各取一次写进证据（EC2 时区是 UTC）。
> 代码侧的新行为见 `docs/live-publish-runbook.md`。文中「实现选择第 N 条」指 P2a 任务书 `~/tmp/a-hygiene/p2a/P2a-taskbook.md` 的同名条目。
> GitHub `chengli1986/hedge-fund-research` main 没有分支保护（12-03 06:2x BJT `gh api …/branches/main/protection` 返回 404 Branch not protected），所以部署走「`deploying` 之后从 Kg 快进推送 main」（第 4 步）；交接当天第 0 步再只读查一次，变了就停下问用户。

## 1. 交接当天清单（设计 §7 九步展开；以文档站 `docs/livepub/handover-ticket-runbook.md` §3 为底稿）

**约定**：`LP="python3 -I /home/ubuntu/.local/lib/livepub/releases/33194de587e41ad57cdd89de93c30980df421937/tools/livepub/livepub.py"`；每条 `$LP ticket …` 都带 `--a /home/ubuntu/docs-site`（下文省略）。`G=/home/ubuntu/hedge-fund-research`，`A=/home/ubuntu/docs-site`。时刻一律 `date -u` 与 `TZ=Asia/Shanghai date` 各取一次写进证据。每一步「读回不成立 → 停，按『中断与回退』处理，报告用户」。

**窗口**（V0.8 §2.1 沿用＋设计 §7）：离下一个 GMIA 定时任务 ≥60 分钟、离表 E 下一个 A 写入者 ≥60 分钟、`deploy_gate.py --min-lead 15` 通过。GMIA 各行 UTC 时刻（crontab 12-02 实读）：:100 周六 18:00、:103 每天 18:30、:86 每天 19:30、:88 每天 19:45（运行约 6～12 分钟，`ops-status.jsonl` 实测 382/740/577 秒）、:94 每天 20:30、:164 每天 20:50（约 1 秒）、:134 每天 21:02、:96 周六 22:05、:153 周日 23:20、:159 每月 1 日 23:40、:92 每天 01:03（timeout 960 秒）、:125 每月 1 日 01:20。表 E 研报：每天 09:00，工作日 13:05/13:20，周一 00:45。**建议窗口**：北京时间 10:30～15:30（02:30～07:30Z）之间连续 2 小时；12-03（周四）或 12-04（周五）都可。

### 第 0 步（同意前，只读）
- livepub 已安装且自检过：`$LP status`（退出 0），`$LP ticket status`（没有非终态票）。
- GMIA PR 已过审，锁定审定 SHA `S_g`；Kg 全量测试绿。
- A：`git -C $A --no-optional-locks status --porcelain -- pages/hedge-fund-research.html pages/hedge-fund-research-health.html metadata/live-pages.json` 为空；`git -C $A rev-parse HEAD`＝`ls-remote origin refs/heads/main`（A＝B，记 H）；a-status 报告无 `local_ahead`、无冻结告警。
- G：`git -C $G --no-optional-locks status --porcelain` 为空、`rev-parse HEAD`＝`ls-remote origin refs/heads/main`（记 P0；有未推提交先报告用户，不在窗口里处理）。
- 其他 GMIA 检出清单（§3.4「GMIA 人工运行旧检出」证据）：12-02 实查只有 `$G` 一个 git 检出（`git worktree list` 只有 main）；另有两份导出树 `/tmp/claude-1000/-home-ubuntu/1f08959b-d1eb-4b9b-9e5d-b39d014cff66/scratchpad/{pr4-clean-662c5e3,main-73f68f5}/`（含旧 `publish_health.py`，可被人工运行）；`~/software-copyright-materials/hedge-fund-research` 只是材料，没有代码。当天重跑 `find / -xdev -name publish_health.py -not -path '/proc/*' 2>/dev/null` 与 `find ~/ -maxdepth 3 -path '*docs-site*' -name publish.sh` 并列入同意请求。
- **同意请求**（一次，列全）：窗口起止与截止时刻；停旧的 6 行原文与备份路径；GMIA 部署 SHA 与部署方式（实现选择第 11 条）；登记提交 T 的 diff（实现选择第 12 条）、V0.8 L-1 要列的 D、待推集合、截止时刻、「把 T 取进 A」；票的种类、页面、H、T、获批操作 `start,resume`；`--baseline-live` 两次；第 7 步恢复 crontab；第 9 步手工首发两次（建议，见下）；回退路径；用户确认此刻没有 HIRPM/TDRPM 发布或部署会话、没有人工运行 GMIA。

### 第 1 步 停旧（建票前；**改 crontab 须当次同意**）
1. 备份：`U=$(date -u +%Y%m%dT%H%M%SZ); crontab -l > ~/backups/crontab.pre-p2a-$U && sha256sum ~/backups/crontab.pre-p2a-$U`，记为 `CRON_RESTORE`。
2. 生成停旧版（按任务名精确匹配，**不按行号**；每个名字必须恰好命中一条未注释行，否则停）：在行首加 `#P2A-STOP `：`--name gmia-daily `（:88）、`--name gmia-health-page `（:164）、`--name gmia-profile-refresh `（:125）、`--name gmia-auto-promote `（:103）、`--name gmia-fetcher-synthesis `（:100）、`--name gmia-candidate-discovery `（:92）。写到 `~/tmp/a-hygiene/p2a/crontab.stopped-$U`；`diff` 只许这 6 行变化。
3. 装入并读回：`crontab ~/tmp/a-hygiene/p2a/crontab.stopped-$U`；`crontab -l | sha256sum` 必须等于该文件的 sha256，记为 `CRON_STOPPED`。
4. **其余启用的 GMIA 行逐行判定**（R7-B3；12-03 开发期间按代码 grep 定稿：各脚本的写目标常量与写调用逐个列出，都落在 `.gitignore` 覆盖的 `logs/`、`data/`、`config/inspection_state.json`，没有 `import publish`、没有 git 提交/推送、没有 `/var/www`）：

| 行 | 任务 | 写什么（代码依据） | 判定 |
|---|---|---|---|
| :86 | gmia-nightly-test 19:30 | 在 `$G` 跑 pytest（`-m nightly`），pytest 自己写 `.pytest_cache`（全局忽略）；测试模式由 conftest 的 `PUBLISH_SH_TEST_ROOT` 决定，审计钩子拦生产写 | 不写跟踪文件、不写 C → 保留；窗口离它 ≥60 分钟 |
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
  --quiesce '--name gmia-' \
  --evidence "<第 1 步读回：时刻、crontab 摘要、进程与 cwd 扫描结果、锁、用户确认>"
```
- `--quiesce 'python3 publish.py'` 刻意带 `python3 ` 前缀：日报与月度都是在 `$G` 里 `python3 publish.py`（`run_pipeline.sh:121`、`wrapper-profile-refresh.sh:219`），单写 `publish.py` 会误中 HIRPM 的 `nav_daily_publish.py`（crontab :190）。`--name gmia-` 会连带命中保留的 6 行，窗口离它们 ≥60 分钟，正常不会命中；命中就说明窗口算错，停。
- 读回：`$LP ticket status --tid <TID>`，固定字段与上面逐项一致，阶段 `open`。从此两页所有新入口退 2（旧入口已停）。

### 第 3 步 排空 `drained`
- `$LP ticket drain --tid <TID>`（站点锁 → GMIA 锁各拿放一次，最多 300 秒）。读回：票里 `barrier` 有两把锁的时刻，阶段 `drained`。超时 → 票留 `open`（照样停发），报告用户由用户定重试或撤（撤前先恢复 crontab）。

### 第 3′ 步 进入 `deploying`（**部署之前**，R7-B4）
- 紧邻重核（R7-B3「部署前紧邻重核一次」）：第 1 步第 5 项的进程、cwd、锁扫描再做一遍；G 仍＝P0 且干净；`deploy_gate.py --min-lead 15` 通过。
- `$LP ticket advance --tid <TID> --to deploying`。从此不能撤票，只能回退票接替。

### 第 4 步 部署 → `deployed`（**须当次同意**）
- 实现选择第 11 条：`git -C ~/tmp/gmia-p2a push origin <D>:refs/heads/main`（快进；被拒 → 停，`ls-remote` 只读重判，不重推）；然后 `git -C $G pull --ff-only`。
- 读回：`git -C $G rev-parse HEAD`＝D；`git -C $G status --porcelain` 为空；`crontab -l | sha256sum`＝`CRON_STOPPED`；`ls-remote origin refs/heads/main`＝D。
- `$LP ticket advance --tid <TID> --to deployed`。部署后再读回一次进程扫描（R7-B3「部署后再读回」）。

### 第 5 步 落登记 → `registry_landed`（**须当次同意**；V0.8 L-1＋票）
- V0.8 §5 第 1～3 步（P-1 读回、把 T 取进 A、a-status 重出证据、补查闸门不覆盖的任务）照做；`$LP ticket needs --H <H> --T <T>` 必须恰好打印两页。
- `python3 <Kd>/tools/site-deploy/switch_a.py start <T> <H> <R> <提交列表文件> --ticket <TID>`（`--ticket` 必须是最后两个参数，`L2-ticketed-fast-forward.md:102`；运行位置照 V0.8 §5 与该文 §2，【未核】首次真跑）。非 0 → V0.8 §5 第 5 步只读重判，再按 `L2-ticketed-fast-forward.md` §2 的提示 `op-settle`／`resume`。
- 读回：`$LP ticket status` 最后一个操作 `done`；`git -C $A rev-parse HEAD`＝T；`python3 $A/scripts/check_live_pages.py --repo $A` 与 `--a-frozen` 都通过。
- `$LP ticket advance --tid <TID> --to registry_landed`。

### 第 6 步 底稿 → `baselined`
- `python3 $G/publish.py --baseline-live`；`python3 $G/scripts/publish_health.py --baseline-live`（在票下，不带 `--consent`）。两页状态目录 `~/.local/state/gmia-publish/<页>/` 在这一步首次创建。
- 读回：两页 `records.jsonl` 最后一行 `result=baseline`、时刻晚于 `registry_landed`；`sha256sum /var/www/overview/hedge-fund-research{,-health}.html{,.gz}` 等于记录里的摘要；`handover/<运行ID>/SHA256SUMS` 存在。
- `$LP ticket advance --tid <TID> --to baselined`。

### 第 7 步 验证＋恢复定时行 → `verified`（**恢复 crontab 须当次同意**）
- §3.4 GMIA 相关各行证据（写进 evidence）：
  - 「当前版本 `publish.sh`」：T10 沙箱用例结果；生产 `env -u PUBLISH_LIB_TEST_PAUSE_AT REPO_DIR=$A DEPLOY_DIR=/var/www/overview PAGE_LIST=hedge-fund-research.html bash $A/scripts/publish.sh --dry-run` 必须拒绝（【未核】确切输出与退出码，沙箱先跑出来）。
  - 「旧版 K 里的 `publish.sh`」（Q6）：第 0 步 `find` 清单。
  - 「GMIA 旧代码」：`$G` HEAD＝D 且 `git diff --quiet`。
  - 「GMIA 人工运行旧检出」（Q6）：第 0 步检出与导出树清单；用户确认不会运行。
  - 「GMIA 新代码人工运行」：T10 用例；生产此刻手工 `python3 $G/scripts/publish_health.py`（票未放行）必须退 2、不写 C——**这一步也要当次同意**，可省（沙箱已证）。
  - 「docs-codebase-sync 技能」（Q6）：技能文件加一句「这 4 页不由本技能写」（见待用户定第 2 条）。
- 恢复：`crontab ~/backups/crontab.pre-p2a-$U`；读回 `crontab -l | sha256sum`＝`CRON_RESTORE`，`grep -c '#P2A-STOP'`＝0。
- `$LP ticket advance --tid <TID> --to verified --evidence "<上述证据、时刻>"`。代码另核：A HEAD 与登记、`$G` HEAD＝D 且干净、crontab＝restore 版、底稿＝C、无 running/planned 操作。

### 第 8 步 放行 `released`
- 10 分钟内 `$LP ticket release --tid <TID>`；超时 → `ticket reverify --tid <TID> --evidence …` 后再 release（`handover-ticket-runbook.md` §7）。读回阶段 `released`。

### 第 9 步 首发
- 建议在窗口内**经同意手工各跑一次**（比等到夜里早发现问题）：`cd $G && python3 publish.py`（只第 4 阶段：用现有数据生成并发布，不抓取、不调 LLM）；`python3 $G/scripts/publish_health.py`。各须退出 0；读回记录 `result=done`、C＝记录摘要、`archive/<今日>.html.gz` 与边车存在、A 没有新提交（`git -C $A log -1` 仍是 T 或之后别人的提交，没有 `sync: hedge-fund-research*`）。
- 失败：窗口内按设计 §2.5 `--resolve-live`（当次同意）；超出窗口 → 回退票（下节）。
- 当晚 19:45Z、20:50Z 的定时运行即验收第 1 次。

### 收尾（窗口后）
- 写交接记录到 `~/tmp/a-hygiene/p2a/handover-record-<UTC>.md`（TID、H、T、D、两个 crontab 摘要、各步时刻与读回）；更新 GMIA 与 docs-site 的项目记忆和当天日志；GMIA README 测试数（post-commit 清单）。

---

## 2. 中断与回退

**`open`／`drained` 中断（没部署、没登记过操作）**
0. 先核 `$G` HEAD 仍＝P0：若部署已生效（HEAD＝D，例如 `git pull` 已跑），**不得 abort**——先 `advance --to deploying`、`--to deployed`，再按下面「`deploying` 及以后」开回退票（票代码只核 crontab 已恢复、不核检出 HEAD，这一条靠清单）。
1. 恢复 crontab（当次同意）：`crontab ~/backups/crontab.pre-p2a-$U`，读回＝`CRON_RESTORE`。
2. `$LP ticket abort --tid <TID> --evidence "crontab 已恢复并读回 <摘要> <时刻>"`。
3. GitHub main 没动（实现选择第 11 条的好处），GMIA 旧代码照常当晚运行。

**`deploying` 及以后（不论登记落没落、底稿做了几页、crontab 恢复没有）→ 回退票**（`handover-ticket-runbook.md` §5；计划 §5 ①～⑤）
1. crontab 必须是停旧版：若第 7 步已恢复，先（当次同意）重新装 `crontab.stopped-$U` 并读回＝`CRON_STOPPED`。
2. 准备 legacy 提交 T_r（Kd）：从当前 A HEAD 出发，两页登记改回 `legacy/not_handed_over/null`；若原票已落登记，**同一提交**把 `pages/<页>` 换成第 3 步保全清单里的 C 原件字节（a-status「kept→not_handed_over」要求 sha256＝保全记录原件哈希，设计 §3.3），提交说明写保全清单路径；原票没落登记 → 不需要 T_r，`registry_restored` 只核仍是 legacy。
3. `$LP ticket open --kind rollback --pages <同原票> --H <A 当前 HEAD> --T <T_r 或 H> --supersedes <原TID> --old-sha <P0> --deploy-repo /home/ubuntu/hedge-fund-research --cron-stopped-sha256 <CRON_STOPPED> --cron-restore-sha256 <CRON_RESTORE> [--approved-resolve 页:动作:备份身份 …]`（处置内容建票时写死）→ `ticket drain` → `ticket supersede --tid <R>` → `ticket preserve --tid <R>`（C 两件＋两页状态目录复制到 `handover/rollback-<UTC>/`）。
4. 原票只做了部分底稿（或一页都没做）而登记已落：缺底稿的页此时登记是 direct_c 却没有记录，`close-disposal` 会因采样 `bad_record` 拒绝——先在回退票下对这些页补做 `--baseline-live`（票下允许、不带 `--consent`、不写 C；T10 演练 `test_h2_interrupted_after_deployed_rollback_ticket` 实测）。有未处置运行或不符：`python3 $G/publish.py --resolve-live … --ticket <R>`（健康页用 `publish_health.py`），只能做获批清单里的；孤立意图件用 `--clear-orphans-live --ticket <R>`；然后 `ticket close-disposal --tid <R>` → `advance --to disposed`。
5. 有 T_r：V0.8 L-1 带票落地（`switch_a.py start … --ticket <R>`），`advance --to registry_restored`。
6. `$G` 回到 P0（当次同意）：GitHub 上已是 D 的话，先在 Kg 做 revert 提交（或经同意 `push --force-with-lease=main:D origin P0:main`，二选一由用户当次定），再 `git -C $G pull --ff-only`／`reset` 到对应 SHA；读回 HEAD＝`--old-sha`、干净；`advance --to code_restored`（crontab 仍为停旧版）。若走 revert 提交，`--old-sha` 必须在建票时就写成那个 revert 提交——**这一点要在开回退票前定好**（见风险 3）。
7. 旧代码验证：旧 `publish.py` 不读记录（12-02 读 `publish.py:2385-2445` 已核：旧 `_record` 只追加），所以 GMIA 不需要「重建旧记录基线」；只需核旧代码 `--output <临时目录>` 预览能生成、`python3 -m pytest tests/ -q -p no:cacheprovider` 在 Kg 的 P0 上绿。`advance --to verified --evidence …`。
8. 放行前最后一步恢复 crontab（当次同意）并读回＝`CRON_RESTORE`，10 分钟内 `ticket release --tid <R>`。旧定时行恢复之后第一个到点的 gmia-daily 会重新往 A 提交并推送（旧行为）。

**首发失败（原票已 `released`）**：窗口内按 §2.5 处置；超出窗口 → `ticket open --kind rollback … --follows <原TID>`，其余同上（不走 `supersede`）。
