# 任务书：Mini 做「发现新基金」的后备（被拦候选由 Mini 重试）

版本 v0.2（2026-12-30，MINI-WEBDEV）。基于 main 2ca695d。

## §0 当前进度
- **12-30（MINI-WEBDEV）**：用户提出 Mini 做后备，同意先双审再设计。
  - 第二期 5 个 EC2 任务只读审计完成：Codex gpt-6.2-sol high 结论「需修改」，Claude Opus 结论「通过」（Codex 原文存在 Mini 本地 `~/gmia-mini/reports/phase2-audit-20261230/`）。重判结果：今天的正常使用里没有阻断项（§2、§9）。
  - 用户同意写任务书。v0.1 送 Codex 审 1/3，结论需修改：阻断 6 条、次要 1 条。处理见 §10，改成 v0.2。
  - 下一步：送 Codex 核对式复审 2/3；复审后交用户确认，并定 §8。确认前不开发。

## §1 目标与不做什么
**目标：**
- EC2 的发现新基金链路照常运行。
- 候选基金在 EC2 上因为网站拒绝访问而失败时，记下「被拦」，不再和「内容不合格」混在一起。
- Mini 每晚用第一期验证过的合规窗口浏览器，替这些候选再打开一次被拦的那个网址，结果送回 EC2，由用户决定是否重新启用。

**用户能看到的：**
1. EC2 每天 04:45 的健康邮件只要发出，就多一节「被拦候选：Mini 重试结果」。逐家列出：
   - EC2 被拦的情况：哪一步、状态码、日期；
   - Mini 这一晚的结果：状态码、页面标题、链接数；
   - 近 7 晚打开成功的晚数。
2. 某家候选第一次达到「近 7 晚有 3 晚打开成功、链接数 ≥10」时，另发一封提示邮件：「建议你看一下是否重新启用 X」。没有达标就不发，避免每天多一封。

**最小可交付（本期 A）：** 记录被拦（初筛、入口评分、发现代理 3 处），加上一次性回填，再加 Mini 重试和邮件呈现。候选状态的转移规则一律不改。

**不做（本期）：**
- 不自动把候选放回试运行队列；试运行、生成抓取程序、自动上线的判定规则都不改。等 B 期，A 期攒够几晚数据、用户看过之后再定。
- 试运行和生成抓取程序这两处的被拦识别（§9）。
- 不搬任何 EC2 任务到 Mini；不改 Mini 的 launchd 定时，只在现有健康探针任务里加一段。
- 不改 `BROWSER_HOSTS` 名单。名单增减照旧，逐家由用户定。
- 不改 EC2 发现链现有的 UA 写法（§8 第 2 条，另定）。
- 不新增回传通道或 report 任务，也不改文章批次格式。

## §2 依据（12-30 只读审计，main 2ca695d）
- 98 个候选里，至少 7 个是因为网站拒绝访问，被拒或进了观察名单，不是因为内容（逐家见 §4.2）。
- 两路审计都指出：整条链路没有把「被拦」单独记下来。
  - 初筛只在 `screening_signals.status_code` 留了状态码。
  - 入口评分的 `fetch_page` 把状态码丢掉了。
  - 试运行和生成抓取程序里，被拦和「没内容」分不开。
  - 发现代理只留了自由文本。
  - 结果都是淘汰或进观察名单，没有自动回路（`guard_candidate_status.py:39-41`，`gmia-trial-manager.py:998`）。
- 现成可以复用的：
  - 每晚快照已经包含 `fund_candidates.json`（`handoff_export.py:118`），Mini 的健康探针任务也已经读它（`mini_handoff.py` `cmd_health` 的 `needs=("fund_candidates.json",)`）。
  - Mini 健康探针每晚 04:30 BJT 开跑，约 6 分钟完成（12-26 至 12-30 实测）。任务上限 1080 秒（`mini_handoff.py:78`）。
  - EC2 04:45 读最新一份 `site-probe.json`（`gmia-fetcher-health.py:1777-1827`）。回执超时或缺失时，整份探测判为不可用，EC2 退出 1。所以新增的这一段绝不能拖累原回执。
  - 合规浏览器：`gmia_browser_fetch`。默认 Chromium，一次导航，挑战页只被动等，整体最多 60 秒。
- 回传不能走文章批次：批次多一个文件，整晚的文章都会被拒收（`handoff_import.py:185-187`），所以借用健康探针现成的 `site-probe.json`。

## §3 范围
| 改动 | 文件 | 机器 |
|---|---|---|
| 记录被拦：新增候选字段 `access_block` | `screen_fund_candidates.py`、`discover_candidate_entrypoints.py`、`candidate-discovery/program.md` | EC2（发现链） |
| 一次性回填 §4.2 的名单 | `config/fund_candidates.json`（用户同意后） | EC2 提交 |
| 结构化探测函数（不改 `fetch()`） | `gmia_browser_fetch.py` | 共用 |
| Mini 重试一段 | `scripts/gmia-fetcher-health.py`（`--site-only` 路径） | Mini（健康探针任务） |
| 邮件呈现、提示邮件、历史 | `scripts/gmia-fetcher-health.py`（`--from-mini` 路径）；`data/candidate-mini-retry.jsonl`（不进 git） | EC2 |
| 测试 | `tests/` 新增 | — |

## §4 设计
### 4.1 EC2 记录被拦（`access_block`）
候选上新增一个字段，最新一次被拦的记录覆盖旧的：
```json
"access_block": {"stage": "screen|entrypoint|agent|backfill", "http_status": 403, "block_title": null,
                 "url": "https://…", "at": "2026-12-31T09:03:00+08:00"}
```
- **哪些算被拦**：
  - HTTP 403；
  - HTTP 429（交不交给 Mini 见 §8 第 1 条；交不交都照记）；
  - HTTP 200，但页面标题是拦截页或挑战页。词表和 `gmia_browser_fetch._BLOCK_TITLES` 共用同一份。
  - 超时、5xx、DNS 错误不算被拦，照旧处理。
- **写入点**：
  1. **初筛**（`screen_fund_candidates.py`）：拿到响应后马上判定并写 `access_block`。写在「永久跨域跳转直接 rejected」这个分支之前（`:249-269`），不会被这个分支跳过。
  2. **入口评分**（`discover_candidate_entrypoints.py`）：只看研究页本身那一次请求，子页和首页导航页被拦不记。
     - 另加一个小函数，同时返回 HTML 和状态码、标题。只有研究页那一次调用改用它。
     - `fetch_page()` 本身和其他调用点不动，原有语义不变。
     - 研究页被拦时，即使后面提前返回，也先把 `access_block` 写进候选。
  3. **发现代理**（`candidate-discovery/program.md`）：要求代理在研究页被 WebFetch 拒绝（工具报 403/429，或返回的是拦截页）时写 `access_block`，`stage` 填 `agent`，`http_status` 拿不到就填 null，并照常写 notes。
     - 状态规则照旧：代理只能把已有候选改成 watchlist 或 rejected。
     - guard 只比对 `status`，所以新字段能通过（`guard_candidate_status.py:57-81`）。
     - WebFetch 实际给出哪些状态码和标题，尚未核实；它从 Anthropic 的服务器发出，出口 IP 未核实。这一处只作参考记录（§6 不要求真实环境下出现）。
- **写入方不变**：都由 EC2 发现链现有的写入点写，跟着现有的提交和推送送出，不新增提交点。

### 4.2 一次性回填（用户同意后，EC2 提交一次，不改 `status`）
只回填记录里有明确拒绝证据的，`url` 一律用当时被拒的那个网址：

| 候选 | `url` | `http_status` | 证据（`config/fund_candidates.json` notes） |
|---|---|---|---|
| blackstone | https://www.blackstone.com/insights/ | 403 | "Insights page 403 to bots" |
| morganstanley-im | https://www.morganstanley.com/im/en-us/institutional-investor/insights/all-insights.html | 403 | "WebFetch 403 again 12-08" |
| neuberger-berman | https://www.nb.com/en/global/insights | 429 | screening_signals.status_code=429，"Vercel WAF returns 429" |
| nuveen | https://www.nuveen.com/en-us/insights | null | "WAF still blocks fetch (2026-12-11)" |
| eaton-vance | https://www.eatonvance.com/insights | 403 | "Insights page 403 to fetch" |
| ninety-one | https://ninetyone.com/en/insights | 403 | "insights index 403" |

- **UBS 不回填**：拒绝来自 API，同时还有「页面靠脚本加载、没有带日期的索引」等其他原因，淘汰原因不单一（§9）。
- 如果 §8 第 1 条选「429 不交给 Mini」，neuberger-berman 照样回填，但不进重试。

### 4.3 Mini 重试（健康探针任务内的一段）
- **只在 Mini 上跑**：环境里同时有 `GMIA_RUN_ENV=mini` 和 `GMIA_HEADFUL=1` 时才执行，其他情况跳过（EC2 或手动跑 `--site-only` 都不会触发）。
- **先交原结果**：`--site-only` 照旧跑完原有的逐源和候选探测，先把不含新段的 `site-probe.json` 写好，然后才做重试。
  - 重试全部结束后，再原子地重写一次，加上新键 `blocked_retry`。
  - 重试这段整体包在 try 里；出任何异常，原文件保持原样，退出码不变。
- **对象**：快照里 `fund_candidates.json` 中带 `access_block`、`status` 不是 `promoted` 的候选，按 §8 第 1 条过滤 429。
  - 排序：`access_block.at` 最早的优先。
  - 每晚最多 8 家。本期名单最多 6 家，所以每晚都会全部试到。
- **时间上限**：
  - 截止时间是绝对的：健康脚本开始后 780 秒，而任务上限是 1080 秒，给回执上传和清理留出 300 秒。
  - 每家开始前，如果离截止不到 90 秒，就停下，剩下的记 `skipped: no time`。
  - 单次超时取 60 秒与（剩余时间 − 30 秒）中较小的那个。
  - 按现在约 6 分钟的实测，6 家最坏情况下各用满 60 秒，也在截止之前跑完。
- **每家只做一件事**：对 `access_block.url` 调一次新函数 `gmia_browser_fetch.probe(url, timeout)`。
  - 这个函数复用 `fetch()` 的子进程和默认导航，但不抛异常，直接返回 `{"http_status", "block", "final_url", "bytes", "title", "error"}`。
  - 现有的 `fetch()` 和它的调用方一律不动。
  - 底线照第一期：
    - 只用默认设置的窗口浏览器：不改 UA、视口、请求头，不注入 cookie，不用代理；
    - 每家只导航一次：不重试，不点任何东西，不解验证码。
- **记录**：每家写一条，附带 Mini 看到的那份 `access_block` 副本。EC2 拿这份副本配对，就算 EC2 之后改了记录，也不会配错：
  `{"candidate_id", "access_block_seen", "http_status", "block", "final_url", "bytes", "title", "same_host_links", "elapsed_ms", "error", "checked_at"}`。
  - `same_host_links` 是正文里指向同一域名的链接数，只作参考。
- **不影响现有探测**：不进 `per_candidate`，不影响健康任务的退出码，也不触发报警（`gmia-fetcher-health.py:2002` 的逻辑不变）。

### 4.4 EC2 呈现
- **读取**：`gmia-fetcher-health.py --from-mini` 读 `blocked_retry`，没有这个键就当作空。
  - 旧版 EC2 忽略新键（`load_mini_probe` 只读 `per_source` 和 `per_candidate`）；旧版 Mini 不产出新键。部署先后不限。
- **历史**：每晚追加到 `data/candidate-mini-retry.jsonl`（`data/` 不进 git），一行一家，带 Mini run id。按 `(run_id, candidate_id)` 去重，同一个 run 读两次不会重复写。
- **健康邮件**：只要这次发信（`should_email()` 的条件不变），就带上「被拦候选：Mini 重试结果」一节。
- **提示邮件**：某家第一次达到「近 7 晚有 3 晚打开成功（2xx、无拦截标题），并且最近一次的 `same_host_links` ≥10」时，单独发一封短邮件。
  - 「第一次」按历史文件判断：之前没有为这家发过就发，发过之后在历史里记一笔。
  - 这封邮件发送失败只记日志，不改变退出码；原有告警及其发送失败时的退出码语义不变。
- 只是提示，不自动改任何候选。

### 4.5 B 期（本期不做，只列方向）
- 「被拦」不再计入试运行失败、生成抓取程序的 3 次失败和上线后的撤线。
- 试运行（模板和已注册抓取器两条路径）、生成抓取程序这两处的被拦识别。
- 用户确认重新启用后的流程：加进 `BROWSER_HOSTS`（逐家由用户定）、试运行在哪台机器跑。
- 连续被拦的网站降为每周重试一次。

## §5 步骤
1. 任务书（本文件）
2. Codex 审任务书（最多 3 轮）
3. 用户确认，并定 §8
4. 开分支开发，测试先红后绿
5. Codex 审代码
6. 用户同意后推送、开 PR、合并。合并后，Mini 下一晚自动用上 origin/main
7. 用户同意后 EC2 拉代码；再经同意后做回填
8. 观察 3 晚并验收
9. 收尾，再决定要不要开 B 期

## §6 验收条件
1. **测试**：
   - 初筛和入口评分：403、429、200 拦截页标题都写入 `access_block`；超时和 5xx 不写。初筛的跨域跳转分支也覆盖。入口评分中 `fetch_page()` 的其他调用点行为不变。
   - 代理：手册里有这条规则；带 `access_block` 的改动能通过 guard。
   - Mini 一段：
     - 不在 Mini 环境时不执行；
     - 先写原结果；重试段出异常时，原文件逐字不变；
     - 绝对截止生效（用假时钟测）；
     - 8 家上限生效；
     - `per_candidate` 和退出码不变；
     - 调用只有 `gmia_browser_fetch.probe`，不设 UA、视口、请求头；
     - `probe` 在 200 拦截页、403、超时 3 种情况下都返回结构化结果，`fetch()` 原有测试照过。
   - EC2 一段：
     - 有 `blocked_retry` 时，发信即带这一节；
     - 没有这个键时，邮件和退出码与现在逐字相同；
     - 历史文件按 `(run_id, candidate_id)` 去重；
     - 提示邮件只在第一次达标时发；发送失败不改退出码。
2. **真实环境**（部署和回填之后的 3 晚）：
   - §4.2 名单里交给 Mini 的每一家，每晚都在 `blocked_retry` 里有一条；结果写进历史；这几晚只要有健康邮件，就带这一节。
   - 3 晚的 Mini 健康回执都在 04:45 BJT 前到达，没有超时。
   - 原有逐源和候选探测的结果、EC2 健康任务的退出码，和部署前同口径一致。
   - 文章库、`sources.json` 和候选的 `status` 都没有因为本功能而改变（回填只加 `access_block`）。
3. **底线**：代码审查和测试都确认重试路径只走 `gmia_browser_fetch` 的默认导航。

## §7 要防的风险与不防的
**要防：**
- **拖累原健康回执**（例：重试拖到任务超时，EC2 判整份探测不可用）。对策：
  - 先写原结果；
  - 绝对截止留 300 秒余量；
  - 单次超时随剩余时间缩短；
  - 重试段整体兜住异常。
- **误判「能打开」**（例：200，但页面只是脚本空壳）。对策：本期只呈现结果，不自动改状态；附上标题和链接数，提示门槛要求连续几晚成功。
- **天天去敲同一个拦人的网站**。对策：每家每晚最多导航一次，每晚最多 8 家；降为每周一次放进 B 期。
- **新字段破坏现有流程**（例：guard 把它当成状态改动）。对策：guard 只比对 `status`，用测试固定；回填不改 `status`。
- **改坏健康邮件**。对策：没有新键时，邮件和退出码逐字不变，用测试固定；提示邮件失败不进退出码。
- **重试结果配错记录**。对策：每条都带 Mini 看到的 `access_block` 副本，历史按 run id 去重。

**不防（已知限制）：**
- 网站以后连窗口浏览器也拦：照实呈现，不绕过。
- WebFetch 被拒是 Anthropic 服务器那一侧的事：Mini 能打开，不代表代理能打开。
- 只有健康邮件发出的那晚，用户才看得到当晚明细；没发信的晚上只进历史，靠提示邮件兜底。
- 历史上淘汰了但没有证据记录的候选，本期不回填。

## §8 待用户定（每次只问一件）
1. **429 交不交给 Mini 重试。**
   - 403 和拦截页，多半是网站在拦无界面浏览器。换成窗口浏览器去打开，是第一期已经认可的做法。
   - 429 是网站在限流，意思是「慢一点」。换一台机器、换一个 IP 去试，接近「不换 IP」这条底线。
   - 可选：(a) 429 也重试，每家每晚最多 1 次；(b) 429 只记录，不交给 Mini。
   - 建议 (b)。代价是 neuberger-berman 本期覆盖不到。
2. **EC2 发现链写死的 Chrome UA。** 审计发现，发现链的普通请求写死了 Chrome UA；生成抓取程序时，代理写的浏览器代码也设了 headless 和 UA。这和 12-20「伪装类全去掉」不一致，但那条决定当时只覆盖抓取。
   - 建议本期不动，另开一个小修，由用户定：去掉之后，EC2 被拦的可能更多。
3. **同不同意按 §4.2 回填 6 家**：只加 `access_block`，不改 `status`。
4. **每晚上限 8 家、截止在开始后 780 秒**，行不行。

## §9 已知限制（12-30 双审和任务书审 1/3，重判后不阻断，记入、本期不安排修）
- **试运行的被拦识别不在本期**（审 1/3 第 3 条，从 A 期移出）：
  - 模板和已注册抓取器两条路径绕过 `count_articles()`；
  - 每天的检查只存 `trial-state.json`，不进快照里的候选。
  - 本期的 7 家都不是从试运行这条路被拦的。放进 B 期。
- **试运行第 1 天的模板退役**：模板候选不在 `FETCHERS` 里。浏览器拿到拦截页时记成 0 篇，就会提前中止并退役模板（`gmia-trial-manager.py:1760-1787`，Claude 审计）。放进 B 期。
- **UBS 不回填**：拒绝来自 API，淘汰原因还有别的，不单一。
- **合成后的假推送失败**：生成抓取程序成功重试时会改 `trial-state.json`，wrapper 却不提交（`fetcher-synthesis/program.md:203-213`，`scripts/wrapper-fetcher-synthesis.sh:229-239`）。下一次发现的推送会因为脏树报一次假的 exit 3，之后自己恢复。两路审计都报了。
- **三条链没有共用锁**：发现、生成抓取程序、自动上线之间没有共用的写入锁和推送锁。后两者是裸 `git push`，可能把发现那边 guard 暂缓的提交一起推出去。按现在的时间表不会撞车，触发条件也少见。两路审计都报了。
- **子脚本失败仍算成功**：`scripts/run-candidate-discovery.sh` 的子脚本失败了，整段仍然 exit 0（Codex）。
- **Phase 1 共用 180 秒预算**：三个阶段在结尾才保存，遇到慢吞吞的防火墙会整段白跑；`screened` 也不在停滞检查里（Claude）。今天没有 `screened` 候选。
- **搬到 Mac 要处理的**：`flock`、`grep -oP`、GNU `timeout`、`/home/ubuntu` 路径、系统 python 3.9 不支持 `X | None`。本期不在 Mini 上跑这些。

## §10 处理记录
### 审 1/3（12-30，gpt-6.2-sol high，基于 243feaa，v0.1）结论：需修改
本轮离交付近了一步：邮件能不能送到、回执安不安全、回填名单，这三块都写实了。

| # | 意见 | 重判 | 处理 |
|---|---|---|---|
| 1 | 健康正常的晚上不发信，用户看不到重试结果 | 阻断：用户看不到的东西等于没交付 | §1、§4.4：发信即带这一节，第一次达标另发提示邮件；提示邮件失败不进退出码 |
| 2 | 重试可能拖累原健康回执，EC2 判整份不可用 | 阻断：慢的晚上就会碰到 | §4.3：先写原结果，绝对截止 780 秒，单次超时随剩余时间缩短，整段兜异常 |
| 3 | 试运行两条路径漏记，每天的检查不进候选 | 属实；本期移出比补上简单 | 从 A 期移出，记进 §9，放 B 期 |
| 4 | 7 家三晚的验收和选取规则冲突，部分家缺 URL | 阻断：验收不可验 | §4.2 逐家写明网址和证据，UBS 不回填；按最早被拦排序，名单不超过上限，每晚全试 |
| 5 | 200 拦截页拿不到结构化结果；配对可能错位 | 阻断：结果字段会缺 | §4.3：新增 `probe()` 不抛异常，`fetch()` 不动；每条附 `access_block` 副本；历史按 `(run_id, candidate_id)` 去重 |
| 6 | 初筛跨域分支漏记；入口评分改 `fetch_page` 有回归风险；代理实况未核 | 初筛、入口两点阻断；代理一点不阻断 | §4.1：写在分支之前；只给研究页加新函数，`fetch_page` 不动；代理一处只作参考，§6 不要求真实环境出现 |
| 7 | 新分支应限定在 Mini 环境 | 次要，改起来简单 | §4.3：同时要求 `GMIA_RUN_ENV=mini` 和 `GMIA_HEADFUL=1` |
