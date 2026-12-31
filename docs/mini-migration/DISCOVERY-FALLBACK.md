# 任务书：Mini 做「发现新基金」的后备（被拦的环节交给 Mini 闭环完成）

版本 v0.6（2026-12-30，MINI-WEBDEV）。基于 main 2ca695d。v0.1–v0.3 的设计已撤回，审核记录保留在 §10。

## §0 当前进度
- **12-30（MINI-WEBDEV）**：
  - 用户提出让 Mini 做后备，先双审再设计。审计完成（§2）。
  - v0.1–v0.3 只做到「Mini 重试一次、发邮件」，并把重试塞进健康探针任务。送 Codex 审了 3 轮，3 轮都是「需修改」，已硬停。剩下的问题都来自重试和 04:45 回执抢时间（§10）。
  - 用户两次要求重新考虑。Claude 承认：v0.1–v0.3 悄悄缩小了用户已同意的范围（被拦不算内容不合格、结果送回 EC2、能打开的放回试运行），而且只有重试，闭不了环。
  - 用户确认新方向：被拦的环节真正交给 Mini 去做，形成完整闭环。v0.4 按这个方向重写。
- **12-30 夜（BJT 12-31 14:10）**：用户同意 v0.4 送 Codex 审第 1 期设计，最多 3 轮。送审前对照代码补了 3 处（v0.4.1）：
  - 被拦时这一步保持原状态，停滞检测跳过挂着请求的候选（否则初筛 403 当场就被找入口改成 inaccessible）；
  - 第 1 期救回的候选不进 EC2 试运行；
  - 附件上限低于接收端上限。
  - **审 1/3（gpt-6.2-sol high，基于 41d643a）：需修改，8 条。** Claude 重判：7 条阻断、1 条记已知限制；v0.5 已按 §10 处理。本轮离交付近了一步：第 1 期 4 个环节的接入点、请求生命周期和部署顺序都对上了代码。
  - **审 2/3（gpt-6.2-sol medium，基于 5a5f241）：需修改。** 1/3 的 8 条里 5 条已解决；第 2、3、6 条没改完，另有 1 条新回归。Claude 重判：3 条阻断，1 条记已知限制。v0.6 已按 §10 处理。本轮离交付近了一步：请求的结束规则和代理的评分规则不再自相矛盾。
- **下一步**：送审 3/3（最后一轮，核对式）；审完不论结论都做「回任务书核对」并停审；然后用户确认任务书并定 §8 第 1–3 条，再做 §5 第 0 步现场测试。确认前不开发。

## §1 目标与不做什么
**目标：** 发现新基金这条链路照常由 EC2 先跑。哪一步因为网站拒绝访问（403、429、拦截页）失败，就由 Mini 替这一步去访问网站，把看到的东西送回 EC2，EC2 用它把这一步做完。整条链路由此闭环：发现、初筛、找入口、质量评估、试运行、生成抓取程序、自动上线、上线后的检查，再到每晚由 Mini 抓取。

**用户能看到、用到的：**
1. 被网站拒绝的候选不再直接淘汰，而是自动转给 Mini 处理。之前因为被拦而淘汰的 6 家，有机会重新进入流程。
2. 一个候选只能在 Mini 上打开的时候，EC2 发邮件问用户一次：「X 只能用 Mini 的浏览器打开，要不要让它在 Mini 上试运行？」只有用户同意后，才把这家加进 Mini 的浏览器名单，开始试运行。
3. 试运行通过后照常自动上线，之后每晚由 Mini 抓取，页面上出现这家的文章。
4. 每天的发现新基金邮件里多一节「Mini 代办」，列出今天交给 Mini 的项目，以及 Mini 送回来的结果。

**分期交付：** 每期单独开 PR、单独审、单独验收，前一期验收通过再开下一期，见 §5。
- **第 1 期，最小可交付：** 共用基础 + 发现、初筛、找入口、质量评估四步闭环 + 回填 6 家。
- **第 2 期：** 试运行在 Mini 上做，加上用户逐家同意的入口。
- **第 3 期：** 自动上线和上线后的检查。
- **第 4 期：** 生成抓取程序（最难的一环，放在最后）。

**不做：**
- EC2 上现在能跑通的候选，流程一律不变。
- 不搬 EC2 任务的写入权：`config/` 下所有文件、git 提交和推送，仍然只由 EC2 写。
- 不改文章批次格式；不改现有 5 个 Mini 任务。健康探针只加一条候选过滤（§4.2），别的不动。
- 不自动扩大 Mini 的浏览器名单：每加一家，都要用户当次同意。
- 不绕过：Mini 打不开就照实记录，不重试第二种办法。底线见 §4.0。
- EC2 发现链现在写死的 Chrome UA，这期不改（§8 第 3 条）。

## §2 依据（12-30 只读审计，main 2ca695d）
- 98 个候选里，至少 7 个是因为网站拒绝访问被淘汰或放进观察名单，并不是因为内容。其中 6 家有明确的被拒证据（§4.6）。
- 两路审计结论一致：链路里没有任何一步把「被拦」单独记下来，最后都算成内容不合格或抓取失败，而且没有自动回路。试运行、生成抓取程序、上线后的检查都在 EC2 跑，一家被拦的候选进到这几步还会再被拦。
- 可以直接复用的接缝（均已核对代码）：
  - 发现首页提取链接 `discover_fund_sites.extract_research_links(html, …)`、初筛判定 `screen_fund_candidates.screen_page(url, status_code, html)`、入口评分 `score_candidate_page`：都是「给 HTML 出结果」的纯函数，EC2 可以直接拿 Mini 送回的 HTML 再判一次。
  - 试运行每天的检查是 `count_articles_with_fetcher(trial)` 返回的一个 dict，质量打分是 `assess_article_texts(texts)`。Mini 做前者，EC2 做后者（打分用的 Haiku 钥匙只在 EC2）。
  - 每晚快照已经包含 `fund_candidates.json`（`handoff_export.py:115-121`），EC2 给 Mini 的请求可以放在候选上一起送过去，不用改快照格式。
  - Mini 回传 EC2 有现成的 report 通道：正文审核、对比门槛就是这样送的。EC2 每天 07:50 BJT 由 `handoff_reports.py` 统一收（有锁，有已处理账本），赶在 09:03 发现新基金之前。
  - 文章批次格式很严，多一个文件，整晚的文章都会被拒收，所以本设计不碰批次。
- Mini 现有任务的北京时间：nightly-test 03:30、fetch 03:45、health 04:30、content-audit 周日 06:05、ab-gate 周一 07:20。05:10 到 05:40 没有任务。

## §3 范围（按期）
| 期 | 改动 | 文件（起始范围） | 机器 |
|---|---|---|---|
| 1 | 被拦记录 `access_block`，给 Mini 的请求 `mini_request` | `status_util.py`（共用小函数）、`discover_fund_sites.py`、`screen_fund_candidates.py`、`discover_candidate_entrypoints.py`、`candidate-discovery/program.md`、`detect_stalled_candidates.py`（跳过挂着请求的）、`gmia-trial-manager.py`（只在 `get_trial_queue` 加一条过滤）、`scripts/gmia-fetcher-health.py`（只在 `load_validated_candidates` 加一条过滤，探针在 Mini 跑） | EC2 |
| 1 | Mini 代办任务 `gmia-candidate-assist` | `mini_handoff.py`（新 `cmd_candidate_assist`）、`scripts/candidate_assist.py`（新）、`gmia_browser_fetch.py`（新增 `probe()`：主文档原始正文＋跳转链，`fetch()` 不动）、`mini/launchd/com.gmia.candidate-assist.plist.in`（新） | Mini |
| 1 | EC2 收结果、用结果 | `handoff_common.py` 与 `scripts/gmia-handoff-receive.py` 的 `REPORT_TASKS`（接收端 `REQUIRED_ON_SUCCESS` 加 `assist.json`）、`handoff_reports.py` 的 `TASKS`、`HANDLERS` 与新处理函数、`scripts/wrapper-candidate-discovery.sh`（Phase 1 前加一步「用 Mini 结果」）、发现邮件 | EC2 |
| 1 | 回填 6 家 | `config/fund_candidates.json`（用户同意后） | EC2 |
| 2 | Mini 试运行 + 用户逐家同意 | `gmia-trial-manager.py`、`gmia_browser_fetch.BROWSER_HOSTS`（逐家同意后改） | 两边 |
| 3 | 上线与上线后检查 | `auto-promote/program.md`、`scripts/verify_promotions.py` | EC2 |
| 4 | 生成抓取程序 | `fetcher-synthesis/program.md`、`synthesize_fetchers.py`、`scripts/try_template.py` | 两边 |

## §4 设计
### 4.0 底线（全部期数适用）
- Mini 访问网站只走 `gmia_browser_fetch`：默认设置的窗口 Chromium，不改 UA、视口、请求头，不注入 cookie，不用代理或 VPN，挑战页只被动等（最多 20 秒），绝不解验证码。
- 每个网址每晚最多导航一次，不当晚重试。429 也照这条：每家每晚最多 1 次（§8 第 1 条）。
- Mini 只在 `GMIA_RUN_ENV=mini` 且 `GMIA_HEADFUL=1` 时执行代办。

### 4.1 共用基础：记录被拦、发出请求、送回结果（第 1 期）
**① EC2 记录被拦。** 候选上新增字段 `access_block`，记最新一次：
```json
"access_block": {"stage": "discover|screen|entrypoint|agent|trial|probe|synthesis|backfill",
                 "http_status": 403, "block_title": null, "url": "https://…", "at": "…+08:00"}
```
- 算被拦：403；429；200 但标题是拦截页或挑战页。拦截页词表和 `gmia_browser_fetch._BLOCK_TITLES` 共用。
- 不算被拦：超时、5xx、DNS 错误，照旧处理。
- 由一个共用小函数判定并写入，各个环节调用同一个函数。

**② EC2 发请求。** 记被拦的同时写 `mini_request`。快照照常带上它，送到 Mini：
```json
"mini_request": {"kind": "page|article_texts|trial|snapshot|validate", "urls": ["…"],
                 "stage": "screen", "requested_at": "…", "attempts": 0}
```
- 一家候选同时只挂一个请求。请求带 `id`（候选 id＋阶段＋发出时间），Mini 原样带回；EC2 只用 `id` 对得上当前请求的结果，用过就关单。迟到的、对不上的结果只记日志。
- 已经在试运行中的候选，被拦只记录、不派单（试运行本身每天在测能不能打开）。
- 请求挂着、还没送回结果时，这一步不写结果：状态保持进这一步时的样子（发现 `seed`、初筛 `discovered`、找入口 `screened`），不写 `is_publicly_accessible=false`，不改成 inaccessible、rejected 或 watchlist，失败也不计数。这样被拦就不再被当成内容不合格。
  - 现在初筛 403 会写成 `screened` 且不可访问，同一次运行里找入口就把它改成 inaccessible（`screen_fund_candidates.py:340-343`，`discover_candidate_entrypoints.py:417-418`）；本条就是要挡住这一步。
  - `detect_stalled_candidates.py` 跳过挂着请求的候选，不按停滞改成 inaccessible。
  - EC2 第二天再被拦，只更新 `access_block`，不重置请求和 `attempts`；EC2 之后同一步自己成功了，就清掉 `access_block` 和请求，照原流程走。
- 尝试次数由 EC2 按北京业务日计：当晚 Mini 代办有回执，但这家没打开、被拦或 `too_large`，算一晚；整晚没有代办回执不算，「快照过期」的回执也不算。
- 用满 3 晚就撤掉请求，写 `access_block.mini_exhausted: true`，候选按原规则处理，notes 写明「EC2 和 Mini 都被拦」。之后 EC2 更新 `access_block` 时保留这个标记，这一步再被拦也不再派单，免得每隔几天又去敲一遍。
- 连续 3 晚没有代办回执（Mini 没跑、没装好或没送到）：不计数，不撤单，「Mini 代办」邮件段标红提醒，由用户处理。

**③ Mini 代办任务 `gmia-candidate-assist`。**
- 新 launchd 任务，每天 05:10 BJT（温哥华 14:10），上限 1800 秒。
- 只按当天（北京）导出的快照办事。`run_task` 拉快照失败时会退回本地旧快照（`mini_handoff.py:1103-1110`），EC2 当天导出失败时拿到的也是旧快照。快照不是当天的，就整晚不访问任何网站，只送回一份「快照过期」的回执，免得替已经撤掉的请求再去一次。
- 用现有 `run_task` 拿最新快照，读出所有 `mini_request`，按种类执行：
  - `page`：每个网址调一次 `probe()`，返回主文档的原始响应正文（不是渲染后的页面），以及跳转链（每一跳的状态码和网址）、标题。这样 EC2 拿到的输入和自己用 httpx 抓的一样，空壳、跨域迁移这些判断照样成立。正文只存成文件。
  - `article_texts`：打开研究页，取最多 2 篇同域、带日期的文章链接再各打开一次，返回研究页的链接列表（标题、日期）和这几篇的正文文字，够代理判断是不是索引、更新频率、最近一篇。正文提取复用 `gmia-trial-manager._extract_body_from_soup`。
  - 其他种类见 §4.3、§4.5。
- 每晚上限：导航总数 30 次、总预算 1500 秒，到时间就停，剩下的下一晚优先做。顺序是：试运行，然后回填，然后请求越早的越先。
- 输出 `assist.json` 加附件，走 report 通道送回。
- 附件上限：单个 HTML 或正文文件不超过 1 MiB，超过就不送，记 `too_large`；不截断，保证 EC2 拿到的和原函数的输入一样。一次附件合计不超过 24 MiB、100 个文件（接收端上限是 32 MiB、200 个，超了整份被拒）。
- 任务完全独立，不碰健康探针，也不碰 04:45 的回执。

**④ EC2 收结果。**
- `REPORT_TASKS` 加入 `gmia-candidate-assist`。EC2 必须先部署：不认识的任务会被拒收，而且不会重送。
- `handoff_reports.py` 新处理函数：只收当前 live epoch 的回执（沿用 `receipt_is_current`），把结果装进 `data/candidate-assist/<run_id>/`（不进 git），按 run id 去重。
- 09:03 发现新基金开头先做一步「用 Mini 结果」，按 §4.2 到 §4.5 把结果交还给原来那一步，然后照常跑。
- 写候选文件的仍然是发现链，所以单一写入方的规则不变。

**⑤ 看得见。** 发现新基金邮件加一节「Mini 代办」：今天发出的请求、Mini 送回的结果、各候选卡在哪一步。新段各自处理自己的错误，出错只记日志，不影响邮件和退出码。

### 4.2 发现、初筛、找入口、质量评估（第 1 期）
| 环节 | 在哪一步记录被拦 | Mini 做什么 | EC2 拿到结果后 |
|---|---|---|---|
| 发现首页（`discover_one`） | 首页请求被拦 | `page`：打开首页 | 用 `extract_research_links` 处理 Mini 的 HTML，照原流程写 `research_url`，状态照原规则变 |
| 初筛（`screen_one`） | 研究页被拦；在跨域跳转分支之前就写入 | `page`：打开研究页 | 用 `screen_page(url, status, mini_html)` 重新判一次，`screening_signals` 加 `via: "mini"` |
| 找入口（`validate_candidate`） | 只看研究页那一次请求：这一次改用保留状态码和标题的小函数，因为 `fetch_page()` 把 4xx、超时都折成 None，看不出被拦（`discover_candidate_entrypoints.py:159-168`）；导航页仍用 `fetch_page()` | `page`：研究页，加上最多 5 个同域导航页 | 用 `score_candidate_page` 给 Mini 的页面评分，照原流程写入口 |
| 质量评估（发现代理） | 代理用 WebFetch 打开研究页或抽样文章被拒时，按手册写 `access_block` 和请求，这家不改状态、不打分 | `article_texts` | 手册按顺序判断：① 有 `id` 对得上、能读的 Mini 结果，就用 Read 读 `data/candidate-assist/` 里的本地文字打分，不再 WebFetch 这家，分数写进候选后才关单；② Mini 也打不开，计一晚，照挂；③ 其余挂着请求的候选跳过。评分和状态规则照旧 |

- 每一步把「判定＋写入」抽成一个函数，EC2 自己抓的和 Mini 送回的都走它，只是输入来源不同。这样发现首页照样写 RSS（`discover_fund_sites.py:288-289`），初筛照样用跳转链判永久跨域迁移（`screen_fund_candidates.py:85-99`），找入口照样判空壳、无导航链接（`discover_candidate_entrypoints.py:264-288`）。
- 质量评估这一步本来就是 AI 读文字打分，换成读 Mini 取回的文字不影响判断。
- 代理只能改 watchlist 或 rejected 的规则不变；guard 只比对 `status`，新字段能通过。
- **第 1 期到试运行之前为止**：救回的候选照原流程可以走到 visitable。但只要还带着没清的 `access_block`，试运行队列（`gmia-trial-manager.get_trial_queue`）就跳过它，邮件里列为「等第 2 期 Mini 试运行」。这样不会进 EC2 试运行再被拦。
  - 健康探针的候选存活检查也跳过它，和现在跳过试运行中的候选一样（`scripts/gmia-fetcher-health.py:1664-1680`）。否则它每晚都 FAIL，把健康退出码变成 1（`:2002-2010`）。

### 4.3 试运行（第 2 期）
- **入口（用户逐家同意）**：候选要进试运行（状态到 visitable），而它的 `access_block` 显示 EC2 被拦时，EC2 不开始试运行，只发一封邮件请用户决定。用户同意后：
  - 由 Claude 会话开 PR，把这家的域名加进 `BROWSER_HOSTS`（沿用「名单改动要用户同意」的规则）；
  - 候选标上 `trial_env: "mini"`，`mini_request.kind = "trial"`。
- **每天**：
  - Mini 代办对这家跑一次 `count_articles_with_fetcher`，在抽样日再取最多 3 篇正文；
  - EC2 的试运行管理把 Mini 的结果当作当天的 `daily_checks`，用 `assess_article_texts` 打分，判定规则（7 天、4 天有文章、平均分 0.5）完全不变。
  - Mini 某晚没送回结果，当天记「未检」，不算失败。
- **`trial-state.json` 不进快照**：所以 Mini 需要的信息（试运行开始日、抽样日）由 EC2 写在 `mini_request` 里一起送。

### 4.4 自动上线与上线后的检查（第 3 期）
- `trial_env: "mini"` 的候选通过试运行后，自动上线照常接线。区别是：手册里在 EC2 上现场试抓列表和正文那一步，改为采用 Mini 试运行的证据（试运行期间的篇数和抽样正文）。证据门槛不降。
- 上线后的检查（`verify_promotions --phase probe`）：
  - 这类来源不在 EC2 上现场探测，改为看下一晚 Mini 健康探针 `per_source` 对这家的结果。
  - 结果是 FAIL 就照原规则撤线，7 天内撤 2 次就进观察名单。
  - 一晚没有结果，就等下一晚，最多等 2 晚；超过还没有，就告警，不撤线。
- 每晚抓取：这家已经在 `BROWSER_HOSTS` 里，Mini 每晚照常抓。

### 4.5 生成抓取程序（第 4 期）
- `trial_env: "mini"` 的候选需要生成抓取程序时（比如列表靠脚本渲染、0 篇）：
  - Mini 代办做 `snapshot`：保存列表页渲染之后的完整页面，以及页面加载时的 JSON 响应。只被动记录，不点击、不滚动。
  - 生成抓取程序的代理用这些快照写模板或抓取程序，不在 EC2 上现场访问这家。
  - 程序写好推上 main 后，Mini 下一晚用 `validate` 跑一次新程序，把结果送回；EC2 据此判定这一次生成是否成功。只有被拦导致的失败，不计入 3 次失败上限。
- 这一期最复杂，开发前再细化，并单独送审。

### 4.6 一次性回填（第 1 期，用户同意后 EC2 提交一次，不改 `status`）
| 候选 | 被拒的网址 | 状态码 | 证据（候选 notes） |
|---|---|---|---|
| blackstone | https://www.blackstone.com/insights/ | 403 | "Insights page 403 to bots" |
| morganstanley-im | https://www.morganstanley.com/im/en-us/institutional-investor/insights/all-insights.html | 403 | "WebFetch 403 again 12-08" |
| neuberger-berman | https://www.nb.com/en/global/insights | 429 | screening_signals.status_code=429 |
| nuveen | https://www.nuveen.com/en-us/insights | null | "WAF still blocks fetch (2026-12-11)" |
| eaton-vance | https://www.eatonvance.com/insights | 403 | "Insights page 403 to fetch" |
| ninety-one | https://ninetyone.com/en/insights | 403 | "insights index 403" |

- 每家写 `access_block`（`stage: "backfill"`），再加一个 `mini_request`，`kind` 为 `article_texts`。拿到一次结果就关单；打不开的照 §4.1② 最多试 3 晚。
- Mini 送回正文后，EC2 在邮件里列出给用户。这几家已经被淘汰或进了观察名单，要不要重新启用，由用户按 §4.3 的入口逐家决定，不自动恢复。回填本身不改 `status`；之后的复评照原规则（代理只能在 watchlist 和 rejected 之间改）。
- UBS 不回填：拒绝来自 API，淘汰原因也不只这一条。

## §5 步骤
- **第 0 步：现场验证。** 用户同意后，在 Mini 上把 §4.6 的 6 家研究页各打开一次（窗口浏览器，不存数据）。用结果校准每晚的上限，并决定第 2 期先接哪几家。
- **每一期都按同一套顺序：**
  1. 开发前送 Codex 审这一期的设计（轮数由用户定）
  2. 开分支开发，测试先红后绿
  3. 送 Codex 审代码
  4. 用户同意后推送、开 PR、合并
  5. 部署，每步经用户同意：
     - EC2 先拉代码，核对接收端认得新任务、「用 Mini 结果」这一步在；
     - 再把 Mini 的启动器仓库拉到合并后的提交（launchd 跑的是 `~/gmia-mini/repo/mini_handoff.py`，只有任务子进程才用 origin/main，`mini/launchd/*.plist.in:37`）；
     - 然后装 Mini 的 launchd 任务；
     - 最后回填。
     - 注：EC2 发现链有待推提交时会自己 `pull --rebase`（`scripts/wrapper-candidate-discovery.sh:54`），所以合并后 EC2 可能先于手动拉就用上新代码。这对顺序无害：Mini 没装好之前，整晚没有代办回执不计数、不撤单（§4.1②），邮件会提醒。
  6. 观察 3 晚，验收
- **顺序：** 第 1 期 → 第 2 期 → 第 3 期 → 第 4 期，前一期验收过了才开下一期。

## §6 验收条件
**第 1 期：**
1. 测试：
   - 被拦判定：403、429、200 拦截页都记；超时、5xx 不记。
   - 请求挂着时状态保持、不计失败，停滞检测跳过；EC2 同一步自己成功就清掉。
   - 请求 `id` 对不上的结果不用；用满 3 晚就撤单，标 `mini_exhausted`，EC2 再更新 `access_block` 时保留它，之后不再派单；整晚没有代办回执不计数、不撤单，连续 3 晚就在邮件里标红。
   - 快照不是当天的，代办整晚不访问网站。
   - 试运行中的候选被拦只记录、不派单。
   - 带没清 `access_block` 的 visitable 候选不进试运行队列，健康探针的候选检查也跳过它。
   - 代理手册：有对得上、能读的 Mini 结果就读本地文字打分，写分后才关单；Mini 也打不开的计一晚；其余挂着的跳过。
   - 附件超过单个或合计上限时不送，记 `too_large`。
   - Mini 代办：上限和预算生效，排序正确，只调用 `gmia_browser_fetch`，不在 Mini 环境时不执行。
   - EC2 收结果：按 run id 去重，旧 epoch 不收。前 3 个环节的「判定＋写入」函数，对 EC2 和 Mini 两种来源的同一组输入（状态码、跳转链、正文），写出的字段相同（来源标记 `via` 除外），包括 RSS、跨域迁移、空壳。
   - 现有 5 个 Mini 任务、健康探针、文章批次的测试全部照过。
2. 真实环境（部署、回填后的 3 晚）：
   - 没有积压回执的晚上，Mini 代办 05:40 BJT 前跑完，回执在 07:50 之前到达 EC2；
   - 6 家每家在 3 晚内都有结果（打开了，或照实记被拦），出现在发现新基金邮件里；
   - 每晚抓取、健康探针、导入、发布的结果和退出码，与部署前同口径一致；
   - 文章库、`sources.json` 没有因为本期而改变；回填的 6 家 `status` 不变（只加字段）；带没清 `access_block` 的候选没有进 EC2 试运行。

**第 2 期：** 用户同意的第一家，在 Mini 上跑完 7 天试运行并得出判定。判定规则和 EC2 一致，用同一组输入测试固定。

**第 3 期：** 这家自动上线，上线后的检查用的是 Mini 的结果，之后每晚由 Mini 抓到文章，页面上能看到。

**第 4 期：** 一家 Mini 专用候选，靠快照生成出抓取程序，并经 Mini 验证通过；或者照实判定为失败，但被拦导致的失败不计入 3 次上限。

## §7 要防的风险与不防的
**要防：**
- **新任务拖累现有任务**。对策：代办单独成一个任务，放在 05:10，前后都没有别的任务；不改现有 5 个任务；用了 1500 秒就停。
- **EC2 未部署，Mini 先送结果，回执被拒、永不重送**。对策：部署顺序固定为 EC2 先，Mini 的 launchd 后装（§5）；测试覆盖「任务名未登记」。
- **请求挂着时候选卡死**。对策：连续 3 晚打不开就撤请求；邮件里显示卡了几天。
- **天天去敲同一个拦人的网站**。对策：每个网址每晚最多 1 次，连续 3 晚打不开就停。
- **把别家网站悄悄加进浏览器名单**。对策：名单只能经用户逐家同意、通过 PR 修改；代办只对名单内的域名跑试运行和验证，`page` 和 `article_texts` 只打开 EC2 记下的那个网址。
- **Mini 送回的 HTML 或文字被当成可信指令**。对策：送回的内容只交给原来的纯函数解析；代理读到的文字照现有手册当作待评内容，不当指令。附件大小设上限。
- **单一写入方被破坏**。对策：Mini 不写 `config/`，不提交、不推送；所有改动仍由 EC2 发现链写。

**不防（已知限制）：**
- 网站连 Mini 的窗口浏览器也拦：照实记录，不绕过。
- 结果的往返要 1 天（09:03 记录 → 03:20 快照 → 05:10 Mini → 07:50 收 → 09:03 用）。一家在四步都被拦，每步多等 1 天，最多多卡约 4 天，可以接受。
- 回退到 EC2 抓取（第一期 §4.10）时，Mini 专用的来源会缺，和现在的无界面被拒源一样处理。
- Mini 有积压回执时（比如前几晚断网），代办的上传排在积压后面，可能晚于 05:40，也可能和周日 06:05 的正文审核等同一把上传锁。这是所有 Mini 任务共用上传的现状，不为代办单独隔离（审 1/3 第 4 条）。
- 第 1 期救回、但原规则判为需要 Playwright 的候选，照旧进 EC2 的生成抓取程序队列，可能再被拦并计失败。第 4 期解决。
- 只在 HTTP 头里声明非 UTF-8 编码的页面，Mini 送回的正文和 EC2 用 httpx 解码的结果可能不同，会影响那一家的判定。投研网站基本都是 UTF-8，碰到再修（审 2/3 第 6 条）。

## §8 待用户定（每次只问一件）
1. **429 交给 Mini。** 你说的是「403 或 429」，第一期也有先例：principal-am 在 EC2 上被 429，你同意改由 Mini 抓（第一期 §6 第 3 条）。本设计照这个方向，并限制每家每晚最多 1 次。请确认。
2. **回填 6 家。** 只加 `access_block` 和 `mini_request`，不改 `status`。请确认。
3. **EC2 发现链写死的 Chrome UA，以及生成抓取程序时代理设的 headless 和 UA。** 这和 12-20「伪装类全去掉」不一致，但那条决定当时只覆盖抓取。建议另开一个小修，去不去由你定，不放在本任务书里。
4. **v0.4 的送审安排。** 原 3 轮已用完。

## §9 已知限制（12-30 双审，重判后不阻断，记入；本任务书不安排修）
- 生成抓取程序成功重试时会改 `trial-state.json`，但不提交（`fetcher-synthesis/program.md:203-213`，`scripts/wrapper-fetcher-synthesis.sh:229-239`）。下一次发现新基金会报一次假的 exit 3，之后自己恢复。两路都报了。
- 三条链（发现、生成抓取程序、自动上线）没有共用的写入锁和推送锁。生成抓取程序和自动上线是裸 `git push`，可能把发现新基金那边 guard 暂缓的提交一起推出去。按现在的时间表不会撞车，触发条件也少见。两路都报了。
- `scripts/run-candidate-discovery.sh` 的子脚本失败后，整段仍然 exit 0（Codex）。
- Phase 1 共用 180 秒预算，而且要到结尾才保存，遇到慢吞吞的防火墙就会整段白跑；`screened` 也不在停滞检查里（Claude）。
- 试运行第 1 天，模板候选被拦截页记成 0 篇时，会提前中止并退役模板（`gmia-trial-manager.py:1760-1787`）。第 2 期对 `trial_env: "mini"` 的候选会顺带避开这个问题，其他候选不变。
- 在 Mac 上直接跑 EC2 的 wrapper 要处理 `flock`、`grep -oP`、GNU `timeout`、`/home/ubuntu`、python 3.9 这些差异。本设计不在 Mini 上跑这些 wrapper。

## §10 处理记录
### v0.1–v0.3（已撤回）
- 审 1/3（gpt-6.2-sol high，基于 243feaa）：需修改，阻断 6 条、次要 1 条。v0.2 处理了邮件可见、回执安全、回填名单、`probe()`、初筛与入口的记录点，并把试运行移出。
- 审 2/3（gpt-6.2-sol medium，基于 9511dcc）：需修改。r1-2、r1-4、r1-5 没解决完，另有 2 条新问题（同一晚多次运行算成多晚、历史读写的异常边界）。v0.3 已处理。
- 审 3/3（gpt-6.2-sol medium，基于 c3a7dd2）：需修改，3 轮硬停。剩下 3 条（回执时限、重试容量、最后一家越过截止）根源相同：都因为把重试塞进了健康探针任务。
- 用户两次要求重新考虑。Claude 撤回 v0.1–v0.3，改成 v0.4：
  - 代办单独成一个任务，走 report 通道，健康探针不动，上面 3 条随之不存在；
  - 范围恢复到用户原先同意的「闭环」。
- v0.4.1（送审前自查，不算一轮）：对照代码补了 §4.1② 状态保持和停滞检测、§4.2 第 1 期不进 EC2 试运行、§4.1③ 附件上限，以及 §3、§6 对应的条目。
### v0.4.1 审 1/3（gpt-6.2-sol high，基于 41d643a）：需修改，8 条
本轮离交付近了一步：第 1 期 4 个环节的接入点、请求生命周期和部署顺序都对上了代码。

| # | Codex 意见 | 重判 | v0.5 处理 |
|---|---|---|---|
| 1 | 找入口的 `fetch_page()` 把 403、429 折成 None，记不了被拦 | 阻断：4 个环节之一闭不了环 | 研究页那一次改用保留状态码的小函数（§4.2） |
| 2 | run id 去重管不到消费；迟到结果；没有终止规则；撤单后又派单 | 阻断：会重复计数，会反复去敲同一个网站 | 请求带 `id`；按业务日计；3 晚或 7 天撤单，标 `mini_exhausted`（§4.1②） |
| 3 | 代理可能在请求挂着时降级；只回 2 段正文，证据不够 | 阻断：正是 6 家被淘汰的那条路 | 手册：挂着的跳过、有结果的读本地、打分后关单；结果加研究页链接和日期（§4.1③、§4.2） |
| 4 | 准备和上传不在计时内，积压时会超过 05:40，并和周日正文审核争锁 | 不阻断：所有 Mini 任务共用上传的现状，正常晚不触发，不丢数据 | 记已知限制（§7）；验收改为「没有积压的晚上」 |
| 5 | 部署漏了 Mini 启动器仓库 | 阻断：第一晚就没有回执 | §5 写明部署 4 步 |
| 6 | 只复用评分函数，会漏 RSS、漏判跨域迁移、选出不同入口 | 阻断：违反 §6 的「结果相同」 | 判定＋写入抽成一个函数，`probe()` 回原始正文和跳转链（§4.1③、§4.2） |
| 7 | 停在 visitable 的候选会进健康探针，每晚 FAIL，退出码变 1；试运行中的候选会派单 | 阻断：违反 §6「退出码同口径」 | 探针加一条过滤；试运行中只记录（§4.1②、§4.2） |
| 8 | 回填拿到一次结果就没了，验收要 2 晚 | 阻断：任务书自相矛盾 | 验收改为「3 晚内都有结果」；写明回填后照原规则复评（§4.6、§6） |

### v0.5 审 2/3（gpt-6.2-sol medium，基于 5a5f241）：需修改
本轮离交付近了一步：请求的结束规则和代理的评分规则不再自相矛盾。

| 项 | Codex 意见 | 重判 | v0.6 处理 |
|---|---|---|---|
| 1/3 第 1、4、5、7、8 条 | 已解决或已处理 | — | — |
| 1/3 第 2 条 | 拉快照失败时，Mini 会用旧快照，替已撤的请求再访问一次；`mini_exhausted` 可能被覆盖 | 阻断：拉快照失败是常见故障，违反 §7「不天天去敲」 | 只按当天快照办事；更新时保留标记（§4.1②③） |
| 1/3 第 3 条 | 「挂着的跳过」和「有结果就打分」自相矛盾，成功的结果会被跳过 | 阻断：正常使用就会碰到 | 手册按 ①②③ 的顺序判断（§4.2） |
| 1/3 第 6 条 | 只在 HTTP 头声明编码的页面，两条路解码不同；`via` 让字段对比不可能相等 | 编码：不阻断（少见），记已知限制；`via`：验收自相矛盾，改措辞 | §7 记一条；§6 写「`via` 除外」 |
| 新 | EC2 先自动用上新代码，Mini 晚装超过 7 天，请求一次没交给 Mini 就被撤 | 阻断：部署稍拖就会碰到 | 去掉 7 天撤单；没有回执不计数、不撤单，连续 3 晚邮件标红（§4.1②） |

- v0.2–v0.3 处理过的几点，v0.4 继续沿用：同一晚只算一晚、新段各自处理错误、初筛在跨域跳转分支之前就记录、`fetch_page()` 不动、`probe()` 不动 `fetch()`。
