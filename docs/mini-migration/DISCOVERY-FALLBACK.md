# 任务书：Mini 做「发现新基金」的后备（被拦候选由 Mini 重试）

版本 v0.1（2026-12-30，MINI-WEBDEV 起草）。基于 main 2ca695d。

## §0 当前进度
- **12-30（MINI-WEBDEV）**：用户提出 Mini 做后备，同意先双审再设计。第二期 5 个 EC2 任务的只读审计已完成：Codex gpt-6.2-sol high 结论「需修改」；Claude Opus 结论「通过」。Mini 本地存有 Codex 原文，见 `~/gmia-mini/reports/phase2-audit-20261230/`。重判结果：今天的正常使用没有阻断项，结论见 §2、§9。用户同意写本任务书。下一步：送 Codex 审任务书（1/3），然后交用户确认，确认前不开发。

## §1 目标与不做什么
**目标：**
- EC2 的发现新基金链路照常运行。
- 候选基金在 EC2 上因网站拒绝访问失败时，记下「被拦」，不再和「内容不合格」混在一起。
- Mini 每晚用第一期已验证的合规窗口浏览器，替这些候选再打开一次研究页，结果送回 EC2，写进每天的健康邮件。
- 由用户根据结果决定是否重新启用该候选。

用户能看到的：每天 04:45 的健康邮件里多一节「被拦候选：Mini 重试结果」，逐家列出：
- EC2 被拦的情况：哪一步、状态码；
- Mini 打开的结果：状态码、页面标题、链接数；
- 最近几晚的结果。

**最小可交付（本期 A）：** 记录被拦、Mini 重试、邮件呈现。只做到这三步，候选状态的转移规则一律不改。

**不做（本期）：**
- 不自动把候选放回试运行队列，不改试运行、生成抓取程序、自动上线的判定规则。这些留到 B 期，等 A 期攒够几晚数据、用户看过再定。
- 不搬任何 EC2 任务到 Mini；不改 Mini 的 launchd 定时（只在现有健康探针任务里加一段）。
- 不改 `BROWSER_HOSTS` 名单。名单的增减照旧，逐家由用户定。
- 不改 EC2 发现链现有的 UA 写法（§8 第 2 条，另定）。
- 不新增回传通道或 report 任务，也不改文章批次格式。

## §2 依据（12-30 只读审计，main 2ca695d）
- 98 个候选里，至少 7 个是因为网站拒绝访问而被拒或放进观察名单，不是因为内容：
  - blackstone、morganstanley-im、eaton-vance：403；
  - neuberger-berman：429，记录里写着「内容质量高但打不开」；
  - nuveen：防火墙拦截；
  - ninety-one：403，生成抓取程序 3 次失败；
  - ubs-asset-management：403，同时有其他原因。
- 两路审计都指出：链路里任何一步都没有把「被拦」单独记下来。
  - 初筛只在 `screening_signals.status_code` 里留了状态码。
  - 入口评分的 `fetch_page` 把状态码丢掉了。
  - 试运行把状态码写进 `daily_checks[].error="HTTP N"`；浏览器拿到拦截页时，会记成「可访问、0 篇」。
  - 发现代理和生成抓取程序只有自由文本。
  - 最终的结果都是淘汰或观察，没有自动回路（`guard_candidate_status.py:39-41`，`gmia-trial-manager.py:998`）。
- 现成可复用的部分：
  - 每晚快照已经包含 `fund_candidates.json`（`handoff_export.py:118`），Mini 的健康探针任务也已经读它（`mini_handoff.py` `cmd_health` 的 `needs=("fund_candidates.json",)`）。
  - Mini 健康探针每晚 04:30 BJT 开跑，约 6 分钟跑完（12-26 至 12-30 实测）。任务上限是 1080 秒（`mini_handoff.py:78`）。EC2 04:45 读最新一份 `site-probe.json`（`gmia-fetcher-health.py:1777-1827`）。
  - 合规浏览器的入口是 `gmia_browser_fetch.fetch(url)`：
    - 默认设置的 Chromium，每次只做一次导航，整体上限 60 秒；
    - 遇到挑战页只被动等它自己过，最多等 20 秒；
    - 拦截页抛 `ConnectionError`，403/429 带状态码返回。
- 审计确认，回传不能放进文章批次：批次格式很严，多一个文件，整晚的文章都会被拒收（`handoff_import.py:185-187`）。所以本设计借用健康探针现成的 `site-probe.json`。

## §3 范围
| 改动 | 文件 | 机器 |
|---|---|---|
| 记录被拦：新增候选字段 `access_block` | `screen_fund_candidates.py`、`discover_candidate_entrypoints.py`、`gmia-trial-manager.py`、`candidate-discovery/program.md` | EC2（发现链） |
| 一次性回填 §2 的 7 家 | `config/fund_candidates.json`（用户同意后） | EC2 提交 |
| Mini 重试一段 | `scripts/gmia-fetcher-health.py`（`--site-only` 路径） | Mini（健康探针任务） |
| 邮件呈现与历史 | `scripts/gmia-fetcher-health.py`（`--from-mini` 路径）；`data/candidate-mini-retry.jsonl`（不进 git） | EC2 |
| 测试 | `tests/` 新增 | — |

## §4 设计
### 4.1 EC2 记录被拦（`access_block`）
候选上新增一个字段，最新一次的被拦记录覆盖旧的：
```json
"access_block": {"stage": "screen|entrypoint|trial|agent", "http_status": 403, "block_title": null,
                 "url": "https://…", "at": "2026-12-31T09:03:00+08:00"}
```
- **哪些算被拦**：HTTP 403；HTTP 429（是否交给 Mini 见 §8 第 1 条）；HTTP 200 但页面标题是拦截页或挑战页（「access denied」「attention required」「just a moment」等，和 `gmia_browser_fetch._BLOCK_TITLES` 用同一份词表）。
  - 超时、5xx、DNS 错误不算被拦，照旧处理。
- **在哪里写**：
  1. **初筛**（`screen_fund_candidates.py`）：已经拿到状态码，在写 `screening_signals` 的同一处一并写 `access_block`。
  2. **入口评分**（`discover_candidate_entrypoints.py`）：`fetch_page` 改为同时返回状态码；研究页本身被拦才写，子页被拦不写。
  3. **试运行**（`gmia-trial-manager.py`）：每天的列表检查是 HTTP 403/429 或拦截页标题时写。
  4. **发现代理**（`candidate-discovery/program.md`）：要求代理在 WebFetch 被拒（403/429/拦截页）时写 `access_block`，`stage` 填 `agent`，并照常写 notes。代理只能改 watchlist/rejected 的规则不变。
     - guard 只比对 `status`，所以新字段能通过 guard（`guard_candidate_status.py:57-81`）。
     - WebFetch 是从 Anthropic 的服务器发出的，出口 IP 未核实，这里只记录现象。
- **生成抓取程序这一段本期不改**：失败原因是自由文本，判别成本高。B 期再做。
- **写入方不变**：都由 EC2 发现链现有的写入点写，并跟着现有的提交和推送一起送出，不新增提交点。

### 4.2 一次性回填
用户同意后，在 EC2 给 §2 的 7 家补写 `access_block`：
- `stage` 写 `backfill`；
- `http_status` 按记录里写的值，记录里没写的填 null；
- `url` 用候选的 `research_url`。
由 EC2 提交一次。不改它们的 `status`。

### 4.3 Mini 重试（健康探针任务内的一段）
- **入口**：`gmia-fetcher-health.py --site-only` 跑完现有的逐源和候选探测之后，再做这一段。
- **对象**：快照里 `fund_candidates.json` 中带 `access_block`、并且 `status` 不是 `promoted` 的候选。
- **每晚上限**：最多 8 家，总预算 300 秒，一到预算剩下的就留到下一晚。按 `(日期, 候选 id)` 的哈希轮转，保证每家每晚最多试一次、几晚内轮到一遍。
- **每家只做一件事**：`gmia_browser_fetch.fetch(probe_url, timeout=60)` 一次。`probe_url` 用现成的 `candidate_probe_url()`。
  - 不重试，不追加请求，不点任何东西，不解验证码。
  - 底线照第一期：默认设置的窗口浏览器，不改 UA、视口、请求头，不注入 cookie，不用代理。
- **记录**：写进 `site-probe.json` 新增的顶层键 `blocked_retry`，每家一条：
  `{"http_status", "block" (拦截页标题或 null), "final_url", "bytes", "title", "same_host_links", "elapsed_ms", "error"}`。
  其中 `same_host_links` 是正文里指向同一域名的链接数，只作参考信号，不判定「有没有文章列表」。
- **不影响退出码**：重试的结果不进现有的 `per_candidate`，不影响健康任务的退出码，也不触发报警（`gmia-fetcher-health.py:2002` 的逻辑不变）。
- **时间**：现有探针约 6 分钟，加上 300 秒预算约 11 分钟，04:41 前跑完，赶得上 EC2 04:45 读取。比 1080 秒的上限还留着约 7 分钟余量。

### 4.4 EC2 呈现
- `gmia-fetcher-health.py --from-mini` 读 `blocked_retry`，没有这个键就当作空。
  - 两边新旧版本都兼容：旧版 EC2 会忽略这个新键（`load_mini_probe` 只读 `per_source` 和 `per_candidate`），旧版 Mini 不产出这个键。所以部署先后不限。
- **邮件**新增一节「被拦候选：Mini 重试结果」，逐家一行：
  - EC2 的 `access_block`（哪一步、状态码、日期）；
  - Mini 本晚的结果；
  - 近 7 晚 Mini 打开成功几晚（读历史文件）。
  - 连续 3 晚打开成功，并且 `same_host_links` 至少 10 的，标「建议你看一下是否重新启用」。只是提示，不自动改任何东西。
- **历史**：每晚追加到 `data/candidate-mini-retry.jsonl`（`data/` 不进 git），一行一家，带快照 ID 和 Mini 的 run id。按 run id 去重，同一晚读两次不重复追加。
- 不影响 `gmia-fetcher-health` 的退出码。

### 4.5 B 期（本期不做，只列方向）
- 「被拦」不再计入试运行失败、生成抓取程序的 3 次失败和上线后的撤线。
- 用户确认重新启用后的流程：加进 `BROWSER_HOSTS` 名单（逐家由用户定）、试运行在哪台机器跑。
- 生成抓取程序这一段的被拦识别。

## §5 步骤
1. 任务书（本文件）→ 2. Codex 审任务书（最多 3 轮）→ 3. 用户确认，并定 §8 → 4. 开分支开发，测试先红后绿 → 5. Codex 审代码 → 6. 用户同意后推送、PR、合并（合并后 Mini 下一晚自动用上 origin/main）→ 7. 用户同意后 EC2 拉代码，同意后做回填 → 8. 观察 3 晚，验收 → 9. 收尾，再决定要不要开 B 期。

## §6 验收条件
1. **测试**：
   - 4 个写入点都覆盖：403、429、拦截页标题（200）写入 `access_block`；超时、5xx 不写。
   - Mini 一段：上限 8 家和 300 秒预算生效；一家超时不影响其他家；不改变 `per_candidate` 和退出码；调用只有一次 `gmia_browser_fetch.fetch`，不设置 UA、视口、请求头。
   - EC2 一段：有 `blocked_retry` 能出邮件这一节；没有这个键时邮件和退出码与现在逐字相同；历史文件同一个 run 不重复追加。
2. **真实环境**：
   - 部署和回填之后，3 晚内 7 家都至少被 Mini 试过一次，结果出现在 04:45 的邮件里。
   - 这 3 晚 Mini 健康探针都在 04:45 BJT 前跑完，现有逐源和候选探测的结果、EC2 健康任务的退出码，和部署前同口径一致。
   - 这期间文章库、`sources.json` 和候选 `status` 都没有因为本功能而改变（回填只加 `access_block`）。
3. **底线**：代码审查和测试都确认，重试路径只走 `gmia_browser_fetch` 的默认导航。

## §7 要防的风险与不防的
**要防：**
- **Mini 健康探针超时**，拖累现有的探测。例：8 家都卡满 60 秒。对策：300 秒总预算，先跑现有探测，后跑重试，一到预算就停。
- **误判「能打开」**。例：200，但页面只是脚本空壳。对策：本期只呈现结果，不自动改状态；邮件里附标题和链接数，由用户判断。
- **天天去敲同一个拦人的网站**。对策：每家每晚最多一次导航，每晚最多 8 家。连续被拦的网站降为每周一次，放进 B 期，记为已知限制。
- **新字段破坏现有流程**。例：guard 把新字段当成状态改动。对策：guard 只比对 `status`，用测试固定；回填不改 `status`。
- **改坏健康邮件**。对策：没有 `blocked_retry` 时，邮件和退出码与现在逐字相同，用测试固定。

**不防（已知限制）：**
- 网站以后连窗口浏览器也拦：照实呈现，不绕过。
- WebFetch 被拒是 Anthropic 服务器那一侧的情况，Mini 能打开不代表代理能打开。本期只给用户参考。
- 历史上已经被淘汰、但没有记录的候选：本期只回填 §2 的 7 家。
- 生成抓取程序一段的被拦，本期不识别。

## §8 待用户定（每次只问一件）
1. **429 交不交给 Mini 重试。**
   - 403 和拦截页多半是网站拦无界面浏览器，换窗口浏览器打开，属于第一期已认可的做法。
   - 429 是网站在限流：「慢一点」。换一台机器、换一个 IP 去试，接近「不换 IP」那条底线。
   - 可选：(a) 429 也重试，但每家每晚最多 1 次，并且至少隔一天；(b) 429 只记录，不交给 Mini。
   - 建议 (b)，代价是 neuberger-berman 这一家本期覆盖不到。
2. **EC2 发现链写死的 Chrome UA 怎么处理。** 审计发现：发现链普通请求写死了 Chrome UA；生成抓取程序时，代理写的浏览器代码设了 headless 和 UA。这和 12-20「伪装类全去掉」不一致，但当时那条决定只覆盖抓取。
   - 建议本期不动，另开一个小修由用户定：去掉后 EC2 被拦的可能更多。
3. **同不同意回填 §2 的 7 家**：只加 `access_block`，不改 `status`。
4. **每晚上限 8 家、总预算 300 秒**，行不行。

## §9 已知限制（12-30 双审，重判后不阻断，记入、本期不安排修）
- 生成抓取程序成功重试时，手册会改 `trial-state.json`，但 wrapper 不提交它（`fetcher-synthesis/program.md:203-213`，`scripts/wrapper-fetcher-synthesis.sh:229-239`）。下一次发现新基金的推送会因为脏树报一次假的 exit 3，之后自己恢复。两路都报了。
- 三条链（发现、生成抓取程序、自动上线）没有共用的写入锁和推送锁。生成抓取程序和自动上线是裸 `git push`，可能把发现那边 guard 暂缓的提交一起推出去。按现在的时间表不会撞车，但触发条件少见（两路都报了）。
- `scripts/run-candidate-discovery.sh` 的子脚本失败后，整段仍然 exit 0（Codex）。
- Phase 1 三个阶段共用 180 秒预算，每个阶段在结尾才保存，遇到慢吞吞的防火墙会整段白跑。`screened` 状态也不在停滞检查的范围内（Claude）。今天没有 `screened` 的候选。
- 试运行第 1 天：模板候选不在 `FETCHERS` 里，浏览器拿到拦截页时记成 0 篇，就会提前中止，并把模板退役（`gmia-trial-manager.py:1760-1787`，Claude）。B 期一并处理。
- 搬到 Mac 上要处理的：`flock`、`grep -oP`、GNU `timeout`、`/home/ubuntu` 路径、系统 python 3.9 不支持 `X | None` 写法。本期不在 Mini 上跑这些。

## §10 处理记录
（送审后逐轮记录。）
