# GMIA 实时页直写 C：运维说明（live-pages P2a）

适用：`hedge-fund-research.html`（日报 `run_pipeline.sh` 第 4 阶段与月度 `wrapper-profile-refresh.sh`，都走 `publish.py`）和 `hedge-fund-research-health.html`（`scripts/publish_health.py`）。设计依据：文档站 live-pages 设计 V0.7 §2、§5、§6.1。

## 1. 现在怎么写

- 两页只写 C＝`/var/www/overview/<页>`（＋`.gz`），**不再复制进 `~/docs-site`、不再提交或推送 docs-site**（旧退出码 3 随之取消）。
- 写线上一律经 `live_publish.py`：GMIA 锁 `~/.local/state/gmia-publish/lock`（日报、月度等 120 秒，健康页等 20 秒）→ 锁内过闸门（读 A 的登记 `metadata/live-pages.json` 必须是 `direct_c`、查交接票）→ 15 步（备份、临时件、意图日志、先 `.gz` 后原件、读回、同次恢复、归档、记录）。
- 读端从 livepub 固定版本 import：仓根 `livepub.pin` 写着完整路径 `~/.local/lib/livepub/releases/<SHA>/tools/livepub/livepub.py`，每次运行先过它自己的自检（文件集合与回执一致、目录只读）。**pin 读不出、版本没装、自检不过 → 每次都退 2（会告警，不会写错）。卸载或换 livepub 版本之前，先改 GMIA 的 `livepub.pin` 并部署。**
- 预览只能写到预览根 `~/tmp/gmia-preview/` 下（测试模式 `<根>/preview/`）：`--output`/`--out` 指到那里＝预览，原样写文件，不拿锁、不写记录、不过闸门；路径每一级都不得是链接（逐级 `O_NOFOLLOW` 打开、持目录 fd 写）。指到 C 根下但不是本入口那一页、或预览根以外的任何地方 → 2（Codex P2a r2 B1：白名单）。
- 生产模式（没有 `PUBLISH_SH_TEST_ROOT`）：要求 uid 1000、不在 pytest 下；出现 `GMIA_LIVE_TEST_*`、`LIVEPAGES_*` → 2；`HEDGE_FUND_RESEARCH_SITE_ROOT`、`HEDGE_FUND_RESEARCH_OUTPUT`、`GMIA_PUBLISH_STATE_ROOT` 被忽略并打 WARN。

## 2. 状态目录（与 livepub 同格式，文档站巡查与交接票直接读）

`~/.local/state/gmia-publish/<页>/`（0700）：

| 路径 | 内容 |
|---|---|
| `records.jsonl` | 每次成功一行 ASCII JSON：`result`＝`done`/`baseline`/`absent`/`accepted`/`restored`；`owner`＝`source_repo`＝`hedge-fund-research`；`source_sha`＝GMIA 检出 HEAD（取不到为 null）；`done` 行可带 `note`（只会是 `source dirty: <config/sources.json,publish.py 中有改动的>` 或 `source sha unavailable`） |
| `runs/<运行ID>.json` | 运行日志，终态 `done`/`resolved`；`runs/.<运行ID>.tmp`＝意图日志 rename 前被打断的孤立件；`runs/<运行ID>.exit`＝退出码证据 |
| `resolve/<RID>.json` | 处置日志，终态 `done` |
| `backup/<运行ID>/` | 换入前 C 的两件＋`SHA256SUMS`（缺的记 `absent`），只留 3 份 |
| `handover/<运行ID>/` | `--baseline-live` 的底稿字节 `C/<页>`、`C/<页>.gz`＋`SHA256SUMS`，不自动删 |
| `archive/<北京日期>.html.gz`＋`.json` | 每天一份归档与边车，保留含今天 30 个日期 |
| `STOP` | 有它就停发，交给 `--resolve-live` |

`~/.local/state/gmia-publish/lock.holder`：最近一次拿到 GMIA 锁的运行（运行 ID、pid、启动时刻、命令）。旧的 `~/.local/state/gmia-publish/records.jsonl`、`records.lock`、`backup/` 是 P2a 之前的格式，只读保留，新代码不写。

## 3. 退出码与处置

| 码 | 含义 | C | 日报（run_pipeline.sh） | 健康页 | 月度首发 | 怎么办 |
|---|---|---|---|---|---|---|
| 0 | 已发布（stderr 可能有 `WARN: 已发布，日志待结案`，下次运行自动结案） | 新版 | 照跑 Stage 5 | 0（输入陈旧时 1） | 提交 | 无 |
| 2 | 拒绝：参数、身份、登记不是 direct_c、交接票未到终态、pin/自检、状态目录不合格 | 没动 | `Stage4:not-written`，跳过 Stage 5 | 2 | 不回滚、保留现场、SERIOUS | 看 stderr 的 `REFUSE:` 一行；交接期间属预期 |
| 4 | 业务预检不过（只 publish.py，拿锁之前） | 没动 | `Stage4:precheck`，跳过 Stage 5 | — | 回滚配置并重发 | 同以前 |
| 5（健康页生成失败） | 健康页取数或渲染出错，页面没写 | 没动 | — | 5 | — | 看 stderr 的 `ERROR: 健康页生成失败` |
| 5 | 没写：锁超时、空间/inode 不足、备份或临时件失败、意图日志分界前 | 没动 | `Stage4:not-written`，跳过 Stage 5 | 5 | 不回滚、保留现场、SERIOUS | 授权内可重试一次 |
| 6 | C 待处置：STOP、未结案运行/处置、记录尾部残行、C 与最近记录不符、意图日志之后或换入/读回失败 | 不确定，已停发 | `Stage4:pending`，不跑 Stage 5，改打 `livepub status --json` 诊断 | 6 | 不回滚、保留现场、SERIOUS | 第 4 节 |
| 7 | 页面已发，记录没写成 | 新版 | `Stage4:record`，照跑 Stage 5 | 7 | 照提交、SERIOUS「页面已发，记录失败」 | 第 4 节（`--resolve-live --run <ID> --action accept`） |
| 信号/其他 | 当 6 处理 | | | | | |

查现场：`cd $G && python3 -I -c 'import sys; sys.path.insert(0, "."); import live_gate; sys.exit(live_gate.diagnose())'`（与发布端同一条可信加载，再调固定版本的 `status --json`；纯只读，不拿锁，4 页都列；不直接执行 pin 内容）。

## 4. 处置命令（都须用户当次同意；`--consent` 只记录说明文字）

两入口参数相同，页面由入口决定（`publish.py`＝主页，`scripts/publish_health.py`＝健康页），不接受 `--page`：

```
python3 publish.py --baseline-live [--allow-absent] [--consent 说明]
python3 publish.py --resolve-live (--run <运行ID> | --mismatch) --action restore|accept|accept-absent [--backup <备份ID>] (--consent 说明 | --ticket <回退票TID>)
python3 publish.py --clear-orphans-live (--consent 说明 | --ticket <回退票TID>)
```

- 有覆盖本页的非终态交接票时：`--baseline-live` 在交接票下允许（不用 `--consent`）；在回退票下只允许「`preserved`、未写处置关闭、本页还没有任何记录、C 两件＝本票保全清单」的页（补原交接没做完的底稿）。`--resolve-live` 只有回退票 `preserved`、未写处置关闭、且（页、动作、备份身份）在票的获批清单里时，带 `--ticket` 才允许；`--clear-orphans-live` 带 `--ticket` 时只核回退票 `preserved`、未写处置关闭（同 livepub clear-orphans，不查获批清单），另要求没有 STOP、没有别的未结案运行或处置、C＝最近合格记录。其余一律 2。
- 已有记录时 `--baseline-live` 要求 C＝最近合格记录，否则 6（漂移走 `--resolve-live --mismatch`，不能用底稿覆盖）；既有状态目录缺 `records.jsonl` → 2（不当作首次初始化）。
- 记录文件尾部损坏（末尾残行，或末尾以换行结尾却解析不了的行）而 C 仍＝最后一条完整记录：`--resolve-live --mismatch --action accept` 可处置（先存被截字节、偏移与前缀摘要，续跑时核对一致才截）。
- `--resolve-live` 中途被打断：用**完全相同**的参数再跑一次，从断点续上（不会重复记录）；参数不同 → 2。

冷恢复四种情形（设计 §5.3）落到 GMIA 命令：

| 情形 | 命令 |
|---|---|
| 有未处置的运行（日志非终态） | `--resolve-live --run <运行ID> --action restore --backup <运行ID>`（备份目录名＝该运行 ID）；C 已是新版且成对、要保留 → `--action accept` |
| 第 5 步不符（C 被别人改过；不管有没有 STOP） | `--resolve-live --mismatch --action restore --backup <ID>` / `accept` / `accept-absent`；没有备份时从 `archive/<日期>.html.gz` 解压到临时备份目录（`backup/<新ID>/` 放两件＋`SHA256SUMS`）再 restore |
| 整机重建、C 为空 | 恢复状态目录；没有就 `--baseline-live --allow-absent --consent …`（或 `--resolve-live --mismatch --action accept-absent`），然后正常发布 |
| 状态目录丢了、C 还在 | `--baseline-live --consent …` |
| 孤立的意图临时件（`runs/.<ID>.tmp`，C＝最近记录） | 普通发布会在锁内自动清掉；回退票下用 `--clear-orphans-live --ticket <TID>` |

## 5. 测试

- 测试模式唯一开关＝`PUBLISH_SH_TEST_ROOT`（`tests/conftest.py` 每个会话新建一个临时根并设好）；根下 `live/A`、`live/C`、`live/gmia-state`、`live/live-state/handover-tickets`，与 livepub 测试模式相同。读端用仓内 `tests/vendor/livepub-33194de5/`（与安装回执逐文件相同，`tests/test_live_gate.py` 钉住）。
- `tests/live_guard.py`：进程内审计钩子，测试写 `/var/www/overview`、`~/docs-site`、`~/.local/state`、`~/.local/lib/livepub` 一律抛错；会话首尾核 livepub 目录、A 的登记、生产票目录没变。
- 故障注入（只在测试模式）：`GMIA_LIVE_TEST_FAULT=<点>:<errno>`、`GMIA_LIVE_TEST_KILL_AT=<点>`、`GMIA_LIVE_TEST_PAUSE_AT=<点>:<秒>`；生产模式出现即 2。
