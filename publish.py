#!/usr/bin/env python3
"""
Hedge Fund Research — Stage 4: HTML Dashboard Publisher

Generates a static HTML dashboard from articles.jsonl and sources.json.
Output: /var/www/overview/hedge-fund-research.html (+ .gz)

Dark GitHub-style theme matching docs.sinostor.com.cn.
"""

import html
import gzip
import hashlib
import shutil
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import argparse
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import taxonomy  # noqa: E402

BJT = timezone(timedelta(hours=8))

# Matches a month-granularity label such as "Aug 2026" / "August 2026" — and
# deliberately NOT "August 4, 2026", which carries a real day.
_MONTH_ONLY_RAW = re.compile(r"^[A-Za-z]{3,9}\.?\s+\d{4}$")
_YEAR_ONLY_RAW = re.compile(r"^\d{4}$")
BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data" / "articles.jsonl"
SOURCES_FILE = BASE_DIR / "config" / "sources.json"
OUTPUT_FILE = Path("/var/www/overview/hedge-fund-research.html")
# site-publish 第 3 期（docs-site docs/2026-11-21-site-publish-phase3-5-design.md V0.4）：
# 写线上时外加 GMIA 自己的锁 + 写前备份 + 发布记录。环境变量只供测试副本改指向。
SITE_ROOT = Path(os.environ.get("HEDGE_FUND_RESEARCH_SITE_ROOT", "/var/www/overview"))
def _default_state_root() -> Path | None:
    """GMIA 发布锁/备份/记录的目录。环境变量优先（测试设它）；否则按 ubuntu 账户的家目录；
    解析不了（开发机没有该账户）返回 None，附加步骤跳过，发布照常。"""
    env = os.environ.get("GMIA_PUBLISH_STATE_ROOT")
    if env:
        return Path(env)
    try:
        import pwd
        return Path(pwd.getpwnam("ubuntu").pw_dir) / ".local" / "state" / "gmia-publish"
    except Exception:  # noqa: BLE001
        return None


GMIA_STATE_ROOT = _default_state_root()
KEEP_BACKUPS = 3

BADGE_COLORS: dict[str, str] = {
    "man-group": "#58a6ff",
    "bridgewater": "#d29922",
    "aqr": "#3fb950",
    "gmo": "#9b6be0",
    "oaktree": "#f85149",
    "ark-invest": "#c45000",  # ARK orange (WCAG AA)
    "cambridge-associates": "#2ba397",  # teal
    "wellington": "#0066cc",            # Wellington blue
    "amundi": "#e8601c",                # Amundi orange
    "troweprice": "#00607a",            # T. Rowe Price teal-navy
    "pimco": "#003a70",                 # PIMCO navy
    "aberdeen": "#9d2235",              # Aberdeen burgundy
    "brookfield": "#1e7f3e",            # Brookfield green
    "jpmam": "#7a4cb1",                 # JPMorgan purple
    "verdad-capital": "#7c2d12",        # Verdad terracotta (rust)
    "msci-research": "#1f49e0",         # MSCI cobalt blue
    "natixis-im": "#80276c",            # Natixis purple
    "apollo-global-management": "#5e3a82",  # Apollo plum (avoids existing navy/gold/purple clusters)
    "kkr": "#556b2f",                       # KKR dark olive (unique among 19 existing colors)
    "janus-henderson": "#006d75",           # Janus Henderson teal
    "research-affiliates": "#c2185b",       # Research Affiliates deep magenta (distinct from all 21 existing colors)
    "gsam": "#4a6fa5",                      # Goldman steel blue (muted vs man/wellington/msci, lighter than pimco navy)
    "robeco": "#2d6a4f",                    # Robeco pine/forest green (ESG heritage; distinct from #3fb950 bright lime and #1e7f3e Brookfield mid-green)
    "de-shaw": "#cd853f",                   # D. E. Shaw bronze/peru (warm earth; distinct from #c45000 ARK deep-orange and #e8601c Amundi red-orange)
    "metlife-im": "#00838f",                # MetLife IM deep cyan — inherits the slot freed by pinebridge on 2026-07-27 (MIM acquired PineBridge and the research moved to its site); already vetted as distinct from #006d75 Janus emerald-teal and #2ba397 Cambridge teal, and the crowded corporate-blue cluster (#003a70 PIMCO / #00568c Principal / #0066cc Wellington) leaves no room for a brand-literal MetLife azure
    "ares-management": "#b85450",           # Ares dark coral (distinct from #f85149 Oaktree bright red, #9d2235 Aberdeen burgundy, #7c2d12 Verdad terracotta, and warm-orange ARK/Amundi)
    "matthews-asia": "#3949ab",             # Matthews Asia indigo (fills blue↔violet gap; muted vs #1f49e0 MSCI electric cobalt, deeper/bluer than #7a4cb1 JPMAM violet, WCAG AA ~5.9:1 on white)
    "capital-group": "#37474f",             # Capital Group slate blue-grey (fills the empty neutral-slate niche — only desaturated gray in palette; WCAG AA 9.65:1; avoids the crowded saturated-blue cluster)
    "acadian-asset": "#5d4037",             # Acadian coffee/umber brown (fills the empty muted-brown niche; brand steel-blue avoided as the blue cluster is crowded; distinct from #7c2d12 Verdad terracotta by far-lower saturation; WCAG AA ~8.9:1 on white)
    "lazard-am": "#b07d12",                 # Lazard warm amber-gold (EM/macro heritage; distinct from #d29922 Bridgewater mustard-gold and #cd853f D.E.Shaw bronze; WCAG AA ~4.8:1 on white)
    "rothschild-co-am": "#6a1b4d",          # Rothschild deep claret/Bordeaux-wine (nods to family Bordeaux estates Lafite/Mouton; fills the sparse wine-magenta niche — nearest neighbors #80276c Natixis purple and #c2185b Research-Affiliates magenta are both far in lightness/hue; min perceptual ΔE ~65; WCAG AA 11.2:1 on white)
    "goehring-rozencwajg": "#827717",       # G&R dark yellow-olive "oilfield khaki" (energy/commodities heritage; sits between #b07d12 Lazard amber — lighter, more orange — and #556b2f KKR olive — darker, greener — with RGB dist ≥47 to both; WCAG AA 4.56:1 on white)
    "cohen-steers": "#8d4004",              # Cohen & Steers deep burnt-sienna (real-assets earth tone; much darker than #c45000 ARK orange and #cd853f D.E.Shaw bronze, redder than #7c2d12 Verdad terracotta; WCAG AA ~7.4:1 on white)
    "principal-am": "#00568c",              # Principal deep azure (brand-adjacent corporate blue; sits between #003a70 PIMCO navy — darker — and #0066cc Wellington blue — brighter/lighter — RGB dist ≥40 to both and to #4a6fa5 GSAM steel blue; WCAG AA ~6.9:1 on white)
    "franklin-templeton": "#004d40",        # Franklin Templeton deep pine-teal (the corporate-blue cluster is full, so the brand navy is unusable; this is the darkest, greenest point of the teal family — RGB dist ≥61 to #00607a T.Rowe teal-navy, #006d75 Janus and #00838f MetLife cyan, and 51.6 to its nearest neighbour overall, the highest min-distance of any candidate tested; WCAG AAA 9.8:1 on white)
    "partners-group": "#7b3f00",            # Partners Group dark chocolate-brown (the warm-earth band is the only one with room left: darker and far less red than #8d4004 Cohen & Steers burnt-sienna and #7c2d12 Verdad terracotta, warmer/redder than #5d4037 Acadian umber — min RGB dist 36 to any existing color; WCAG AAA 8.9:1 on white)
    "loomis-sayles": "#a31fa3",             # Loomis Sayles magenta-orchid — the brand navy is unusable (the corporate-blue cluster #003a70/#00568c/#0066cc/#1f49e0/#4a6fa5 is full), and the magenta-violet gap between #9b6be0 GMO lavender (much lighter) and #80276c Natixis plum-purple (much darker/redder) was the widest hole left in the wheel: min ΔE 26.0 (to #7a4cb1 JPMAM violet), min RGB dist 62.5; WCAG AA 6.4:1 on white
    "resonanz-capital": "#3c1518",          # Resonanz deep oxblood (near-black maroon) — the palette had no very-dark neutral-red point at all, so this candidate scores the highest separation of any tested: min RGB dist 62.4 across all 38 existing colors (nearest #5d4037 Acadian umber, which is far lighter and browner; 68 to #6b0f1a-family wine tones and 78 to #9d2235 Aberdeen burgundy); WCAG AAA 16.0:1 on white
    "baillie-gifford": "#046307",           # Baillie Gifford deep emerald (pure saturated dark green; the green band held only desaturated/olive-leaning tones, so a fully-saturated green was the widest hole left: min RGB dist 61.2 across all 39 existing colors — 61.2 to #004d40 Franklin pine-teal, 67 to #1e7f3e Brookfield, 83 to #2d6a4f Robeco, 127 to #3fb950 AQR lime; WCAG AAA 7.5:1 on white)
    "mfs-investment-management": "#8b0000",  # MFS dark crimson — the brand teal is unusable (the teal/cyan band #00607a/#006d75/#00838f/#004d40/#2ba397 is full), and pure dark red was the widest hole left in the wheel: min RGB dist 50.7 across all 40 existing colors (nearest #7c2d12 Verdad terracotta, which is far browner; 54 to #9d2235 Aberdeen burgundy, 66 to #b85450 Ares coral, 92 to #f85149 Oaktree bright red); WCAG AAA 10.0:1 on white
    "northleaf-capital": "#364b0c",         # Northleaf deep moss/leaf green (brand-literal "leaf", but the bright- and mid-green band is full, so this takes the dark yellow-green hole below it: min RGB dist 55.6 across all 41 existing colors — 55.7 to #046307 Baillie Gifford emerald (pure green, no yellow), 56.7 to #556b2f KKR olive (much lighter and greyer), 59+ to #827717 G&R khaki and #5d4037 Acadian umber; WCAG AAA 9.7:1 on white)
    "blue-owl-capital": "#301070",          # Blue Owl midnight indigo-violet ("night owl"; the deep blue-violet slot between the navy and violet clusters was empty — min RGB dist 63.8 to any of the 36 existing colors, the highest of any palette-consistent candidate: 63.8 to #003a70 PIMCO navy, 82 to #3949ab Matthews indigo, 66 to #5e3a82 Apollo plum; WCAG AAA 14.6:1 on white)
    "hamilton-lane": "#6014e8",             # Hamilton Lane vivid blue-violet (the muted blue, violet and green bands are all full; a grid search over every WCAG-AA colour with HLS saturation <=0.85 put this one farthest from the palette: min RGB dist 82.7 across all 42 existing colors — 82.7 to #7a4cb1 JPMAM violet, 84.2 to #1f49e0 MSCI cobalt, 89.7 to #3949ab Matthews indigo, 129 to #301070 Blue Owl midnight; WCAG AAA 7.6:1 on white)
    "fulcrum-asset-management": "#c018e8",  # Fulcrum vivid violet-magenta (same grid search as Hamilton Lane over WCAG-AA colours with HLS saturation <=0.85: min RGB dist 75.2 across all 43 existing colors — 75.2 to #a31fa3 Loomis Sayles orchid, 91.2 to #9b6be0 GMO lavender, 96.1 to #6014e8 Hamilton Lane; WCAG AA 4.6:1 on white)
    "rbc-bluebay": "#1010b8",               # RBC BlueBay deep royal blue (brand blue; the same grid search with Fulcrum added: min RGB dist 71.2 across all 44 colors — 71.2 to #1f49e0 MSCI cobalt, 71.4 to #3949ab Matthews indigo, 78.8 to #301070 Blue Owl midnight; WCAG AAA 11.7:1 on white)
    "bnp-paribas-am": "#e01818",            # BNP Paribas AM scarlet (the brand green band is full — nearest green-dominant AA colour sits only 50 from the palette; the same grid search with RBC BlueBay added: min RGB dist 67.1 across all 45 colors — 67.1 to #c45000 ARK orange, 72.6 to #e8601c Amundi orange, 73.4 to #c2185b Research Affiliates pink; WCAG AA 4.9:1 on white)
    "capital-fund-management": "#e00098",   # CFM hot magenta (grid search over WCAG-AA colours with all 46 existing: min RGB dist 69.3 — 69.3 to #a31fa3 Loomis purple, 72.1 to #c2185b Research Affiliates pink; WCAG AA 4.54:1 on white)
    "madison-investments": "#887078",       # Madison dusty mauve-grey (same grid search, HLS saturation <=0.85, with all 47 existing: min RGB dist 68.5 — 68.5 to #b85450 Ares coral, 68.9 to #7a4cb1 JPMAM purple, 69.1 to #5e3a82 Apollo; WCAG AA 4.53:1 on white)
    "muzinich": "#5868e8",                  # Muzinich periwinkle (grid search over WCAG-AA colors, HLS saturation <=0.85, black excluded, with all 48 existing: min RGB dist 65.4 — 65.4 to #1f49e0 MSCI cobalt, 66.1 to #58a6ff Man sky blue, 67.5 to #9b6be0 GMO violet; WCAG AA 4.6:1 on white)
    "fairtree": "#5010ac",                  # Fairtree indigo-violet (grid search over WCAG-AA colors, HLS saturation <=0.85 and lightness >=0.25, with all 49 existing: min RGB dist 61.0 — 61.0 to #5e3a82 Apollo, 61.5 to #3949ab, 62.2 to #6014e8; WCAG AA 10.4:1 on white)
    "ariel-investments": "#c04888",         # Ariel raspberry-rose (same grid search, HLS saturation <=0.85 and lightness >=0.25, with all 50 existing: min RGB dist 57.0 — 57.0 to #a31fa3 Loomis orchid, 57.8 to #b85450 Ares coral, 65.8 to #c2185b Research Affiliates; WCAG AA 4.64:1 on white)
    "fiera-capital": "#9034e0",             # Fiera violet (same grid search, HLS saturation <=0.85 and lightness >=0.25, with all 51 existing: min RGB dist 56.1 — 56.1 to #9b6be0 GMO violet, 56.1 to #c018e8 Fulcrum, 57.2 to #7a4cb1 JPMAM purple; WCAG AA 5.59:1 on white)
    "doubleline": "#508070",                # DoubleLine sage/grey-green (same grid search, HLS saturation <=0.85 and lightness >=0.25, with all 52 existing: min RGB dist 52.9 — 52.9 to #2d6a4f Robeco, 56.0 to #4a6fa5 GSAM, 58.8 to #887078 Madison; WCAG AA 4.5:1 on white)
    "crescat-capital": "#2818e8",           # Crescat vivid ultramarine (same grid search with DoubleLine added, all 53 existing: min RGB dist 50.5 — 50.5 to #1f49e0 MSCI cobalt, 54.3 to #1010b8 RBC BlueBay, 56.1 to #6014e8 Hamilton Lane; WCAG AAA 8.8:1 on white)
    "polen-capital": "#806048",             # Polen warm taupe-brown (same grid search, HLS saturation <=0.85 and lightness >=0.25, with all 54 existing: min RGB dist 50.4 — 50.4 to #5d4037 Acadian umber, 50.9 to #556b2f KKR olive, 51.2 to #887078 Madison; WCAG AA 5.7:1 on white)
    "oakmark": "#308010",                   # Oakmark oak-leaf green (same grid search with all 55 existing: min RGB dist 49.4 — 49.4 to #1e7f3e Brookfield, 52.6 to #556b2f KKR olive; WCAG AA 5.0:1 on white)
    "eagle-capital": "#b048c0",             # Eagle orchid (same grid search with all 56 existing: min RGB dist 49.5 — 49.5 to #9034e0 Fiera, 51.9 to #9b6be0 GMO, 51.9 to #a31fa3 Loomis; WCAG AA 4.6:1 on white)
    "partners-capital": "#8800c8",          # Partners violet (grid search with all 57 existing, contrast 4.5-9: min RGB dist 55.0 — 55.0 to Hamilton Lane, 55.3 to Loomis, 57.8 to Fiera; WCAG AA 7.3:1 on white)
    "gcm-grosvenor": "#a00078",             # GCM Grosvenor raspberry (grid search with all 58 existing, contrast 4.5-9: min RGB dist 50.7 — 50.7 to Research Affiliates, 51.9 to Natixis, 53.1 to Loomis; WCAG AA 7.6:1 on white)
    "sculptor-capital": "#0000f8",          # Sculptor electric blue (grid search with all 59 existing, contrast 4.5-9: min RGB dist 49.3 — 49.3 to Crescat, 67.9 to RBC BlueBay, 82.9 to MSCI; WCAG AA 8.9:1 on white)
}

INITIAL_VISIBLE = 20
WEEK_DAYS = 7     # header "this week": today and the 6 days before (BJT)
RECENT_DAYS = 90  # Articles older than this are folded behind a "Show older" toggle
                  # AND excluded from the inline article-details JSON island.
                  # Tightened 180 → 90 on 2026-05-29 to keep initial JSON parse cost
                  # flat as the production source list grows. Older articles still
                  # render their <article> shell (Show older reveals title + source
                  # link), but their LLM analysis body is omitted from JSON island —
                  # clicking Open shows a "see source above" bilingual notice.

# ── Static fund profile data (displayed in Sources tab) ──
_FUND_PROFILES: dict[str, dict] = {
    "man-group": {
        "founded": "1783", "aum": "~$271B", "hq": "London, UK",
        "type_en": "Listed HF (LSE)", "type_zh": "上市对冲基金 (伦交所)",
        "desc_zh": "全球最大上市对冲基金。AHL 系统化量化与 GLG 主观宏观及信贷多策略并举，伦交所上市。最初为大宗商品经纪商，1980 年代转型资产管理。",
        "notable_en": "AHL Diversified ~15% annualized since 1990s; significant positive returns during 2008 financial crisis, providing genuine equity hedge.",
        "notable_zh": "AHL Diversified 自 1990 年代年化约 15%；2008 年金融危机期间实现显著正回报，提供真实的股票去相关性。",
    },
    "bridgewater": {
        "founded": "1975", "aum": "~$92B", "hq": "Westport, CT",
        "type_en": "Largest Hedge Fund", "type_zh": "全球最大对冲基金",
        "desc_zh": "全球最大对冲基金，Ray Dalio 创立。以「极度透明」文化和系统化宏观方法著称。Pure Alpha 追求全球宏观 Alpha；All Weather 是最早的风险平价策略，旨在穿越任何经济周期。",
        "notable_en": "Pure Alpha +45% in 2010; All Weather's risk-parity design is built to weather any economic regime; Dalio's debt cycle framework widely cited in global macro research.",
        "notable_zh": "Pure Alpha 2010 年 +45%；All Weather 风险平价设计旨在穿越任何经济周期；Dalio 债务周期框架是全球宏观研究的重要参考。",
    },
    "aqr": {
        "founded": "1998", "aum": "~$187B", "hq": "Greenwich, CT",
        "type_en": "Quant Hedge Fund", "type_zh": "量化对冲基金",
        "desc_zh": "Cliff Asness、David Kabiller、Robert Krail、John Liew（均出自高盛量化研究部）共同创立。系统化因子投资先驱：在股票、固收、货币及大宗商品上部署价值、动量、carry 及防御性因子。大量发表于顶级学术期刊。",
        "notable_en": "Multiple papers in Journal of Finance; positive performance in 2022 when global stocks and bonds both fell 15%+; 'Betting Against Beta' paper reshaped factor investing theory.",
        "notable_zh": "多篇论文发表于《Journal of Finance》；2022 年全球股债双杀中录得正回报；'Betting Against Beta' 论文重塑了因子投资理论。",
    },
    "gmo": {
        "founded": "1977", "aum": "~$82B", "hq": "Boston, MA",
        "type_en": "Value Hedge Fund", "type_zh": "价值对冲基金",
        "desc_zh": "Jeremy Grantham、Richard Mayo 和 Eyk van Otterloo 创立（公司名 Grantham, Mayo, Van Otterloo 即源于三位创始人）。深度价值、逆向风格。以季度《7 年资产类别预测》著称——跨全球股票和固定收益市场的机构级预期回报估算。",
        "notable_en": "Accurately called the 1989 Japan bubble, 2000 dot-com crash, and 2007 housing bubble; the quarterly 7-Year Asset Class Forecasts are a long-standing institutional reference for return expectations.",
        "notable_zh": "准确预警 1989 年日本泡沫、2000 年科技泡沫、2007 年美国房产泡沫；季度《7 年资产类别预测》长期是机构衡量预期回报的重要参考。",
    },
    "oaktree": {
        "founded": "1995", "aum": "~$220B", "hq": "Los Angeles, CA",
        "type_en": "Alt. Credit Leader", "type_zh": "另类信贷领军",
        "desc_zh": "全球最大困境债（distressed debt）投资人之一，由 Howard Marks、Bruce Karsh 等前 TCW 固收团队创立。Marks 自 1990 年起撰写的投资备忘录是机构信贷圈的必读材料。2019 年 Brookfield 收购多数股权，2026 年 7 月完成剩余 26% 权益收购，Oaktree 成为 Brookfield 全资子公司。",
        "notable_en": "30 consecutive years without a loss in distressed debt; Opportunities Fund VIII returned 30%+ during the 2008-09 crisis; Warren Buffett calls Marks' memos 'must-reads.'",
        "notable_zh": "困境债连续 30 年无亏损年度；Opportunities Fund VIII 2008-09 危机期间回报超 30%；Warren Buffett 称 Marks 备忘录「每次必读」。",
    },
    "ark-invest": {
        "founded": "2014", "aum": "~$30B", "hq": "St. Petersburg, FL",
        "type_en": "Thematic ETF", "type_zh": "主题 ETF",
        "desc_zh": "Cathie Wood 创立，专注颠覆性创新——AI、基因组学、机器人、储能、金融科技和太空。在 ETF 行业首创每日持仓公开透明，打破传统主动管理的不透明模式。",
        "notable_en": "ARKK +152% in 2020 (best-performing active ETF); early Tesla conviction at ~$17 split-adjusted — held through 10x gain; pioneered daily holdings disclosure in the industry.",
        "notable_zh": "ARKK 2020 年 +152%（年度最佳主动 ETF）；特斯拉复权价约 $17 时重仓持有至 10 倍回报；首创每日持仓披露制度。",
    },
    "cambridge-associates": {
        "founded": "1973", "aum": "$600B+ advisory", "hq": "Boston, MA",
        "type_en": "Investment Advisor", "type_zh": "机构投资顾问",
        "desc_zh": "非传统基金管理人，而是全球领先的捐赠基金和基金会投资顾问，哈佛为其首位客户。其 PE/VC 基准指数是全球私募市场业绩衡量的行业标准。",
        "notable_en": "Pioneered institutional private-investment benchmarking; its PE/VC benchmark indices are an industry standard referenced across $3T+ in private market capital globally; long-time adviser to leading university endowments and foundations.",
        "notable_zh": "首创机构级私募投资业绩基准；PE/VC 基准指数是行业标准，被全球超 3 万亿美元私募资本采用；长期服务顶尖大学捐赠基金与基金会。",
    },
    "wellington": {
        "founded": "1928", "aum": "~$1.3T", "hq": "Boston, MA",
        "type_en": "Private Partnership", "type_zh": "私营合伙制",
        "desc_zh": "全球历史最悠久、规模最大的私营投资管理公司之一。为 60+ 国 2,200+ 个机构客户管理资产。非上市合伙制架构，无外部股东压力。以深度基本面研究文化著称，分析师平均任期超 10 年。2026 年 6 月宣布收购 The Hartford 旗下 Hartford Funds（Wellington 此前已为其约 83% 的资产担任投资顾问），交易净现值约 19 亿美元，预计 2027 年一季度交割后并入 Wellington 品牌。",
        "notable_en": "Advisor to Vanguard Wellington Fund (1929, oldest US balanced fund); analysts average 10+ year tenure; serves Harvard endowment and major sovereign wealth funds.",
        "notable_zh": "美国最古老平衡基金 Vanguard Wellington Fund（1929 年）的投资顾问；分析师平均任期逾 10 年；服务哈佛捐赠基金及多家主权财富基金。",
    },
    "amundi": {
        "founded": "2010", "aum": "~€2.4T", "hq": "Paris, France",
        "type_en": "Listed (Euronext)", "type_zh": "上市 (欧交所)",
        "desc_zh": "欧洲最大资产管理公司，2010 年由农业信贷 AM 与兴业 AM 合并成立。Research Center 每周发布宏观及资本市场报告，欧元区政策分析独具优势。欧洲最大 ETF 提供商之一。",
        "notable_en": "Europe's largest asset manager; ESG integration pioneer — among first UN PRI signatories; acquired Lyxor (2021) to dominate European ETF market.",
        "notable_zh": "欧洲最大资产管理公司；ESG 整合先驱，联合国 PRI 首批签署方；2021 年收购 Lyxor 巩固欧洲 ETF 市场地位。",
    },
    "troweprice": {
        "founded": "1937", "aum": "~$1.9T", "hq": "Baltimore, MD",
        "type_en": "Listed (NASDAQ)", "type_zh": "上市 (NASDAQ)",
        "desc_zh": "由 Thomas Rowe Price Jr. 创立，被誉为「成长股投资之父」，1930 年代即提出成长股投资理念并于 1937 年据此创立公司。以基本面研究文化著称，分析师须长期深度覆盖其研究领域。",
        "notable_en": "Founder credited as 'father of growth investing'; 30+ consecutive years without a net annual loss (through 2020); target-date fund series globally top-3 by AUM.",
        "notable_zh": "创始人被誉为「成长股投资之父」；连续 30+ 年无年度净亏损（截至 2020 年）；目标日期基金系列规模全球前三。",
    },
    "pimco": {
        "founded": "1971", "aum": "~$2.33T", "hq": "Newport Beach, CA",
        "type_en": "Fixed-Income Manager", "type_zh": "固收管理人 (Allianz 子公司)",
        "desc_zh": "全球最大固定收益管理人，1971 年由 Bill Gross 等人于 Pacific Mutual Life（1997 年更名 Pacific Life）子公司创立。Total Return Fund 曾长期为全球最大共同基金。Mohamed El-Erian 提出的「新常态」框架影响深远。2000 年被 Allianz 收购后保持独立投资团队，年度「Secular Outlook」是机构固收圈必读。",
        "notable_en": "Total Return Fund was world's largest mutual fund 2008–14; Bill Gross dubbed 'the bond king'; 'new normal' framework reshaped post-2008 macro thinking.",
        "notable_zh": "Total Return Fund 2008–14 年间为全球最大共同基金；Bill Gross 被誉为「债券之王」；「新常态」框架重塑了后金融危机宏观思维。",
    },
    "aberdeen": {
        "founded": "1983", "aum": "~£556B", "hq": "Edinburgh, UK",
        "type_en": "Listed (LSE)", "type_zh": "上市 (伦交所)",
        "desc_zh": "1983 年于苏格兰阿伯丁创立，2017 年与 Standard Life 合并。新兴市场债务和亚洲股票团队最为知名，本地分析师覆盖深度行业领先。2021 年改名「abrdn」后于 2025 年回归「Aberdeen」品牌。",
        "notable_en": "One of the UK's largest independent asset managers; world-leading EM debt franchise; pioneer in Asian equity research with on-the-ground analyst coverage.",
        "notable_zh": "英国领先的独立资产管理公司之一；全球领先新兴市场债务投资人；亚洲股票研究先驱，本地分析师团队深度覆盖。",
    },
    "brookfield": {
        "founded": "1899", "aum": "~$1.3T", "hq": "New York, NY",
        "type_en": "Listed Alt Manager (NYSE)", "type_zh": "上市另类资管 (纽交所)",
        "desc_zh": "全球最大基础设施和实物资产投资人之一，1899 年创立于加拿大（前身 Brascan）。可再生能源基础设施先驱。2019 年收购 Oaktree 多数股权后业务扩展至另类信贷，2026 年 7 月完成剩余 26% 权益收购、实现对 Oaktree 全资持有。2022 年从母公司 Brookfield Corporation 拆分独立 IPO。",
        "notable_en": "World's largest infrastructure investor; pioneered renewable infrastructure as institutional asset class; sole owner of Oaktree since acquiring the remaining 26% stake in July 2026, forming a ~$365B combined credit platform.",
        "notable_zh": "全球最大基础设施投资人；首创可再生能源基础设施作为机构投资类别；2019 年起为 Oaktree 多数股东，2026 年 7 月完成剩余 26% 权益收购、实现全资持有，合并信贷平台规模约 $365B。",
    },
    "jpmam": {
        "founded": "1984", "aum": "~$4.6T", "hq": "New York, NY",
        "type_en": "Bank-Affiliated AM", "type_zh": "银行系资产管理",
        "desc_zh": "JPMorgan Chase 资产管理子公司，全球前 5 大资管。季度发布的《Guide to the Markets》是机构投资者最广泛参考的市场研究刊物之一。「On the Minds of Investors」系列覆盖宏观、股权、固收、另类全赛道。Target-date 基金规模全球前 5。",
        "notable_en": "World's top-5 asset manager; Guide to the Markets quarterly publication is industry benchmark; David Kelly's market strategy team globally cited.",
        "notable_zh": "全球前 5 大资产管理公司；《Guide to the Markets》季度报告是机构投资行业基准；David Kelly 市场策略团队全球被广泛引用。",
    },
    "verdad-capital": {
        "founded": "2014", "aum": "~$1.5B", "hq": "Boston, MA",
        "type_en": "Quantitative Boutique", "type_zh": "量化精品店",
        "desc_zh": "Boston 量化价值投资机构，2014 年由 Dan Rasmussen 创立（前 Bain Capital）。Weekly Research 系列以学术风格的实证研究闻名，主题涵盖私募股权真实回报、杠杆微盘股因子、日本资本效率等小众但深入的领域。研究内容自由开放，不设付费墙。",
        "notable_en": "Founded by Dan Rasmussen (ex-Bain Capital); empirical research dismantling private equity return claims; pioneered leveraged microcap factor research.",
        "notable_zh": "Dan Rasmussen（前 Bain Capital）创立；以拆解私募股权回报神话的实证研究著称；杠杆微盘因子研究先驱。",
    },
    "msci-research": {
        "founded": "1969", "aum": "~$23T benchmarked", "hq": "New York, NY",
        "type_en": "Listed Index/Analytics Provider (NYSE)", "type_zh": "上市指数与分析提供商 (纽交所)",
        "desc_zh": "全球领先的指数、ESG/气候分析与因子模型提供商，1969 年由 Capital International 创立，2007 年从 Morgan Stanley 分拆独立上市。核心业务覆盖：ACWI/EAFE/新兴市场基准指数（全球约 $23T 资金跟踪）、Quality/Value/Momentum 等因子指数、ESG 与气候评级、多资产风险模型与指数构建方法论。",
        "notable_en": "MSCI ACWI/EAFE/EM indexes benchmarked by ~$23T globally; pioneered factor index construction (Quality, Value, Momentum); ESG ratings used by 1,700+ institutional investors.",
        "notable_zh": "MSCI ACWI/EAFE/新兴市场指数全球跟踪规模约 $23 万亿；首创因子指数构建方法论（质量、价值、动量）；ESG 评级被 1,700+ 机构投资者采用。",
    },
    "natixis-im": {
        "founded": "2007", "aum": "~$1.5T", "hq": "Paris, France / Boston, MA",
        "type_en": "Multi-Affiliate Asset Manager", "type_zh": "多附属机构资管平台",
        "desc_zh": "法国 Groupe BPCE 旗下多附属机构资管平台，2007 年合并成立。汇集 15+ 家投资附属机构——Loomis Sayles（核心固收/credit）、Harris Associates（价值股）、Mirova（ESG/气候/影响力投资）等——以联邦化模式保留各家投资风格自主性。策略覆盖固定收益、价值股票、ESG/气候、多资产配置，欧洲 + 北美双总部。",
        "notable_en": "Multi-affiliate model preserves boutique autonomy across Loomis Sayles, Harris Associates, Mirova, etc.; Tactical Take podcast is one of the most accessible macro/portfolio strategy series among large managers.",
        "notable_zh": "多附属机构模式在 Loomis Sayles、Harris Associates、Mirova 等品牌下保留精品店自主性；Tactical Take 播客是大型资管中最易获取的宏观与组合策略系列之一。",
    },
    "apollo-global-management": {
        "founded": "1990", "aum": "~$1.03T", "hq": "New York, NY",
        "type_en": "Listed Alt Manager (NYSE)", "type_zh": "上市另类资管 (纽交所)",
        "desc_zh": "美国最大私募信贷/另类资管之一，1990 年由 Leon Black、Marc Rowan、Joshua Harris 创立。核心业务：私募信贷（直接贷款、ABF 资产支持金融开创者）、私募股权（杠杆收购起家）、房地产、保险负债驱动投资。2022 年与 Athene 合并后成为美国最大年金/保险关联资管，永续保险负债成为基金重要资金来源。",
        "notable_en": "Pioneered private credit ABF (asset-backed finance); Athene merger created largest US insurance-linked asset manager; Marc Rowan and Torsten Slok widely cited on macro/private credit.",
        "notable_zh": "私募信贷 ABF（资产支持金融）开创者；与 Athene 合并后成为美国最大保险关联资管；Marc Rowan 与首席经济学家 Torsten Slok 是宏观与私募信贷领域的关键意见领袖。",
    },
    "kkr": {
        "founded": "1976", "aum": "~$758B", "hq": "New York, NY",
        "type_en": "Listed Alternative Asset Manager (NYSE: KKR)", "type_zh": "上市另类资产管理公司 (纽交所: KKR)",
        "desc_zh": "全球最大另类资产管理人之一，1976 年由 Henry Kravis、George Roberts 和 Jerome Kohlberg 创立，开创现代杠杆收购模式。业务涵盖私募股权、基础设施、地产、私募信贷及保险（通过 Global Atlantic 拓展），2010 年纽交所上市。",
        "notable_en": "1988 RJR Nabisco buyout ($25B, the largest LBO at the time, subject of 'Barbarians at the Gate'). KKR Global Macro & Asset Allocation (GMAA) team led by Henry McVey produces widely-cited macro/portfolio research.",
        "notable_zh": "1988 年主导对 RJR Nabisco 的 250 亿美元杠杆收购（当时史上最大 LBO，《门口的野蛮人》原型）。Henry McVey 领衔的 KKR Global Macro & Asset Allocation (GMAA) 团队定期发布广为机构引用的宏观及组合配置研究。",
    },
    "janus-henderson": {
        "founded": "1969", "aum": "~$480B", "hq": "London, UK / Denver, CO",
        "type_en": "Active Asset Manager (private; delisted 2026)", "type_zh": "主动管理型资管 (已私有化，2026 退市)",
        "desc_zh": "2017 年由 Janus Capital（1969，美国）与 Henderson Group（1934，英国）合并成立，纽交所上市。覆盖股票、固收、多资产及另类投资。宏观研究以全球利率周期和地缘政治框架见长；固收团队聚焦投资级信贷与国债；股票侧重科技、医疗健康及成长赛道。2026 年 6 月由 Trian、General Catalyst 与卡塔尔投资局 (QIA) 完成约 74 亿美元私有化，并从纽交所退市。",
        "notable_en": "Nick Sheridan's value equity team; Ben Lofthouse's global equity income franchise; Myron Scholes (Nobel laureate) formerly on advisory board.",
        "notable_zh": "Nick Sheridan 价值股权团队；Ben Lofthouse 全球股息成长策略；宏观洞察系列持续跟踪全球利率周期与地缘政治风险。",
    },
    "research-affiliates": {
        "founded": "2002", "aum": "~$33B", "hq": "Newport Beach, CA",
        "type_en": "Quantitative Research / Active Manager", "type_zh": "量化研究 / 主动管理机构",
        "desc_zh": "Newport Beach 量化投资研究机构，2002 年由 Rob Arnott 创立，2026 年更名为 Syzygy Asset Management（原 Research Affiliates）。开创 RAFI 基本面指数——按销售/现金流/账面/分红等经济体量加权，作为市值加权基准的替代方案。2026 年 8 月以 4.9 亿美元将 RAFI Indices 指数业务出售给 TMX Group，转型为研究驱动的主动管理机构（管理规模约 330 亿美元）。Insights 系列以学术风格的资产配置与长期回报预期分析见长。",
        "notable_en": "Founded by Rob Arnott (2002) as Research Affiliates, renamed Syzygy Asset Management in 2026; pioneered fundamental indexation (RAFI) as alternative to cap-weighted benchmarks; widely-cited Capital Market Assumptions and smart-beta research; sold the RAFI Indices business to TMX Group (US$490M, closed Aug 2026) and now runs ~$33B as a research-led active manager.",
        "notable_zh": "Rob Arnott 2002 年创立；首创基本面指数（RAFI）作为市值加权基准的替代方案；Capital Market Assumptions 与 Smart Beta 研究为机构广泛引用；2026 年 8 月将 RAFI Indices 指数业务以 4.9 亿美元出售给 TMX Group，现以研究驱动的主动管理机构运营，管理规模约 330 亿美元。",
    },
    "gsam": {
        "founded": "1988", "aum": "~$4.0T", "hq": "New York, USA",
        "type_en": "Asset Management Arm of Global IB", "type_zh": "全球投行旗下资产管理子公司",
        "desc_zh": "高盛集团旗下资产管理子公司，全球前十大资管之一，跨公开市场与另类资产管理约 4.0 万亿美元。业务涵盖多资产配置、主动股票、固定收益（含 GIPS 机构平台）、ETF 与流动性管理，以及由 External Investing Group 与并购整合后的另类平台主导的私募股权、私募信贷、地产、基础设施和对冲基金多策略。服务机构、主权基金、保险及顾问渠道。",
        "notable_en": "Manages one of the world's largest fixed-income franchises; following the 2020 absorption of Goldman's Merchant Banking Division and the 2022 NN Investment Partners acquisition, alternatives AUM has scaled to ~$430B (private credit, PE, real assets, hedge funds). Petershill platform takes minority stakes in alternative GPs.",
        "notable_zh": "全球最大固收主动管理平台之一；2020 年整合高盛 Merchant Banking 部门、2022 年完成 NN Investment Partners 收购后，另类资产管理规模达约 4300 亿美元（私募信贷、私募股权、实物资产、对冲基金）。Petershill 平台对外少数股权投资多家另类 GP。",
    },
    "robeco": {
        "founded": "1929", "aum": "~€273B", "hq": "Rotterdam, Netherlands",
        "type_en": "Asset Manager", "type_zh": "资产管理公司",
        "desc_zh": "荷兰资产管理公司（~2730 亿欧元 AUM），1929 年成立于鹿特丹。量化股票投资先驱，1990 年代起将可持续投资 / ESG 全面整合到投资流程。强项：新兴市场股票、全球信贷、因子（价值/动量/质量/低波）策略。",
        "notable_en": "Quant equity pioneer (factor strategies since the 1990s) and one of the earliest mainstream managers to fully integrate sustainability/ESG into core investing; long-standing emerging-markets equity franchise.",
        "notable_zh": "量化股票投资先驱（1990 年代起部署因子策略），最早将可持续 / ESG 全面整合到主流投资流程的资管之一；新兴市场股票特许经营历史悠久。",
    },
    "de-shaw": {
        "founded": "1988", "aum": "~$117B", "hq": "New York, USA",
        "type_en": "Quantitative Hedge Fund / Multi-Strategy", "type_zh": "量化对冲基金 / 多策略",
        "desc_zh": "由计算机科学家 David E. Shaw 于 1988 年创立的量化多策略对冲基金（约 $117B AUM），以系统化/统计套利投资和深度技术能力见长。覆盖全球股票、宏观、信贷、可转债与私募资本；以严格的量化研究流程和强工程化基础设施区别于传统对冲基金。",
        "notable_en": "Pioneer of computational/statistical-arbitrage investing; its alumni network spawned Two Sigma and other quant firms, and Jeff Bezos conceived Amazon while a vice-president at the firm. The Library publishes long-form quant research papers (often only 1-3 per year) with academic-style rigor.",
        "notable_zh": "计算/统计套利量化投资的先驱；前员工创立了 Two Sigma 等量化机构，Jeff Bezos 亦在 D.E. Shaw 任副总裁期间萌生并创立 Amazon。Library 每年只发布 1-3 篇长篇量化研究论文，学术级别的严谨性。",
    },
    "metlife-im": {
        "founded": "1868", "aum": "~$700B", "hq": "Whippany, New Jersey, USA",
        "type_en": "Institutional Asset Manager (MetLife investment arm)", "type_zh": "机构资产管理（MetLife 投资部门）",
        "desc_zh": "MetLife 旗下机构资产管理平台（约 $700B AUM，截至 2026 年 3 月 31 日），总部位于新泽西州 Whippany。2025 年 12 月 30 日完成对 PineBridge Investments 的收购（不含其中国合资公司与私募股权基金业务），PineBridge 研究团队自此改在 MIM 平台发布。业务覆盖公开市场固定收益、私募信贷、不动产、农业金融、基础设施与多资产宏观策略。",
        "notable_en": "Investment arm of MetLife (founded 1868). Completed the $1.2B acquisition of PineBridge Investments on 30 December 2025; article bylines still read 'PineBridge Investments, a MetLife Investment Management company'. Recurring research: Global Risks Update, Relative Value & Tactical Asset Allocation, and the quarterly Leveraged Finance Asset Allocation Insights inherited from PineBridge.",
        "notable_zh": "MetLife（1868 年创立）的投资管理部门。2025 年 12 月 30 日以 12 亿美元完成对 PineBridge Investments 的收购，文章署名仍标注 'PineBridge Investments, a MetLife Investment Management company'。代表研究：Global Risks Update、Relative Value & Tactical Asset Allocation，以及承自 PineBridge 的季度 Leveraged Finance Asset Allocation Insights。",
    },
    "ares-management": {
        "founded": "1997", "aum": "~$671B", "hq": "Los Angeles, USA",
        "type_en": "Listed Alternative Asset Manager (NYSE: ARES)", "type_zh": "上市另类资产管理公司 (NYSE: ARES)",
        "desc_zh": "全球领先另类资产管理公司（约 $671B AUM），1997 年由 Tony Ressler 等人创立，2014 年纽交所上市。核心业务：私募信贷（美国直接借贷与中端市场最大平台之一）、私募股权、不动产/基础设施，以及通过 Aspida 开展的保险解决方案。",
        "notable_en": "Pioneer of US middle-market direct lending; Ares Capital Corporation (NASDAQ: ARCC) is the largest publicly traded BDC. Acquired Landmark Partners (2021), AMP Capital infrastructure (2022) and GLP Capital Partners' international platform (2025), expanding real assets footprint substantially.",
        "notable_zh": "美国中端市场直接借贷开创者；旗下 Ares Capital Corporation（NASDAQ: ARCC）是规模最大的上市 BDC。先后并购 Landmark Partners（2021）、AMP Capital 基础设施业务（2022）与 GLP Capital Partners 国际平台（2025），大幅扩展实物资产规模。",
    },
    "matthews-asia": {
        "founded": "1991", "aum": "~$6.0B", "hq": "San Francisco, CA",
        "type_en": "Asia/EM Equity Specialist", "type_zh": "亚洲/新兴市场股票专家",
        "desc_zh": "专注亚洲与新兴市场股票的资产管理公司，1991 年创立，2026 年 7 月创始人 G. Paul Matthews 与执行主席 Mark Headley 完成控股权收购、回归独立私人持股，办公室设于旧金山与香港，管理规模约 60 亿美元。坚持主动、自下而上的基本面投资，覆盖中国、印度、日本及更广泛的新兴市场，产品线涵盖全市值成长、股息、小盘与创新主题，并新增主动型 ETF。",
        "notable_en": "One of the longest-established US-based Asia and emerging-markets equity specialists (founder G. Paul Matthews and Executive Chairman Mark Headley acquired controlling ownership in July 2026, returning the firm to independent ownership); expanded from mutual funds into active ETFs in 2022, with CIO Sean Taylor leading a San Francisco- and Hong Kong-based investment team.",
        "notable_zh": "美国历史最悠久的专注亚洲及新兴市场股票的投资机构之一（1991 年成立；2026 年 7 月创始人 G. Paul Matthews 与执行主席 Mark Headley 完成控股权收购，回归独立所有）；2022 年从共同基金扩展至主动型 ETF，由首席投资官 Sean Taylor 领导旧金山与香港两地的投研团队。",
    },
    "capital-group": {
        "founded": "1931", "aum": "~$3.3T", "hq": "Los Angeles, California, USA",
        "type_en": "Active Asset Manager", "type_zh": "主动型资产管理公司",
        "desc_zh": "全球最大的主动型资产管理公司之一（约 3.3 万亿美元 AUM），1931 年由 Jonathan Bell Lovelace 创立于洛杉矶，是 American Funds 的母公司。招牌「Capital System」让多位基金经理各自独立管理同一只基金的不同份额，再辅以长期、基本面驱动的主动投资，覆盖全球股票、固定收益与多资产策略。",
        "notable_en": "Home to the American Funds; pioneered 'The Capital System' multi-manager structure where several portfolio managers each run an independent sleeve of a single fund, pursuing consistent long-horizon active returns at massive scale.",
        "notable_zh": "American Funds 的母公司；首创「Capital System」多经理人结构——一只基金由多位经理人各自管理独立份额，在巨大规模下追求稳定的长期主动回报。",
    },
    "acadian-asset": {
        "founded": "1986", "aum": "~$233B", "hq": "Boston, MA",
        "type_en": "Quant Asset Manager", "type_zh": "量化资产管理公司",
        "desc_zh": "全球领先的量化、系统化投资管理公司（管理规模约 ~$233B），1986 年创立，总部位于波士顿。以因子驱动的自下而上选股著称：用模型对全球数千只股票按估值、质量、成长与市场情绪等信号系统化打分，覆盖全球、国际、新兴及前沿市场股票，并将同一套量化流程延伸至系统化信用与多资产策略。",
        "notable_en": "One of the oldest and largest systematic equity managers; its factor-based process spans global, international, emerging- and frontier-market equities and has been extended to systematic fixed income. Publicly traded on the NYSE as AAMI (formerly BrightSphere Investment Group).",
        "notable_zh": "业界历史最悠久、规模最大的系统化股票管理人之一；因子化流程覆盖全球、国际、新兴及前沿市场股票，并已延伸至系统化固定收益。以 NYSE 代码 AAMI 上市（前身为 BrightSphere Investment Group）。",
    },
    "lazard-am": {
        "founded": "1848", "aum": "~$260B", "hq": "New York, NY",
        "type_en": "Independent Active Manager", "type_zh": "独立主动管理资产公司",
        "desc_zh": "全球主动管理资产公司，1848 年创立，总部位于纽约，以新兴市场股票和宏观固定收益研究著称。覆盖股票、固定收益、多资产与实物资产策略，尤其在新兴市场基本面分析和地缘政治宏观研究方面具有深度积累。",
        "notable_en": "EM equity specialist and macro fixed-income manager; 'Lazard Perspective' research is widely cited for geopolitics, EM fundamentals, and global monetary policy analysis; founded by the Lazard brothers in New Orleans, 1848.",
        "notable_zh": "新兴市场股票和宏观固定收益领域专家；《Lazard Perspective》系列研究以地缘政治分析、新兴市场基本面和全球货币政策洞察著称；由 Lazard 兄弟 1848 年于新奥尔良创立。",
    },
    "rothschild-co-am": {
        "founded": "1811", "aum": "~€47B", "hq": "Paris, France",
        "type_en": "Boutique Asset Manager", "type_zh": "精品资产管理公司",
        "desc_zh": "罗斯柴尔德集团旗下精品主动资产管理部门,总部位于巴黎,管理约 €47B 资产,约 170 名员工遍布 9 个国家。秉持高信念、研究驱动的投资理念,覆盖多资产与宏观配置、欧洲及主题股票、信贷与固定收益,并融入财富管理视角,关注地缘政治、另类资产与 ESG。背靠逾两百年罗斯柴尔德金融世家传承。",
        "notable_en": "Active boutique within the 200-year-old Rothschild & Co group; the controlling family also owns the Bordeaux first-growth estates Château Lafite and Mouton Rothschild. The asset-management arm runs conviction-driven European equity, multi-asset and credit strategies for institutional and intermediary clients.",
        "notable_zh": "背靠拥有逾两百年历史的罗斯柴尔德金融世家;控股家族同时拥有波尔多一级名庄拉菲(Château Lafite)与木桐(Mouton Rothschild)。资产管理部门为机构与中介客户运作高信念欧洲股票、多资产及信贷策略。",
    },
    "goehring-rozencwajg": {
        "founded": "2015", "aum": "~$1.5B", "hq": "New York, USA",
        "type_en": "Natural Resources Asset Manager", "type_zh": "自然资源资产管理",
        "desc_zh": "专注自然资源的逆向价值投资精品资管（管理规模 ~$1.5B），2015 年由 Leigh Goehring 与 Adam Rozencwajg 在纽约创立。深耕能源、贵金属、铀、农业与基本金属的基本面研究，以大宗商品资本周期分析框架和集中持仓的长线逆向投资著称。",
        "notable_en": "Quarterly market commentaries read by 10,000+ investment professionals. Leigh Goehring has managed natural-resources portfolios since 1991 (Prudential Jennison, then Chilton's $5B Global Natural Resources Fund).",
        "notable_zh": "季度市场评论拥有超过 1 万名专业投资者读者。Leigh Goehring 自 1991 年起管理自然资源组合（先后执掌 Prudential Jennison 与 Chilton 规模达 $5B 的全球自然资源基金）。",
    },
    "cohen-steers": {
        "founded": "1986", "aum": "~$94B", "hq": "New York, USA",
        "type_en": "Asset Manager (Real Assets Specialist)", "type_zh": "资产管理（实物资产专家）",
        "desc_zh": "实物资产与另类收益专业资管（约 $94B AUM），1986 年由 Martin Cohen 与 Robert Steers 在纽约创立，是美国首家专注上市房地产证券的投资公司。核心领域：REITs、优先证券、上市基础设施与自然资源股票。",
        "notable_en": "Pioneered listed real-estate investing in the US; among the world's largest REIT securities managers (third largest as of 2025). Research spans real estate, preferreds, infrastructure and resource equities.",
        "notable_zh": "美国上市房地产投资先驱，全球第三大 REIT 证券管理机构（2025）。研究覆盖房地产、优先证券、基础设施与自然资源股票。",
    },
    "principal-am": {
        "founded": "1879", "aum": "$577.9B", "hq": "Des Moines, USA",
        "type_en": "Asset Manager", "type_zh": "资产管理",
        "desc_zh": "Principal Financial Group（1879 年创立）旗下全球资管板块（$577.9B AUM），总部位于美国 Des Moines。业务覆盖股票、固定收益、多资产配置与房地产投资，服务 80 多个市场的 1,600 余家机构客户，商业地产投资平台位居美国前列。",
        "notable_en": "Publishes timely macro reaction notes on Fed/ECB decisions and the quarterly Global Market Perspectives outlook; its real-estate research arm covers one of the largest US commercial property portfolios.",
        "notable_zh": "以 Fed/ECB 决议快评与季度《Global Market Perspectives》宏观展望著称；房地产研究依托美国最大商业地产投资组合之一。",
    },
    "franklin-templeton": {
        "founded": "1947", "aum": "~$1.66T", "hq": "San Mateo, California, USA",
        "type_en": "Global Asset Manager (multi-boutique)", "type_zh": "全球资产管理（多精品店模式）",
        "desc_zh": "全球最大的独立资产管理公司之一，管理规模约 1.66 万亿美元。1947 年由 Rupert H. Johnson Sr. 创立于纽约，总部现设加州圣马特奥。采用多精品店模式运营：Templeton 主打新兴市场价值股，Western Asset 与 Brandywine 负责固定收益，Clarion 做地产，另有 Legg Mason、Putnam 等品牌，覆盖股票、债券、新兴市场与多资产策略。",
        "notable_en": "Home of Sir John Templeton, the pioneer of global contrarian value investing whose Templeton Growth Fund set the template for cross-border equity investing. Scaled into a top-tier multi-boutique platform through the Legg Mason (2020) and Putnam (2024) acquisitions.",
        "notable_zh": "旗下 Templeton 系出自全球逆向价值投资先驱约翰·邓普顿爵士，其 Templeton Growth Fund 奠定了跨国股票投资的范式。通过收购 Legg Mason（2020）与 Putnam（2024）扩张为顶级多精品店平台。",
    },
    "partners-group": {
        "founded": "1996", "aum": "~$186B", "hq": "Baar-Zug, Switzerland",
        "type_en": "Private Markets Asset Manager", "type_zh": "私募市场资产管理",
        "desc_zh": "瑞士上市的私募市场专家，1996 年创立于楚格州 Baar，管理规模约 $186B。以「转型式投资」为核心：在私募股权、私募信贷、基础设施与房地产中取得控股权，靠运营改造而非杠杆创造回报，并按主题（去碳化、供应链重构等）自上而下选赛道。区别于同业之处在于很早就把常青半流动基金做成主力产品线，把私募市场开放给财富管理渠道。",
        "notable_en": "A pioneer of evergreen semi-liquid private-markets vehicles, which now sit alongside traditional closed-ended programs and mandates as one of its three AuM pillars. Targets USD 450 billion of AuM by 2033.",
        "notable_zh": "常青型半流动私募基金的开创者之一，该产品线已与传统封闭式基金、专户并列为其三大 AuM 支柱。公司公开目标是 2033 年把管理规模做到 $450B。",
    },
    "blue-owl-capital": {
        "founded": "2021", "aum": "~$319B", "hq": "New York, USA",
        "type_en": "Alternative Asset Manager", "type_zh": "另类资产管理",
        "desc_zh": "美国另类资产管理公司，2021 年由 Owl Rock 与 Dyal Capital 合并而成并登陆纽交所（NYSE: OWL），管理规模约 $319B。三大平台：面向中高端市场赞助商的直接借贷、含数据中心的净租赁实物资产、以及 GP 战略资本——收购其他另类管理人的少数股权，这条赛道由前身 Dyal 开创。逾 $225B 属永久资本，无被迫抛售压力。",
        "notable_en": "Its GP Strategic Capital arm (formerly Dyal) effectively created the GP-stakes niche and set a record with the $12.9B close of GP Stakes V in 2023. The credit platform runs Blue Owl Capital Corporation, the second-largest publicly traded BDC, and the firm has bought its way into new asset classes almost yearly — Oak Street, Wellfleet, Prima, Kuvare, Atalaya, IPI Partners.",
        "notable_zh": "GP 战略资本平台（前身 Dyal）开创了 GP 少数股权这一细分赛道，2023 年 GP Stakes V 以 $12.9B 创下该品类募集纪录。信贷平台旗下的 Blue Owl Capital Corporation 是美国第二大上市 BDC。公司几乎每年靠收购进入新资产类别：Oak Street、Wellfleet、Prima、Kuvare、Atalaya、IPI Partners。",
    },
    "loomis-sayles": {
        "founded": "1926", "aum": "~$435B", "hq": "Boston, USA",
        "type_en": "Asset Manager (Fixed Income)", "type_zh": "资产管理（固定收益）",
        "desc_zh": "1926 年创立于波士顿的老牌固定收益管理人，管理规模 ~$435B。以自下而上的信用研究立身：中央研究团队覆盖企业债、证券化产品、市政债与主权债，之上是一批被称为 Alpha Engine 的自治专才团队，各有独立投资哲学。强项在多部门与全球固定收益、新兴市场债和市政债，另设一支长期集中持股的成长股团队。",
        "notable_en": "Runs an \"Alpha Engine\" model — specialist teams with distinct philosophies drawing on one shared central research bench rather than a single house view, which is why its municipal, global fixed income and EM debt desks publish independent monthly outlooks. Its growth-equity arm was founded and is still led by CIO Aziz Hamzaogullari.",
        "notable_zh": "招牌是 \"Alpha Engine\" 模式：各投资团队保有独立投资哲学，共用同一套中央研究平台，而非统一的公司观点——所以市政债、全球固定收益、新兴市场债三条线各自发布月度展望。成长股团队由 CIO Aziz Hamzaogullari 创立并领导至今。",
    },
    "resonanz-capital": {
        "founded": "2019", "aum": "~$6B", "hq": "Frankfurt, Germany",
        "type_en": "Alternatives Multi-Strategy Manager", "type_zh": "另类多策略资管",
        "desc_zh": "德国法兰克福的另类投资专家，2019 年创立、受 BaFin 监管，顾问与管理规模约 ~$6B。特色是不做单一管理人推荐，而把对冲基金、流动性另类策略与开放架构 QIS（量化投资策略）拼装成多策略组合：旗舰产品 Jazz 是可日度申赎的多策略 UCITS，另有为机构定制的叠加与防御性委托。",
        "notable_en": "Runs Jazz, billed as the first daily-liquid UCITS to combine open-architecture QIS with multi-strategy portfolio design. Its research desk publishes a monthly QIS performance review plus a public QIS dashboard, drawing on a database of 10,000+ tracked investment products.",
        "notable_zh": "旗舰产品 Jazz 号称首只把开放架构 QIS 与多策略组合设计结合起来的日度流动性 UCITS。研究团队每月发布 QIS 表现回顾并维护公开的 QIS dashboard，背后是覆盖一万余只投资产品的数据库。",
    },
    "baillie-gifford": {
        "founded": "1908", "aum": "~£197B", "hq": "Edinburgh, United Kingdom",
        "type_en": "Asset Manager (Growth Equity)", "type_zh": "资产管理（成长股）",
        "desc_zh": "爱丁堡的成长股投资机构，1908 年由 Augustus Baillie 与 T J Carlyle Gifford 从橡胶产业投资起家，现管理约 £197B 资产，是英国唯一大规模独立无限责任投资合伙制公司（无外部股东，合伙人自担风险）。风格为长周期、低换手、高集中度，专注寻找少数驱动指数回报的高成长公司，覆盖全球/国际成长、美股成长与新兴市场。",
        "notable_en": "Its listed vehicles hold private companies alongside public equities — the trusts took SpaceX stakes from 2018, and the firm was once Tesla's largest institutional shareholder. Flagship Scottish Mortgage dates back to a 1913 renaming and remains its best-known long-horizon growth trust.",
        "notable_zh": "旗下上市信托在公开股票之外直接持有未上市公司：2018 年起买入 SpaceX，并曾是特斯拉最大的机构股东。招牌产品 Scottish Mortgage 信托可追溯至 1913 年更名，至今仍是其最知名的长周期成长载体。",
    },
    "mfs-investment-management": {
        "founded": "1924", "aum": "~$645B", "hq": "Boston, USA",
        "type_en": "Asset Manager (active, long-only)", "type_zh": "资产管理（主动多头）",
        "desc_zh": "美国最老的资管公司之一，1924 年在波士顿创立全美第一只开放式共同基金（Massachusetts Investors Trust），现为加拿大永明金融（Sun Life）全资子公司，管理规模约 ~$645B。只做主动管理：全球与区域股票、固定收益（利率、信用、市政债、新兴市场债）及多资产，依托分析师与基金经理共用的长期基本面研究平台自下而上选股选券，不做量化或指数化产品。",
        "notable_en": "Invented the US open-end mutual fund: Massachusetts Investors Trust launched 21 March 1924 and still operates today. Its weekly \"Week in Review\" macro wrap and \"Strategist's Corner\" commentary anchor a research output that leans on multi-decade holding periods and stewardship rather than trading calls.",
        "notable_zh": "开创了美国开放式共同基金这一品类——1924 年 3 月 21 日成立的 Massachusetts Investors Trust 至今仍在运作。研究输出以每周宏观综述 Week in Review 和策略师专栏 Strategist's Corner 为主，风格强调跨周期长持有与管理人尽责，而非短线交易观点。",
    },
    "northleaf-capital": {
        "founded": "2009", "aum": "~$32B", "hq": "Toronto, Canada",
        "type_en": "Private Markets Manager (PE / Private Credit / Infra)", "type_zh": "私募市场管理人（私募股权 / 私募信贷 / 基础设施）",
        "desc_zh": "多伦多的全球私募市场管理人，2009 年从道明银行（TD Bank）分拆独立，累计募集承诺资本 ~$32B。只做中端市场，三大平台并行：私募股权（二级份额、初级基金、直接跟投、创投成长）、私募信贷（企业直贷、资产支持特殊金融、NAV 贷款）与基础设施（通信、能源转型等长周期核心资产）。2020 年起由 Power 集团旗下 Mackenzie Investments 与 Great-West Lifeco 共同持股。",
        "notable_en": "Spun out of TD Bank in 2009 and given a long-term ownership structure in 2020 with Power Corporation's Mackenzie Investments and Great-West Lifeco. Crossed US$30B of cumulative capital commitments in 2025, raised from 375+ institutional and family-office investors across 10 offices; publishes quarterly Private Equity and Private Credit Market Updates.",
        "notable_zh": "2009 年从道明银行分拆，2020 年与 Power 集团旗下 Mackenzie Investments、Great-West Lifeco 建立长期股权结构。2025 年累计承诺资本突破 300 亿美元，投资人超 375 家机构与家族办公室，全球 10 个办公室；按季发布私募股权与私募信贷市场综述。",
    },
    "hamilton-lane": {
        "founded": "1991", "aum": "~$147B", "hq": "Conshohocken, PA",
        "type_en": "Private Markets Solutions (Primaries / Secondaries / Direct / Evergreen)", "type_zh": "私募市场投资解决方案（初级基金 / 二级份额 / 直投 / 常青基金）",
        "desc_zh": "总部位于美国宾夕法尼亚州 Conshohocken，1991 年创立起只做私募市场。全权委托资产 ~$147B，另有约 $914B 非全权监管资产（合计约 $1.06T，截至 2026-06-30）。为机构客户设计并监管私募市场组合：定制化管理账户、初级基金、二级份额、直接股权、直接信贷、基础设施/实物资产、房地产与创投成长，并为私人财富客户提供常青基金。",
        "notable_en": "Combined assets under management and supervision passed $1.0T (as of 2026-06-30), of which ~$914B is non-discretionary advisory oversight. Publishes a Weekly Research Briefing on macro markets and private-markets trends, alongside in-house private markets data and technology tools.",
        "notable_zh": "管理与监管资产合计突破 1 万亿美元（截至 2026-06-30），其中约 9140 亿美元为非全权顾问监管资产。按周发布 Weekly Research Briefing，点评宏观市场与私募市场动向，并自建私募市场数据与技术工具。",
    },
    "fulcrum-asset-management": {
        "founded": "2004", "aum": "~$7.5B", "hq": "London, UK",
        "type_en": "Macro / Multi-Asset Manager (Absolute Return)", "type_zh": "宏观 / 多资产管理人（绝对收益）",
        "desc_zh": "伦敦独立资产管理公司，2004 年由前高盛高管 Gavyn Davies 与 Andrew Stevens 创立，管理资产约 $7.5B，在伦敦、纽约和东京设有办公室。以宏观经济研究为根基做绝对收益投资：主观宏观判断结合全系统化的宏观预测与组合构建引擎 MARS，产品覆盖分散化绝对收益、多资产、股票与另类投资方案。",
        "notable_en": "Founder and Executive Chairman Gavyn Davies hosts regular \"Fireside Chat\" and \"Deeper Dive\" macro videos; research notes publish what MARS, the firm's systematic macro forecasting engine, implies for asset valuations and allocation.",
        "notable_zh": "创始人兼执行主席 Gavyn Davies 定期主持 \"Fireside Chat\" 与 \"Deeper Dive\" 宏观视频；研究报告公开其系统化宏观预测引擎 MARS 对资产估值与配置的判断。",
    },
    "rbc-bluebay": {
        "founded": "2001", "aum": "~$598B", "hq": "London, UK",
        "type_en": "Fixed Income Specialist / Asset Manager (RBC GAM)", "type_zh": "固定收益专家 / 资产管理（RBC GAM 旗下）",
        "desc_zh": "总部位于伦敦，2001 年以 BlueBay 之名创立，2010 年被加拿大皇家银行收购，现为 RBC 环球资产管理（RBC GAM）在北美以外的业务品牌；RBC GAM 整体管理资产约 $598B（截至 2026-06-30）。以主动信用、高收益、新兴市场债务与全球宏观债券策略见长，另有股票与另类投资能力。",
        "notable_en": "One of Europe's best-known credit and emerging-market debt houses; publishes frequent macro and fixed-income commentary, the \"Dollars and Sense\" podcast and monthly \"Markets with Mike\" webinars.",
        "notable_zh": "欧洲知名的信用与新兴市场债务管理人之一；频繁发布宏观与固收评论，并有 \"Dollars and Sense\" 播客和月度 \"Markets with Mike\" 网络研讨会。",
    },
    "bnp-paribas-am": {
        "founded": "2007", "aum": "~€1.7T", "hq": "Paris, France",
        "type_en": "Asset Manager (Bank-Owned, Multi-Asset)", "type_zh": "资产管理（银行系，多资产）",
        "desc_zh": "法国巴黎银行集团旗下资产管理公司，总部巴黎，管理资产约 €1.7T（含顾问资产，截至 2026-06-30），2025 年收购并于 2026 年初整合安盛投资管理（AXA IM）后跻身欧洲前三大资管。业务覆盖多资产、固定收益与股票，为保险和养老金提供长期储蓄管理，另类资产约 €300B，长期以可持续投资为特色。",
        "notable_en": "Absorbed AXA Investment Managers (acquisition completed 1 July 2025), becoming a top-3 European asset manager. Chief Market Strategist Daniel Morris writes the weekly \"View from the markets\" and \"Take Two\" market notes; multi-asset and emerging-market-debt teams publish regular investment views.",
        "notable_zh": "2025 年 7 月 1 日完成收购安盛投资管理（AXA IM），跻身欧洲前三大资管。首席市场策略师 Daniel Morris 撰写每周 \"View from the markets\" 与 \"Take Two\" 市场点评；多资产与新兴市场债团队定期发布投资观点。",
    },
    "capital-fund-management": {
        "founded": "1991", "aum": "~$36B+", "hq": "Paris, France",
        "type_en": "Quant Hedge Fund", "type_zh": "量化对冲基金",
        "desc_zh": "总部位于巴黎的量化与系统化资管公司，1991 年由 Jean-Pierre Aguilar 创立，管理规模约 $36B+（2026 年 9 月）。以物理学式的科研文化著称，从管理期货/趋势跟踪起家，现以旗舰多策略项目和日内交易为主，服务全球机构与财富管理客户，在纽约、伦敦、多伦多、上海设有办公室。",
        "notable_en": "Chairman and chief scientist Jean-Philippe Bouchaud, a statistical physicist, founded Science & Finance in 1994, which merged into CFM in 2000; the firm co-runs an econophysics chair and publishes academic market-microstructure research.",
        "notable_zh": "董事长兼首席科学家 Jean-Philippe Bouchaud 为统计物理学家，1994 年创立的 Science & Finance 于 2000 年并入 CFM；公司与学界合办计量经济物理学讲席，长期发表市场微观结构方面的学术研究。",
    },
    "madison-investments": {
        "founded": "1974", "aum": "~$28B", "hq": "Madison, WI, USA",
        "type_en": "Asset Manager", "type_zh": "资产管理",
        "desc_zh": "总部位于美国威斯康星州麦迪逊的独立、员工持股资产管理公司，1974 年成立，管理规模约 $28B（截至 2026 年 3 月 31 日）。奉行以风险管理为核心的 \"Participate and Protect\" 投资理念，力求在分享长期上涨的同时控制下行风险，提供固定收益、股票与多资产策略，客户涵盖投资顾问、机构、信用社与保险公司。",
        "notable_en": "Trademarked \"Participate and Protect\" philosophy built around downside protection; since May 2026 its fixed-income team publishes the monthly \"The Issue at Hand\" podcast, hosted by Christopher Aleman, explaining bond-market risks for advisors, with full transcripts posted.",
        "notable_zh": "以注册商标 \"Participate and Protect\" 的下行保护理念著称；2026 年 5 月起固定收益团队推出月度播客 \"The Issue at Hand\"（Christopher Aleman 主持），面向投资顾问讲解债券市场风险，并在官网发布完整文字稿。",
    },
    "muzinich": {
        "founded": "1988", "aum": "~$43B", "hq": "New York, USA",
        "type_en": "Credit Specialist Asset Manager", "type_zh": "信用专业资产管理",
        "desc_zh": "总部位于纽约的独立私有企业信用专业资管，1988 年成立，管理资产约 $43B（2026 年 2 月底）。业务 100% 聚焦信用：公开市场覆盖高收益、投资级、新兴市场与多资产信用；私募市场做欧洲平行/直接贷款、私募债与航空融资，在全球设有 18 个办公室。",
        "notable_en": "30+ years investing in high yield; in private markets it lends to mid-market companies alongside banks (\"parallel lending\"). Publishes a weekly market comment, a monthly EM report and a monthly corporate credit snapshot.",
        "notable_zh": "投资高收益债 30 余年；私募业务与银行并肩向中型企业放贷（「平行贷款」）。定期发布每周市场评论、新兴市场月报和企业信用月度快照。",
    },
    "fairtree": {
        "founded": "2006", "aum": "~£9.0B (R195.7B)", "hq": "Cape Town (Bellville), South Africa",
        "type_en": "Asset Manager / Hedge Funds", "type_zh": "资产管理 / 对冲基金",
        "desc_zh": "南非独立资产管理公司，2006 年由 Andre Malan 与 Kobus Nel 创立，总部位于开普敦 Bellville，管理规模约 £9.0B（约 1957 亿兰特）。以基本面、估值驱动的主动管理见长，覆盖南非与全球股票、固定收益、多资产、对冲基金及私募市场。",
        "notable_en": "Named South African Manager of the Year at the 2024 Raging Bull Awards; its FR Income Plus Fund passed R20B in assets. Publishes quarterly fund commentaries plus Macro Pulse and Equity Explorer video series.",
        "notable_zh": "2024 年 Raging Bull 颁奖获评南非年度最佳基金管理人；旗下 FR Income Plus Fund 规模突破 200 亿兰特。定期发布各基金季度评论，以及 Macro Pulse、Equity Explorer 视频系列。",
    },
    "ariel-investments": {
        "founded": "1983", "aum": "~$15.7B", "hq": "Chicago, USA",
        "type_en": "Asset Manager", "type_zh": "资产管理",
        "desc_zh": "美国价值型股票资产管理公司，1983 年由 John W. Rogers Jr. 在芝加哥创立，是美国首家非裔美国人所有的资产管理公司，管理规模约 $15.7B。以\"耐心投资\"为核心理念，长期、集中持有被低估的中小盘股票，旗舰产品 Ariel Fund 专注小盘价值股，亦有国际与全球价值策略。",
        "notable_en": "Led by co-CEOs John W. Rogers Jr. and Mellody Hobson; its tortoise mascot embodies the 'slow and steady wins the race' philosophy. Publishes The Patient Investor quarterly letters and Company Spotlight deep dives on individual holdings.",
        "notable_zh": "由联席 CEO John W. Rogers Jr. 与 Mellody Hobson 掌舵，以乌龟为标志，奉行\"慢而稳者胜\"。定期发布 The Patient Investor 季度信及 Company Spotlight 个股深度分析。",
    },
    "fiera-capital": {
        "founded": "2003", "aum": "~C$151B", "hq": "Montreal, Canada",
        "type_en": "Asset Manager (Independent, Public & Private Markets)", "type_zh": "资产管理（独立，公开与私募市场）",
        "desc_zh": "总部位于蒙特利尔的独立资产管理公司，2003 年由 Jean-Guy Desjardins 创立，管理资产约 C$151B（截至 2026-09-30）。业务横跨公开市场（加拿大及全球股票、固定收益、多资产）与私募市场（房地产、基础设施、农业、私募信贷），服务机构、中介与私人财富客户。",
        "notable_en": "Its Global Asset Allocation team publishes a monthly market update and a quarterly Investment Outlook & Portfolio Strategy; the private-markets teams publish research on Canadian real estate, mid-market infrastructure debt and forestry, often as full papers behind a short web lead.",
        "notable_zh": "全球资产配置团队每月发布市场更新、每季度发布《投资展望与组合策略》；私募市场团队发表加拿大房地产、中型基础设施债与林业方面的研究，多为网页导语加完整 PDF 报告。",
    },
    "doubleline": {
        "founded": "2009", "aum": "~$94B", "hq": "Tampa, USA",
        "type_en": "Asset Manager (Fixed Income Specialist)", "type_zh": "资产管理（固定收益专长）",
        "desc_zh": "2009 年 12 月由 Jeffrey Gundlach 创立的债券型资产管理公司，总部位于佛罗里达州坦帕，管理资产约 $94B（截至 2026-06-30）。以抵押贷款支持证券（机构与非机构 MBS）起家，覆盖主动固定收益、信用、新兴市场债，并有基于 Shiller CAPE 的股票策略。",
        "notable_en": "Founder Jeffrey Gundlach, dubbed the 'Bond King', is known for his macro webcasts; the firm publishes the weekly 'Between the Lines' macro blog and the 'DLine Minutes' market-recap podcast.",
        "notable_zh": "创始人 Jeffrey Gundlach 被称为“新债王”，以宏观网络直播著称；公司每周发布宏观博客《Between the Lines》和市场回顾播客《DLine Minutes》。",
    },
    "crescat-capital": {
        "founded": "1999", "aum": "~$550M", "hq": "Denver, USA",
        "type_en": "Hedge Fund (Global Macro)", "type_zh": "对冲基金（全球宏观）",
        "desc_zh": "总部位于科罗拉多州丹佛的全球宏观资产管理公司，由 Kevin C. Smith 创立，业绩记录始于 1999 年，三大策略管理资产约 $550M。以集中、逆向的宏观押注著称：做多贵金属矿业股、做空估值过高的美股，兼做信用与股票多空。",
        "notable_en": "Its long, chart-heavy research letters argue contrarian macro theses, such as buying gold miners while shorting an AI-driven S&P 500 valuation bubble; the long/short hedge fund dates from early 2000.",
        "notable_zh": "长篇、图表密集的研究信以逆向宏观论点著称，例如做多金矿股、同时做空由 AI 推动的标普 500 估值泡沫；多空对冲基金始于 2000 年初。",
    },
    "polen-capital": {
        "founded": "1979", "aum": "~$30B", "hq": "Boca Raton, Florida",
        "type_en": "Asset Manager (Growth Equity / Credit)", "type_zh": "资产管理（成长股 / 信用）",
        "desc_zh": "1979 年由 David Polen 创立、总部位于佛罗里达州博卡拉顿的员工持股资产管理公司，管理规模约 $30B。以集中持股的优质成长股投资（Focus Growth）起家，现为多团队平台：Quality Growth、多基金经理的 5Perspectives Growth，以及高收益债 / 杠杆贷款为主的 Leveraged Credit。",
        "notable_en": "Built its name on the concentrated Focus Growth large-cap quality-growth strategy; now four autonomous investment franchises with offices in Boca Raton, Chicago, Boston and London, publishing quarterly strategy commentaries and thematic research on AI and leveraged credit.",
        "notable_zh": "以集中持股的 Focus Growth 大盘优质成长策略成名；现有四个独立投资团队，办公室分布在博卡拉顿、芝加哥、波士顿和伦敦，定期发布各策略季度评述，以及 AI 主题与杠杆信用研究。",
    },
    "oakmark": {
        "founded": "1976", "aum": "~$107B", "hq": "Chicago, USA",
        "type_en": "Asset Manager (Value Equity)", "type_zh": "资产管理（价值投资）",
        "desc_zh": "芝加哥价值投资机构 Harris Associates（Oakmark 基金顾问），1976 年由 Irving Harris 家族办公室分拆成立，现属 Natixis IM，管理规模约 1070 亿美元。坚持自下而上的内在价值选股：以明显低于内在价值的价格买入优质企业并长期持有，覆盖美国、全球、国际股票及固定收益。",
        "notable_en": "Bill Nygren, manager of the Oakmark Fund and Oakmark Select, is one of the best-known U.S. value investors; the firm's quarterly fund letters and annual shareholder Q&A lay out its contrarian value calls in detail.",
        "notable_zh": "Oakmark Fund 与 Oakmark Select 基金经理 Bill Nygren 是美国最知名的价值投资者之一；每季度的基金信和年度股东问答详细阐述其逆向价值判断。",
    },
    "eagle-capital": {
        "founded": "1988", "aum": "~$36.5B", "hq": "New York, USA",
        "type_en": "Asset Manager (Long-only Value Equity)", "type_zh": "资产管理（长线价值股票）",
        "desc_zh": "纽约长线价值投资机构，1988 年由曾为 Duke Endowment 管理投资的 Ravenel Curry 创立，100% 员工持有的独立合伙企业，总资产约 365 亿美元。集中持有美国大盘股，以五到十年的视角投资，投资理念建立在持有期限、价值导向与高信念三大支柱上。",
        "notable_en": "Run by Ravenel Curry and his son Boykin Curry; the firm's quarterly investor letters are long single-theme essays (AI capex, passive investing, private equity's capital cycle) explaining how it holds a concentrated portfolio through fast change.",
        "notable_zh": "由 Ravenel Curry 与其子 Boykin Curry 共同掌舵；季度投资者信件每期围绕一个主题长文（AI 资本开支、被动投资、私募股权资本周期等），阐述如何在快速变化中长期持有集中组合。",
    },
    "partners-capital": {
        "founded": "2001", "aum": "~$77B", "hq": "London, United Kingdom",
        "type_en": "Outsourced Investment Office / OCIO", "type_zh": "外包投资办公室 / OCIO",
        "desc_zh": "2001 年由 Stan Miranda 与 Paul Dimitruk 在伦敦创立的全球外包投资办公室（OCIO），管理资产约 $77B。为大学捐赠基金、基金会、家族与资深投资人担任全权委托的首席投资官，跨公开市场、对冲基金、私募股权、风险投资、房地产与基础设施构建定制化多资产组合。",
        "notable_en": "Runs endowment-style portfolios for foundations and families through a global manager network; publishes the \"Inflections\" macro notes and annual \"Insights\" asset-class outlooks.",
        "notable_zh": "以捐赠基金模式为基金会与家族管理组合，依托全球外部管理人网络；定期发布「Inflections」宏观短评与年度「Insights」各资产类别展望。",
    },
    "gcm-grosvenor": {
        "founded": "1971", "aum": "~$98B", "hq": "Chicago, USA",
        "type_en": "Alternative Asset Manager (Multi-Manager / Private Markets)", "type_zh": "另类资产管理（多管理人 / 私募市场）",
        "desc_zh": "总部位于芝加哥的另类资产管理公司（纳斯达克：GCMG），1971 年由 Richard Elden 创立，是最早的多管理人对冲基金投资机构之一，管理规模约 $98B。为机构与个人投资者构建定制化及混合型组合，覆盖私募股权、基础设施、房地产、信贷与绝对收益，共同投资与二级市场业务规模较大。",
        "notable_en": "Pioneered the multi-manager hedge fund portfolio in 1971 and has invested in private markets for clients since 1999; runs one of the longest-standing emerging and diverse manager programs, and publishes \"Investment Perspectives\" research on continuation vehicles, co-investments and real estate platforms.",
        "notable_zh": "1971 年开创多管理人对冲基金组合，1999 年起为客户投资私募市场；运营历史最长的新兴及多元化管理人计划之一，「Investment Perspectives」研究系列聚焦接续基金、共同投资与房地产平台化等主题。",
    },
    "sculptor-capital": {
        "founded": "1994", "aum": "~$38B", "hq": "New York, USA",
        "type_en": "Alternative Asset Manager (Multi-Strategy HF / Credit / Real Estate)", "type_zh": "另类资产管理（多策略对冲基金 / 信贷 / 房地产）",
        "desc_zh": "纽约另类资产管理机构，1994 年由 Daniel Och 以 Och-Ziff 之名创立，2019 年更名 Sculptor，2023 年 11 月被 Rithm Capital 收购；管理规模约 $38B（2025 年底）。业务涵盖多策略对冲基金、机会型信贷与资产支持融资（ABF）、CLO、可转债与并购套利以及房地产。",
        "notable_en": "One of the original large multi-strategy hedge funds (Och-Ziff, NYSE-listed 2007); its insights are long-form PM Q&As such as \"In Our View: Convertible Arbitrage Market Dynamics\" and \"What We See\" credit pieces on asset-based finance.",
        "notable_zh": "最早一批大型多策略对冲基金之一（Och-Ziff，2007 年在纽交所上市）；研究以投资主管长篇问答为主，如「In Our View」可转债套利系列与「What We See」资产支持融资/信贷专题。",
    },
}

_STRATEGY_LABELS: dict[str, str] = {
    "macro": "Macro", "quant": "Quant/CTA", "fixed_income": "Fixed Income",
    "multi_asset": "Multi-Asset", "equity": "Equity",
    "emerging_markets": "Emerging Markets", "esg_climate": "ESG/Climate",
    "private_equity": "Private Equity", "venture_capital": "VC",
    "private_credit": "Private Credit", "event_driven": "Event Driven",
    "real_assets": "Real Assets",
}

# ── Country flags (inline SVG, rendered next to each fund's badge) ──
# Self-contained SVGs: no <defs>/id references, so the same flag can be inlined
# many times without DOM id collisions. Country is derived from the profile HQ
# string (which may list two HQs separated by "/", e.g. dual-HQ managers).
_FLAG_SVGS: dict[str, str] = {
    "US": ('<svg class="flag" viewBox="0 0 39 26" role="img" aria-label="United States">'
           '<rect width="39" height="26" fill="#b22234"/>'
           '<g fill="#fff"><rect y="2" width="39" height="2"/><rect y="6" width="39" height="2"/>'
           '<rect y="10" width="39" height="2"/><rect y="14" width="39" height="2"/>'
           '<rect y="18" width="39" height="2"/><rect y="22" width="39" height="2"/></g>'
           '<rect width="16" height="14" fill="#3c3b6e"/></svg>'),
    "GB": ('<svg class="flag" viewBox="0 0 60 30" role="img" aria-label="United Kingdom">'
           '<rect width="60" height="30" fill="#012169"/>'
           '<path d="M0,0 60,30 M60,0 0,30" stroke="#fff" stroke-width="6"/>'
           '<path d="M0,0 60,30 M60,0 0,30" stroke="#c8102e" stroke-width="3.5"/>'
           '<path d="M30,0 V30 M0,15 H60" stroke="#fff" stroke-width="10"/>'
           '<path d="M30,0 V30 M0,15 H60" stroke="#c8102e" stroke-width="6"/></svg>'),
    "FR": ('<svg class="flag" viewBox="0 0 3 2" role="img" aria-label="France">'
           '<rect width="3" height="2" fill="#fff"/><rect width="1" height="2" fill="#002395"/>'
           '<rect x="2" width="1" height="2" fill="#ed2939"/></svg>'),
    "NL": ('<svg class="flag" viewBox="0 0 9 6" role="img" aria-label="Netherlands">'
           '<rect width="9" height="6" fill="#fff"/><rect width="9" height="2" fill="#ae1c28"/>'
           '<rect y="4" width="9" height="2" fill="#21468b"/></svg>'),
}

_US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}

# Non-US country keywords → ISO code. Order matters (most specific first).
_HQ_COUNTRY_KEYWORDS = [
    ("netherlands", "NL"), ("france", "FR"),
    ("united kingdom", "GB"), ("uk", "GB"), ("scotland", "GB"), ("england", "GB"),
    ("canada", "CA"), ("germany", "DE"), ("switzerland", "CH"),
    ("japan", "JP"), ("hong kong", "HK"), ("singapore", "SG"), ("australia", "AU"),
]


def _hq_to_flags(hq: str) -> list[str]:
    """Map an HQ string to a list of ISO country codes that have a flag SVG.

    Handles dual-HQ managers (parts split on '/'). US is inferred from a
    trailing 2-letter state code or a 'USA'/'United States' token. Unknown
    countries return no flag rather than a wrong one (safe for future funds)."""
    codes: list[str] = []
    for part in hq.split("/"):
        p = part.strip()
        code = None
        pl = p.lower()
        for kw, c in _HQ_COUNTRY_KEYWORDS:
            if kw in pl:
                code = c
                break
        if code is None:
            last = p.split(",")[-1].strip().upper().rstrip(".")
            if last in {"USA", "US", "UNITED STATES"} or last in _US_STATES:
                code = "US"
        if code and code not in codes:
            codes.append(code)
    return [c for c in codes if c in _FLAG_SVGS]


def _build_sources_view(sources: dict[str, dict]) -> str:
    """Generate fund profile cards for the Sources tab."""
    cards = []
    for sid, src in sources.items():
        profile = _FUND_PROFILES.get(sid, {})
        color = BADGE_COLORS.get(sid, "#8b949e")
        name = html.escape(src.get("name", sid))
        short = html.escape(src.get("short_name", sid))
        url = html.escape(src.get("url", "#"))
        hostname = html.escape(src.get("expected_hostname", src.get("url", "#")))
        desc_en = html.escape(src.get("description", ""))
        desc_zh = html.escape(profile.get("desc_zh", ""))

        # Escaped like every other field: the monthly refresh writes these
        # from web pages, and an `<img onerror>` here ran on the page (P4).
        founded = html.escape(str(profile.get("founded", "—")))
        aum = html.escape(str(profile.get("aum", "—")))
        hq_raw = str(profile.get("hq", "—"))
        hq = html.escape(hq_raw)
        type_en = html.escape(profile.get("type_en", ""))
        type_zh = html.escape(profile.get("type_zh", ""))
        notable_en = html.escape(profile.get("notable_en", ""))
        notable_zh = html.escape(profile.get("notable_zh", ""))

        tags = "".join(
            f'<span class="sc-tag">{html.escape(_STRATEGY_LABELS.get(t, t))}</span>'
            for t in src.get("strategy_tags", [])
        )
        flag_svgs = "".join(_FLAG_SVGS[c] for c in _hq_to_flags(hq_raw))
        flags_html = (
            f'<span class="sc-flags" title="{hq}">{flag_svgs}</span>'
            if flag_svgs else ""
        )
        badge_text = "#0b1220" if color in ("#7dd3fc", "#86efac") else "#fff"

        desc_block = f'<p class="sc-desc lang-en">{desc_en}</p>'
        if desc_zh:
            desc_block += f'<p class="sc-desc lang-zh" style="display:none">{desc_zh}</p>'

        cards.append(f"""      <div class="source-card" style="--sc-accent:{color}">
        <div class="sc-head">
          <div class="sc-title">
            {flags_html}<span class="badge" style="background:{color};color:{badge_text}">{short}</span>
            <span class="sc-name">{name}</span>
          </div>
          <span class="sc-founded"><span class="lang-en">Est. {founded}</span><span class="lang-zh" style="display:none">创立 {founded}</span></span>
        </div>
        <div class="sc-stats">
          <span class="sc-stat"><strong>{aum}</strong> AUM</span>
          <span class="sc-stat">{hq}</span>
          <span class="sc-stat lang-en">{type_en}</span><span class="sc-stat lang-zh" style="display:none">{type_zh}</span>
        </div>
        <div class="sc-tags">{tags}</div>
        {desc_block}
        <div class="sc-notable lang-en">{notable_en}</div>
        <div class="sc-notable lang-zh" style="display:none">{notable_zh}</div>
        <div class="sc-footer"><a class="sc-link" href="{url}" target="_blank" rel="noopener">{hostname} →</a></div>
      </div>""")
    return "\n".join(cards)


def load_articles() -> list[dict]:
    """Load articles from JSONL file."""
    articles: list[dict] = []
    if not DATA_FILE.exists():
        return articles
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    articles.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return articles


def _load_sources() -> dict[str, dict]:
    """Load source config keyed by source id."""
    if not SOURCES_FILE.exists():
        return {}
    with open(SOURCES_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {s["id"]: s for s in data.get("sources", [])}


def _esc(text: str) -> str:
    """HTML-escape user content."""
    return html.escape(str(text)) if text else ""


def _display_date(a: dict) -> str:
    """Date as it should be shown to a reader.

    Month-granularity dates are normalised upstream to the month's LAST day
    (fetch_articles.parse_date) so staleness checks don't fire ~30 days early.
    Rendering that verbatim dates an article into the future — on 2026-08-10 the
    page led with "2026-08-31". Prefer the original label when it has no day.
    """
    raw = (a.get("date_raw") or "").strip()
    # scripts/refine_dates.py found the day on the article page or in its URL;
    # "listing": the listing's own datetime attribute gave it (Wellington),
    # restored after refine_dates had overwritten it (2026-10-10).
    if a.get("date_basis") in ("page", "url", "listing"):
        return a.get("date") or ""
    if _MONTH_ONLY_RAW.match(raw):
        return raw
    # A year-only label is stored as YYYY-01-01 (it sorts at the end of that
    # year); showing "2026-01-01" named a day nobody published on (de-shaw).
    if _YEAR_ONLY_RAW.match(raw):
        return raw
    return a.get("date") or ""


def _effective_date(a: dict, today: str) -> str:
    """The date the page should order and count an article by.

    parse_date resolves a month-granularity label ("September 2026") to the
    month's LAST day so staleness checks do not fire ~30 days early. Ordering
    on that value parks such a piece above every genuinely newer article until
    the month ends -- 22 stored rows sat in the future on 2026-09-17 (audit
    B7). fetched_at, the moment we first saw the row, is a much better estimate
    for those, and nothing can be newer than today, so: the earliest of the
    three.
    """
    date = _stored_day(a)
    if not date:
        return ""
    candidates = [date, today]
    # The BJT day, as the header's "added this week" and the stage-5 recount
    # read it: a UTC stamp sliced as text named the previous day, the two
    # counts disagreed and the pre-check held the page back (pre-merge review).
    fetched = _fetched_day(a)
    if fetched:
        candidates.append(fetched)
    return min(candidates)


def _fetched_day(a: dict) -> str:
    """BJT date the row was first collected, "" when unknown."""
    raw = a.get("fetched_at") or ""
    try:
        stamp = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return ""
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=BJT)).astimezone(BJT).strftime("%Y-%m-%d")


def _stored_day(a: dict) -> str:
    """The stored date as YYYY-MM-DD, "" when it is not one.

    Read the way the stage-5 recount reads it (date.fromisoformat(date[:10])):
    compared as raw text, "n/a" or "October 2026" sorted after every real day,
    "2026-10-10T23:00" was not <= "2026-10-10", and the two counts of
    "published this week" disagreed -- the pre-check then held the page back.
    A non-string date crashed the render (full re-review, 2026-10-10)."""
    raw = a.get("date")
    if not isinstance(raw, str):
        return ""
    day = raw.strip()[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return ""
    return day


def _dateable(a: dict, today: str) -> bool:
    """Whether we can say when this article appeared at all.

    A stored date in the future with no fetched_at is a label we cannot place:
    counting it as new, or letting it set "data through", claims knowledge we
    do not have. Ordering still shows it (capped at today); the counts skip it.
    """
    day = _stored_day(a)
    return bool(day) and (day <= today or bool(_fetched_day(a)))


def _slugify_theme(theme: str) -> str:
    """Convert a theme label into a stable DOM-safe slug."""
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in theme)
    return "-".join(part for part in slug.split("-") if part)


# ── Tags view (replaced the Themes view on 2026-10-08) ──
# Every article carries 1-11 tags from taxonomy.py (scripts/tag_articles.py,
# run nightly as Stage 3b). The view filters by intersection: each tag's count
# says how many articles would remain if it were added (docs/tag-taxonomy.md,
# question 5). Colours per group, as on the approved mockup.
TAG_GROUP_COLORS = {"article_type": "#fcd34d", "regions": "#86efac", "assets": "#7dd3fc",
                    "topics": "#f9a8d4", "methods": "#c4b5fd"}
ALT_STRATEGY_TAGS = ("macro_trend", "long_short", "event_rv", "multistrat_arp")
TAGS_VIEW_INITIAL = 50


def _tag_chips(a: dict) -> str:
    """Clickable chips for an article's tags, type first; unknown ids are skipped."""
    chips = []
    for t in a.get("tags") or []:
        group = taxonomy.ALL_TAGS.get(t)
        if group is None:
            continue
        en, zh, _ = taxonomy.GROUPS[group][2][t]
        chips.append(f'<button type="button" class="tv-chip{" tv-type" if group == "article_type" else ""}" '
                     f'data-tag="{t}" style="--gc:{TAG_GROUP_COLORS[group]}">'
                     f'<span class="lang-en">{_esc(en)}</span><span class="lang-zh" style="display:none">{_esc(zh)}</span></button>')
    return f'<div class="tv-chips">{"".join(chips)}</div>' if chips else ""


def _listing_teaser(a: dict) -> str:
    """The listing's own blurb, for a row the model never summarised.

    ARK's pages refuse this server (known_block since 2026-10-13) while its
    feed still carries a paragraph per post, so those rows were a bare
    headline. Shown untranslated as the publisher's words, to decide whether
    to open the original; never sent to the model, which declines publisher
    blurbs anyway (user, 2026-10-30). WordPress feeds end the blurb with
    "The post <title> appeared first on <site>."; that line is dropped.
    """
    text = _WP_FEED_FOOTER.sub("", (a.get("summary") or "").strip())
    if not text:
        return ""
    return ('<p class="listing-teaser"><span class="teaser-label">'
            '<span class="lang-en">Publisher blurb</span>'
            '<span class="lang-zh" style="display:none">出版方简介</span></span> '
            f'{_esc(text)}</p>')


_WP_FEED_FOOTER = re.compile(r"\s*The post .+ appeared first on .+$", re.DOTALL)


def _taxonomy_payload() -> dict:
    """Group and tag names for the rail, in taxonomy order."""
    return {"groups": [{"key": g, "en": en, "zh": zh, "color": TAG_GROUP_COLORS[g],
                        "tags": [{"id": t, "en": te, "zh": tz, "alt": t in ALT_STRATEGY_TAGS}
                                 for t, (te, tz, _) in tags.items()]}
                       for g, (en, zh, tags) in taxonomy.GROUPS.items()]}


TAGS_VIEW_CSS = """
/* ── Tags view ── */
.tv-layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); gap: 18px; align-items: start; }
aside.tv-railbox { position: sticky; top: 12px; max-height: calc(100vh - 24px); overflow: auto; }
#tv-rail { padding: 4px 12px 10px; }
.tv-grp { border-bottom: 1px solid rgba(38,50,71,.72); padding-block: 4px; }
.tv-grp:last-child { border-bottom: 0; }
.tv-grp summary { list-style: none; cursor: pointer; display: flex; align-items: center; gap: 8px; padding: 8px 2px; font-weight: 600; font-size: .86rem; }
.tv-grp summary::-webkit-details-marker { display: none; }
.tv-grp summary .dot { width: 8px; height: 8px; border-radius: 999px; background: var(--gc); }
.tv-grp summary .car { margin-left: auto; color: var(--text-muted); transition: transform .15s; }
.tv-grp[open] summary .car { transform: rotate(90deg); }
.tv-sub { font-size: .7rem; color: var(--text-muted); letter-spacing: .05em; text-transform: uppercase; margin: 6px 4px 2px; }
.tv-tag { display: flex; align-items: center; gap: 8px; width: 100%; text-align: left; font: inherit; font-size: .82rem; background: none; border: 1px solid transparent; border-radius: 999px; padding: 4px 10px; color: var(--text); cursor: pointer; margin-block: 1px; }
.tv-tag:hover { background: var(--surface2); }
.tv-tag:focus-visible { outline: 2px solid var(--accent); }
.tv-tag .n { margin-left: auto; font-size: .72rem; color: var(--text-muted); font-variant-numeric: tabular-nums; }
.tv-tag.on { border-color: var(--accent); background: rgba(125,211,252,.1); }
.tv-tag.on .n { color: var(--accent); }
.tv-tag.zero { opacity: .35; }
.tv-top { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding: 12px 16px 4px; }
.tv-search { flex: 1 1 280px; position: relative; }
.tv-search input { width: 100%; font: inherit; font-size: .86rem; padding: 8px 14px 8px 34px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface2); color: var(--text); }
.tv-search input::placeholder { color: var(--text-muted); }
.tv-search input:focus { outline: none; border-color: var(--accent); box-shadow: 0 0 8px rgba(125,211,252,.15); }
.tv-search svg { position: absolute; left: 12px; top: 50%; transform: translateY(-50%); width: 15px; height: 15px; stroke: var(--text-muted); fill: none; }
.tv-bar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-height: 30px; padding: 4px 16px 8px; }
.tv-count { font-size: .8rem; color: var(--text-muted); }
.tv-count b { color: var(--text); font-size: .95rem; font-variant-numeric: tabular-nums; }
.tv-pill { display: inline-flex; align-items: center; gap: 6px; font: inherit; font-size: .75rem; padding: 4px 8px 4px 11px; border-radius: 999px; border: 1px solid var(--accent); background: rgba(125,211,252,.1); color: var(--text); cursor: pointer; }
.tv-pill .x { color: var(--text-muted); font-size: .9rem; line-height: 1; }
.tv-clear { font: inherit; font-size: .75rem; background: none; border: 0; color: var(--accent); cursor: pointer; }
.tv-and { font-size: .72rem; color: var(--text-muted); }
#tv-list { padding: 0 16px 6px; }
#tv-list .pool-article { border-bottom: 1px solid rgba(38,50,71,.72); padding: 11px 0; }
.tv-empty { padding: 40px 0; color: var(--text-muted); text-align: center; font-size: .86rem; }
.tv-more-wrap { text-align: center; padding: 6px 0 14px; }
.tv-chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 7px 0 2px 0; }
.tv-chip { font: inherit; font-size: .72rem; padding: 3px 10px 3px 8px; border-radius: 999px; background: var(--pill); color: var(--text-muted); border: 1px solid var(--border); cursor: pointer; display: inline-flex; align-items: center; gap: 6px; }
.tv-chip::before { content: ""; width: 6px; height: 6px; border-radius: 999px; background: var(--gc); }
.tv-chip.tv-type { color: var(--gc); border-color: rgba(252,211,77,.4); }
.tv-chip:hover, .tv-chip.on { color: var(--text); border-color: var(--accent); background: rgba(125,211,252,.1); }
.tv-ft { display: none; }
@media (max-width: 860px) {
  .tv-layout { grid-template-columns: minmax(0, 1fr); }
  aside.tv-railbox { position: static; max-height: none; display: none; }
  aside.tv-railbox.show { display: block; }
  .tv-ft { display: inline-flex; font: inherit; font-size: .78rem; padding: 6px 12px; border: 1px solid var(--border); border-radius: 999px; background: var(--surface2); color: var(--text); cursor: pointer; }
}
"""

TAGS_VIEW_JS = r"""
/* ── Tags view ──
 * Articles stay single DOM nodes: the matching ones are moved from the pool
 * into #tv-list in date order (data-seq), the rest go back to the pool.
 * Counts: how many articles would remain if that tag were added. Older
 * articles count only while "Show older" is on, as everywhere else. */
const TAXO = (() => {
  const el = document.getElementById('taxonomy-data');
  try { return JSON.parse(el.textContent); } catch (e) { return {groups: []}; }
})();
const TAGINFO = {};
TAXO.groups.forEach(g => g.tags.forEach(t => { TAGINFO[t.id] = Object.assign({group: g.key, color: g.color}, t); }));
const tvSel = new Set();
let tvQ = '';
let tvLimit = TV_INITIAL;
const tvEsc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const tvName = id => { const t = TAGINFO[id]; return t ? (langZh ? t.zh : t.en) : id; };
function tvTags(a) {
  if (!a._tv) a._tv = new Set((a.dataset.tags || '').split(' ').filter(Boolean));
  return a._tv;
}
/* The island holds HTML-escaped text ("S&amp;P"); DOMParser decodes it
   without running scripts or loading images. */
const tvParser = new DOMParser();
const tvPlain = html => html ? tvParser.parseFromString(html, 'text/html').body.textContent : '';
function tvHay(a) {
  if (a._hay === undefined) {
    const names = [...tvTags(a)].map(id => TAGINFO[id] ? TAGINFO[id].zh + ' ' + TAGINFO[id].en : '').join(' ');
    /* Only what the article says: the row's own buttons and labels ("Open",
       "Analysis") matched every article (second stage-3 review R8).
       Summaries of recent articles live in the details island, not the DOM,
       until a row is opened; older articles ship without them. */
    const own = [...a.querySelectorAll('.badge, .date, .headline, .inline-takeaway')].map(e => e.textContent).join(' ');
    const d = (typeof ARTICLE_DETAILS === 'object' && ARTICLE_DETAILS[a.id]) || {};
    a._hay = [own, names, tvPlain(d.tk_en), tvPlain(d.tk_zh), tvPlain(d.bd_en), tvPlain(d.bd_zh)]
      .join(' ').toLowerCase();
  }
  return a._hay;
}
function tvRender() {
  const pool = document.getElementById('article-pool');
  const list = document.getElementById('tv-list');
  if (!pool || !list) return;
  const hideOlder = document.body.classList.contains('hide-older');
  const words = tvQ ? tvQ.split(/\s+/) : [];
  const base = [...document.querySelectorAll('article.pool-article')].filter(a =>
    !(hideOlder && a.dataset.age === 'older') && words.every(w => tvHay(a).includes(w)));
  const shown = base.filter(a => [...tvSel].every(t => tvTags(a).has(t)))
    .sort((x, y) => (parseInt(x.dataset.seq, 10) || 0) - (parseInt(y.dataset.seq, 10) || 0));
  const n = {};
  shown.forEach(a => tvTags(a).forEach(t => { n[t] = (n[t] || 0) + 1; }));
  document.getElementById('tv-rail').innerHTML = TAXO.groups.map((g, gi) => {
    const btn = t => {
      const c = tvSel.has(t.id) ? shown.length : (n[t.id] || 0);
      return '<button type="button" class="tv-tag' + (tvSel.has(t.id) ? ' on' : '') + (c === 0 && !tvSel.has(t.id) ? ' zero' : '') +
        '" data-tvtag="' + t.id + '" aria-pressed="' + tvSel.has(t.id) + '">' + tvEsc(langZh ? t.zh : t.en) + '<span class="n">' + c + '</span></button>';
    };
    const main = g.tags.filter(t => !t.alt).map(btn).join('');
    const alt = g.tags.filter(t => t.alt);
    const open = document.querySelector('.tv-grp[data-g="' + g.key + '"]');
    const isOpen = open ? open.open : gi < 4;
    return '<details class="tv-grp" data-g="' + g.key + '" style="--gc:' + g.color + '"' + (isOpen ? ' open' : '') + '><summary><span class="dot"></span>' +
      tvEsc(langZh ? g.zh : g.en) + '<span class="car">&rsaquo;</span></summary>' + main +
      (alt.length ? '<div class="tv-sub">' + (langZh ? '另类策略' : 'Alternative strategies') + '</div>' + alt.map(btn).join('') : '') + '</details>';
  }).join('');
  document.getElementById('tv-count').innerHTML = langZh ? ('共 <b>' + shown.length + '</b> 篇') : ('<b>' + shown.length + '</b> articles');
  document.getElementById('tv-active').innerHTML = tvSel.size ? [...tvSel].map((t, i) =>
    (i ? '<span class="tv-and">' + (langZh ? '且' : 'and') + '</span>' : '') +
    '<button type="button" class="tv-pill" data-tvtag="' + t + '">' + tvEsc(tvName(t)) + '<span class="x">&times;</span></button>').join('') +
    '<button type="button" class="tv-clear" id="tv-clear">' + (langZh ? '全部清除' : 'Clear all') + '</button>' : '';
  const keep = new Set(shown.slice(0, tvLimit));
  [...list.querySelectorAll('article.pool-article')].forEach(a => { if (!keep.has(a)) pool.appendChild(a); });
  shown.slice(0, tvLimit).forEach(a => { a.style.display = ''; a.classList.remove('timeline-extra'); list.appendChild(a); });
  document.querySelectorAll('.tv-chip').forEach(c => c.classList.toggle('on', tvSel.has(c.dataset.tag)));
  const empty = document.getElementById('tv-empty');
  empty.style.display = shown.length ? 'none' : '';
  empty.textContent = langZh ? '没有同时符合这些条件的文章。试着取消一个标签。' : 'No article matches all of these. Try removing a tag.';
  const more = document.getElementById('tv-more');
  more.style.display = shown.length > tvLimit ? '' : 'none';
  more.textContent = (langZh ? '显示更多（还有 ' : 'Show more (') + (shown.length - tvLimit) + (langZh ? ' 篇）' : ' remaining)');
  bindRowToggles();
}
function tvToggle(id) {
  if (tvSel.has(id)) tvSel.delete(id); else tvSel.add(id);
  tvLimit = TV_INITIAL;
  tvRender();
}
document.addEventListener('click', e => {
  const r = e.target.closest('[data-tvtag]');
  if (r) { tvToggle(r.dataset.tvtag); return; }
  const chip = e.target.closest('.tv-chip');
  if (chip) {
    const active = document.querySelector('.view-btn.active');
    if (!active || active.dataset.view !== 'tags') { tvSel.clear(); tvSel.add(chip.dataset.tag); tvLimit = TV_INITIAL; switchView('tags'); window.scrollTo(0, 0); }
    else tvToggle(chip.dataset.tag);
    return;
  }
  if (e.target.closest('#tv-clear')) { tvSel.clear(); tvLimit = TV_INITIAL; tvRender(); }
  if (e.target.closest('#tv-more')) { tvLimit += TV_INITIAL; tvRender(); }
  if (e.target.closest('#tv-ft')) document.getElementById('tv-railbox').classList.toggle('show');
});
document.getElementById('tv-q').addEventListener('input', e => { tvQ = e.target.value.trim().toLowerCase(); tvLimit = TV_INITIAL; tvRender(); });
"""


def _article_card(a: dict, show_takeaway: bool = False, *, url_reused: bool = False,
                  dated_title: bool = False, topic_page: bool = False) -> tuple[str, dict | None]:
    """Render a single article as a timeline row.

    Returns (html, details_payload). For summarized articles the <details>
    element is emitted as a shell (summary only); the analysis body is moved
    into details_payload so the caller can inject it into a single JSON data
    island and hydrate lazily on first open. This trims ~50% of HTML size and
    cuts initial DOM construction cost from ~6000 to ~3000 nodes.

    url_reused: a newer row has the same url (a weekly page the fund
    overwrites), so this link now opens the latest issue. dated_title: other
    rows of this source carry the same title; the date joins the headline.
    topic_page: the source's undated rows are topic hubs (sources.json
    "undated_rows_are": "topic_pages"), which have no date of their own.
    """
    sid = a.get("source_id", "unknown")
    color = BADGE_COLORS.get(sid, "#8b949e")
    title = _esc(a.get("title", "Untitled"))
    url = _esc(a.get("url", "#"))
    date = _esc(a.get("date", "n/a"))
    source_name = _esc(a.get("source_name", sid))

    details_payload: dict | None = None
    if a.get("summarized"):
        takeaway_en = _esc(a.get("key_takeaway_en", ""))
        takeaway_zh = _esc(a.get("key_takeaway_zh", ""))
        summary_en = _esc(a.get("summary_en", ""))
        summary_zh = _esc(a.get("summary_zh", ""))
        toggle = '<button class="row-toggle" type="button">Open</button>'
        # Shell only — body injected by JS hydrateArticleDetails() on first open
        summary_html = (
            '<details class="summary-panel">'
            '<summary><span class="lang-en">Analysis</span>'
            '<span class="lang-zh" style="display:none">分析</span></summary>'
            '</details>'
        )
        details_payload = {
            "tk_en": takeaway_en, "tk_zh": takeaway_zh,
            "bd_en": summary_en, "bd_zh": summary_zh,
        }
        # Inline takeaway for cluster view
        inline_takeaway = ""
        if show_takeaway and takeaway_en:
            inline_takeaway = (
                f'<p class="inline-takeaway lang-en">{takeaway_en}</p>'
                f'<p class="inline-takeaway lang-zh" style="display:none">{takeaway_zh}</p>'
            )
    else:
        toggle = '<span class="index-chip">Index</span>'
        summary_html = _listing_teaser(a)
        inline_takeaway = ""

    # Month-granularity dates are normalised to the month's LAST day upstream
    # (fetch_articles.parse_date, so staleness checks don't fire ~30 days early).
    # Showing that verbatim puts "2026-08-31" at the top of the page on 08-10, so
    # prefer the original label when it carries no day.
    display_date = _display_date(a)
    if display_date:
        date_html = _esc(display_date)
    elif topic_page:
        # Bridgewater's undated rows are topic hubs listing 11-14 dated pieces;
        # the hub itself was never published on a day (stage-4 follow-up).
        date_html = ('<span class="lang-en">Topic page</span>'
                     '<span class="lang-zh" style="display:none">专题页</span>')
    else:
        # No date anywhere (Capital Group's pages carry none in the listing):
        # say so rather than leave a blank column.
        date_html = ('<span class="lang-en">Undated</span>'
                     '<span class="lang-zh" style="display:none">日期未知</span>')
    if dated_title and display_date:
        title = f"{title} · {_esc(display_date)}"

    # The publisher withdrew the original (research-affiliates unpublished 8
    # pieces; blue-owl refuses one). The body and summary stay -- they were
    # fetched when the page was live -- but the headline must not 404 without
    # warning. Stamped by scripts/content_audit.py --mark-gone, which checks
    # the page first.
    gone_marker = ('<span class="gone-note" title="The publisher removed the original page">'
                   '<span class="lang-en">original removed</span>'
                   '<span class="lang-zh" style="display:none">原文已下架</span></span>'
                   ) if a.get("url_status") == "gone" else ""
    reused_marker = ('<span class="gone-note url-reused" title="The fund publishes every issue at this '
                     'address; the link opens the latest one">'
                     '<span class="lang-en">link now shows the latest issue</span>'
                     '<span class="lang-zh" style="display:none">原文网址已更新为最新一期</span></span>'
                     ) if url_reused else ""

    html = f"""<div class="row-main">
    <span class="badge" style="background:{color}">{source_name}</span>
    <span class="date">{date_html}</span>
    <a class="headline" href="{url}" target="_blank" rel="noopener">{title}</a>
    {gone_marker}{reused_marker}
    <span class="row-spacer"></span>
    {toggle}
  </div>
  {_tag_chips(a)}
  {inline_takeaway if show_takeaway else ""}
  {summary_html}"""
    return html, details_payload


def shown_articles(articles: list[dict], source_ids: set[str]) -> list[dict]:
    """The rows the page shows, in their given order.

    The one rule the stage-5 checker shares with this file (it recounts every
    number on the page with code of its own, but must hide the same rows):
    - a source that has left sources.json (demoted/retired, e.g. pgim on
      2026-07) keeps its history in articles.jsonl but is not shown; showing
      it made the page render 40 funds while the header counted 39;
    - a body already shown under the article that owns it: stage 3 labelled the
      row duplicate_body, and rendering it title-only would put the same
      document on the page twice (janus-henderson, 2026-09-17). Every other
      decline stays visible -- ark-invest's blocked pages are real articles
      with no body, and the user's call on 2026-09-15 was to keep them as
      title+link.
    An empty source_ids (no sources.json) filters nothing, as before.
    """
    return [a for a in articles
            if (not source_ids or a.get("source_id") in source_ids)
            and a.get("analysis_label") != "duplicate_body"]


def generate_html(articles: list[dict]) -> str:
    """Generate the full HTML dashboard string from a list of article dicts."""
    sources = _load_sources()
    now = datetime.now(BJT).strftime("%Y-%m-%d %H:%M BJT")

    # Sort by date descending
    today_str = datetime.now(BJT).strftime("%Y-%m-%d")
    sorted_articles = sorted(
        articles,
        key=lambda a: _effective_date(a, today_str) or "1970-01-01",
        reverse=True,
    )

    sorted_articles = shown_articles(sorted_articles, set(sources))

    # Stats
    total = len(sorted_articles)
    # "This week" is today and the six days before it. It was today minus 7
    # through today -- eight days -- until the stage-4 audit (2026-10-09).
    week_ago = (datetime.now(BJT) - timedelta(days=WEEK_DAYS - 1)).strftime("%Y-%m-%d")
    # Upper bound matters: month-granularity dates normalise to the month end,
    # so without it the current month's articles all counted as "new this week"
    # (46 shown vs 41 real, 2026-08-10 audit).
    def _is_new(a: dict) -> bool:
        """One definition, used by the header count and the cluster badges.

        They had two: the header capped at today and the badge did not, so a
        month-end date made the same article new in one place and not the
        other.
        """
        return _dateable(a, today_str) and week_ago <= _effective_date(a, today_str) <= today_str

    new_this_week = sum(1 for a in sorted_articles if _is_new(a))
    # Collected this week, whatever the publish date: a source caught up after
    # a few failed nights, a hand backfill, or a page a fund only now listed.
    # The header shows both (user's call, 2026-10-09): "100 added this week,
    # 74 of them published this week" -- the second is a subset of the first.
    added_this_week = sum(1 for a in sorted_articles if week_ago <= _fetched_day(a) <= today_str)
    production_source_count = len(sources)

    # The header used to carry only the render time, so a rebuild with no new
    # data claimed today's data. The data date is the newest article on the
    # page, capped at today: month-granularity dates normalise to the month
    # end, which is how "new this week" once counted 46 against 41 real.
    # A row whose stored date is in the future and that carries no fetched_at
    # cannot be dated at all: counting it would make the header claim data we
    # do not have. Everything else reports its effective date.
    data_through = max((_effective_date(a, today_str) for a in sorted_articles
                        if _dateable(a, today_str)), default="") or "n/a"

    # Recency split: articles older than RECENT_DAYS days are tagged data-age="older"
    # so CSS (body.hide-older …) can fold them by default. Empty/unparseable dates
    # default to "recent" (safer: visible, not silently hidden).
    older_cutoff = (datetime.now(BJT) - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d")
    def _age_of(a: dict) -> str:
        d = _effective_date(a, today_str)
        return "older" if d and d < older_cutoff else "recent"
    older_count = sum(1 for a in sorted_articles if _age_of(a) == "older")

    # ── Build the unified article pool (single source of truth) ──
    # Every article gets rendered EXACTLY ONCE here, carrying data-* attributes
    # so the view-switching JS can move the card into whichever view is active.
    # Note: if sorted_articles contains duplicate article ids (an upstream
    # pipeline dedup issue, not this function's concern), each dup renders as
    # its own <article> in the pool. At runtime document.querySelector('#a-...')
    # returns the first match; the second pool entry is orphaned (no view
    # container ever references it, so it stays hidden in the pool). This is
    # intentional graceful degradation, not a behavior this refactor introduces.
    pool_parts: list[str] = []
    older_parts: list[str] = []
    details_by_aid: dict[str, dict] = {}
    # 21 urls carry several issues (2026-10-09): only the newest row's link
    # still opens the issue it describes. sorted_articles is newest first.
    seen_urls: set[str] = set()
    title_counts = Counter((a.get("source_id"), a.get("title")) for a in sorted_articles)
    for seq, a in enumerate(sorted_articles):
        sid = a.get("source_id", "unknown")
        aid = a.get("id", "")
        url_key = a.get("url") or ""
        url_reused = bool(url_key) and url_key in seen_urls
        seen_urls.add(url_key)
        card_html, details_payload = _article_card(
            a, show_takeaway=True, url_reused=url_reused,
            dated_title=title_counts[(a.get("source_id"), a.get("title"))] > 1,
            topic_page=sources.get(sid, {}).get("undated_rows_are") == "topic_pages")
        # Articles older than RECENT_DAYS are folded behind "Show older" by CSS;
        # their LLM analysis bodies are also excluded from the JSON island to
        # keep initial parse cost flat. Clicking Open on a revealed older article
        # shows a bilingual "see source above" notice (handled in JS hydrate).
        if details_payload is not None and _age_of(a) != "older":
            # Keyed by the raw id: the browser decodes the escaped id="" attribute,
            # and the JS looks this up by element.id.
            details_by_aid[f"a-{aid}"] = details_payload
        # data-seq = position in the global date-descending order. The timeline
        # view sorts by it because pool DOM order is scrambled after any
        # themes/funds hydration (returnArticlesToPool appends in document order).
        article_markup = (
            f'<article id="a-{_esc(aid)}" class="pool-article" '
            f'data-source-id="{_esc(sid)}" '
            f'data-date="{_esc(a.get("date", ""))}" '
            f'data-seq="{seq}" '
            f'data-age="{_age_of(a)}" '
            f'data-tags="{_esc(" ".join(t for t in (a.get("tags") or []) if t in taxonomy.ALL_TAGS))}">'
            f'{card_html}</article>'
        )
        # Older articles ship as strings in a JSON island rather than as DOM.
        # Hiding them with CSS still cost a full parse and node construction for
        # content nobody asked to see (409 of 1074 articles, ~17k nodes).
        if _age_of(a) == "older":
            older_parts.append(article_markup)
        else:
            pool_parts.append(article_markup)
    article_pool_html = "\n".join(pool_parts)

    older_island = ""
    if older_parts:
        older_json = json.dumps(older_parts, ensure_ascii=False).replace("</", "<\\/")
        older_island = (
            f'<script type="application/json" id="older-articles-data">'
            f'{older_json}</script>'
        )

    # JSON data island for lazy <details> hydration. Escape </ to <\/ so the
    # HTML parser does not prematurely close the script tag if any analysis
    # body happens to contain a literal '</script>'-like substring.
    details_json = json.dumps(details_by_aid, ensure_ascii=False).replace("</", "<\\/")
    details_island = (
        f'<script type="application/json" id="article-details-data">'
        f'{details_json}</script>'
    )

    # ── Tags view: group and tag names for the rail (counts are computed in JS) ──
    taxonomy_island = (
        '<script type="application/json" id="taxonomy-data">'
        + json.dumps(_taxonomy_payload(), ensure_ascii=False).replace("</", "<\\/")
        + '</script>'
    )
    tags_js = TAGS_VIEW_JS.replace("TV_INITIAL", str(TAGS_VIEW_INITIAL))

    # ── Timeline view: empty wrapper; articles injected by JS on view activation ──
    # Counts only what a click opens: older rows stay folded behind "Show
    # older" (the button said 1686 where 851 would open, stage-4 audit). The
    # script recounts on every view switch and older toggle.
    # Rendered whenever there could be more than one screen, hidden when the
    # recent rows fit on it: with 20 or fewer recent rows the button was not
    # rendered at all, and older rows shown later could never be opened.
    load_more_btn = ""
    remaining = max(total - older_count - INITIAL_VISIBLE, 0)
    if total > INITIAL_VISIBLE:
        hidden = "" if remaining else ' style="display:none"'
        load_more_btn = (
            f'<button class="btn-load-more" id="tl-more" type="button" onclick="showAll()"{hidden}>'
            f'<span class="lang-en">Load more ({remaining} remaining)</span>'
            f'<span class="lang-zh" style="display:none">加载更多（还有 {remaining} 篇）</span></button>'
        )
    timeline_html = (
        f'<div class="timeline-wrap" '
        f'data-total="{total}" '
        f'data-initial-visible="{INITIAL_VISIBLE}"></div>'
    )

    # ── Funds view ──
    source_order = list(sources.keys())
    fund_all: dict[str, list[dict]] = defaultdict(list)
    for a in sorted_articles:
        fund_all[a.get("source_id", "")].append(a)

    fund_view_parts = []
    for sid in source_order:
        src = sources.get(sid, {})
        color = BADGE_COLORS.get(sid, "#8b949e")
        name = _esc(src.get("name", sid))
        arts = fund_all.get(sid, [])
        analyzed = sum(1 for a in arts if a.get("summarized"))
        # _display_date, not the raw date: month-granularity dates are stored
        # as the month's LAST day so staleness checks don't fire early, and
        # rendering that verbatim dated three funds 19 days into the future.
        # `or "n/a"` covers date=null (23 rows carry the key with no value, so
        # .get's default never applied). Escaped: this and its sidebar twin
        # were the only article-derived interpolations left unescaped.
        latest = _esc(_display_date(arts[0]) or "n/a") if arts else "n/a"
        article_ids = " ".join(_esc(a.get("id", "")) for a in arts)
        fund_view_parts.append(
            f"""<section class="cluster fund-section" data-source-id="{_esc(sid)}" style="--fund-accent:{color}">
  <div class="cluster-head">
    <div>
      <h2><span class="badge" style="background:{color}">{name}</span> <span class="cluster-count">{len(arts)} articles · {analyzed} analyzed</span></h2>
      <div class="cluster-meta"><span class="lang-en">Latest: {latest}</span><span class="lang-zh" style="display:none">最新: {latest}</span></div>
    </div>
  </div>
  <div class="cluster-articles" data-article-ids="{article_ids}"></div>
</section>"""
        )
    funds_view_html = "\n".join(fund_view_parts)

    # ── Fund distribution bar chart (Funds view header) ──
    dist_entries = [(sid, len(fund_all.get(sid, []))) for sid in source_order]
    dist_entries = [(sid, n) for sid, n in dist_entries if n > 0]
    dist_entries.sort(key=lambda x: x[1], reverse=True)
    max_count = dist_entries[0][1] if dist_entries else 0
    total_count = sum(n for _, n in dist_entries)
    dist_rows = []
    for sid, count in dist_entries:
        src = sources.get(sid, {})
        color = BADGE_COLORS.get(sid, "#8b949e")
        name = _esc(src.get("name", sid))
        width_pct = (count / max_count) * 100 if max_count else 0
        dist_rows.append(
            f'<div class="fund-dist-row" data-source-id="{_esc(sid)}">'
            f'<span class="fund-dist-name" style="color:{color}">{name}</span>'
            f'<div class="fund-dist-track">'
            f'<div class="fund-dist-bar" style="width:{width_pct:.1f}%; background:{color}"></div>'
            f'</div>'
            f'<span class="fund-dist-count">{count}</span>'
            f'</div>'
        )
    fund_distribution_html = (
        f'<div class="fund-distribution">'
        f'<h2 class="fund-dist-title">'
        f'<span class="lang-en">Article distribution — {total_count} total across {len(dist_entries)} funds</span>'
        f'<span class="lang-zh" style="display:none">文章分布 — {len(dist_entries)} 个基金共 {total_count} 篇</span>'
        f'</h2>'
        f'<div class="fund-dist-rows">{"".join(dist_rows)}</div>'
        f'</div>'
    ) if dist_entries else ""

    # ── Sidebar fund cards (compact, for Themes/Timeline views) ──
    fund_cards = []
    for sid in source_order:
        src = sources.get(sid, {})
        color = BADGE_COLORS.get(sid, "#8b949e")
        name = _esc(src.get("name", sid))
        # The panel lists five, but the counts below describe the fund. Taking
        # them from the slice made every one of the 42 panels read "5 tracked"
        # -- man-group has 50 articles -- because the count was computed after
        # the step that discards the rest.
        all_arts = fund_all.get(sid, [])
        arts = all_arts[:5]
        latest_date = _esc(_display_date(arts[0]) or "n/a") if arts else "n/a"
        analyzed_count = sum(1 for a in all_arts if a.get("summarized"))
        art_list = "\n".join(
            f'<li><span class="mini-date">{_esc(_display_date(a) or "n/a")}</span>'
            f'<a href="{_esc(a.get("url", "#"))}" target="_blank" rel="noopener">{_esc(a.get("title", ""))}</a></li>'
            for a in arts
        )
        if not art_list:
            art_list = '<li class="muted">No articles yet</li>'
        fund_cards.append(
            f"""<section class="fund-panel" style="--fund-accent:{color}">
  <div class="fund-head">
    <h3>{name}</h3>
    <span class="fund-count">{len(all_arts)} tracked</span>
  </div>
  <div class="fund-meta">
    <span>Latest {latest_date}</span>
    <span>{analyzed_count} analyzed</span>
  </div>
  <ul class="fund-links">{art_list}</ul>
</section>"""
        )
    fund_grid_html = "\n".join(fund_cards)

    # ── Sources view ──
    sources_view_html = _build_sources_view(sources)

    fund_names_for_meta = ", ".join(
        sources[sid].get("name", sid) for sid in source_order if sid in sources
    )
    meta_description = _esc(f"Research aggregator: {fund_names_for_meta}.")

    older_toggle_btn = (
        f'<button id="btn-show-older" class="btn-toggle" onclick="toggleOlder()">'
        f'<span class="lang-en">Show older ({older_count})</span>'
        f'<span class="lang-zh" style="display:none">显示更旧 ({older_count})</span>'
        f'</button>'
    ) if older_count > 0 else ""

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hedge Fund Research Insights</title>
<meta name="description" content="{meta_description}">
<link rel="icon" href="/favicon.ico">
<style>
:root {{
  --bg: #0b1220; --surface: #111827; --surface2: #162033; --surface3: #0f1727;
  --border: #263247; --text: #dbe6f3; --text-muted: #8ea2bb;
  --accent: #7dd3fc; --accent2: #86efac; --accent3: #f9a8d4;
  --pill: #1e293b;
}}
*, *::before, *::after {{ box-sizing: border-box; }}
body {{
  margin: 0; padding: 0;
  background: var(--bg); color: var(--text);
  font-family: 'IBM Plex Sans', 'Segoe UI', Helvetica, Arial, sans-serif;
  line-height: 1.45;
}}
a {{ color: var(--accent); text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
.container {{ max-width: 1360px; margin: 0 auto; padding: 18px 22px 28px; }}

/* ── Header ── */
.header {{
  background:
    linear-gradient(135deg, rgba(125, 211, 252, 0.08), transparent 40%),
    linear-gradient(180deg, rgba(17, 24, 39, 0.98), rgba(11, 18, 32, 0.98));
  border-bottom: 1px solid var(--border);
  padding: 18px 0 16px;
}}
.header .container {{ display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; }}
.header h1 {{ margin: 0; font-size: 1.6rem; letter-spacing: 0.02em; }}
.deck {{ margin-top: 4px; color: var(--text-muted); font-size: 0.88rem; }}
.stats {{ display: flex; flex-wrap: wrap; gap: 8px; color: var(--text-muted); font-size: 0.8rem; margin-top: 10px; }}
/* Direct children only: the lang-en/lang-zh spans inside drew a second pill. */
.stats > span {{ padding: 4px 8px; border: 1px solid var(--border); background: rgba(15, 23, 39, 0.75); border-radius: 999px; }}
.header-actions {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.btn-toggle {{
  background: var(--surface2); color: var(--text); border: 1px solid var(--border);
  padding: 7px 12px; border-radius: 999px; cursor: pointer; font-size: 0.78rem;
  text-transform: uppercase; letter-spacing: 0.04em;
}}
.btn-toggle:hover {{ background: var(--border); }}

/* ── Older-article folding: hide articles older than RECENT_DAYS by default ──
   Selector covers the pool itself and every view container that may host pool
   articles (themes/funds/timeline). #btn-show-older toggles body.hide-older. */
body.hide-older article.pool-article[data-age="older"] {{ display: none !important; }}
#btn-show-older.active {{ background: var(--accent); color: #0b1220; border-color: var(--accent); }}

/* ── View switcher ── */
.view-bar {{
  display: flex; gap: 4px; padding: 10px 0 14px;
  border-bottom: 1px solid var(--border); margin-bottom: 16px;
}}
.view-btn {{
  background: transparent; color: var(--text-muted); border: 1px solid transparent;
  padding: 7px 16px; border-radius: 999px; cursor: pointer; font-size: 0.82rem;
  font-weight: 600; letter-spacing: 0.02em; transition: all 0.15s;
}}
.view-btn:hover {{ color: var(--text); background: var(--surface2); }}
.view-btn.active {{
  color: var(--text); background: var(--surface2);
  border-color: var(--accent); box-shadow: 0 0 8px rgba(125,211,252,0.12);
}}
.view-panel {{ display: none; }}
.view-panel.active {{ display: block; }}

/* ── Board (2-col for timeline) ── */
.board {{
  display: grid;
  grid-template-columns: minmax(0, 1.9fr) minmax(320px, 0.95fr);
  gap: 18px; align-items: start;
}}
.board-full {{ display: block; }}

/* ── Shared: rail, badge, row ── */
.rail {{
  background: rgba(17, 24, 39, 0.84);
  border: 1px solid var(--border); border-radius: 18px;
  overflow: hidden; backdrop-filter: blur(10px);
}}
.rail-head {{
  display: flex; justify-content: space-between; align-items: center; gap: 12px;
  padding: 14px 16px; border-bottom: 1px solid var(--border); background: rgba(15, 23, 39, 0.9);
}}
.rail-head h2 {{ margin: 0; font-size: 1rem; letter-spacing: 0.03em; text-transform: uppercase; }}
.rail-copy {{ color: var(--text-muted); font-size: 0.78rem; }}
.timeline-wrap {{ padding: 8px 12px 14px; }}
.filter-bar {{
  display: flex; flex-wrap: wrap; gap: 8px; padding: 0 12px 12px;
  border-bottom: 1px solid var(--border);
}}
.filter-pill, .theme-tag {{
  border: 1px solid var(--border); background: var(--pill); color: var(--text-muted);
  border-radius: 999px; padding: 5px 10px; font-size: 0.75rem; cursor: pointer;
}}
.filter-pill span {{ color: var(--text); margin-left: 5px; }}
.filter-pill.active, .theme-tag:hover, .filter-pill:hover {{
  color: var(--text); border-color: var(--accent); background: rgba(125,211,252,0.1);
}}
.timeline-row, .timeline-wrap > .pool-article {{ border-bottom: 1px solid rgba(38,50,71,0.72); padding: 8px 0; }}
.row-main {{ display: flex; align-items: center; gap: 9px; min-width: 0; }}
.badge {{
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 0.69rem; color: #fff; font-weight: 700; white-space: nowrap;
  letter-spacing: 0.02em; flex-shrink: 0;
}}
.date, .mini-date {{ color: var(--text-muted); font-size: 0.73rem; white-space: nowrap; font-variant-numeric: tabular-nums; }}
.headline {{
  color: var(--text); font-size: 0.9rem; line-height: 1.3; min-width: 0;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; white-space: normal;
}}
.headline:hover {{ color: var(--accent); }}
.row-spacer {{ flex: 1 1 auto; }}
.row-toggle, .index-chip {{
  border: 1px solid var(--border); border-radius: 999px; padding: 4px 9px;
  font-size: 0.7rem; background: transparent; color: var(--text-muted); flex-shrink: 0;
}}
.row-toggle {{ cursor: pointer; }}
.row-toggle:hover {{ color: var(--text); border-color: var(--accent); }}
.summary-panel {{
  margin: 8px 0 2px 60px; padding: 10px 12px;
  background: var(--surface3); border: 1px solid var(--border); border-radius: 12px;
}}
.summary-panel summary {{
  cursor: pointer; list-style: none;
  color: var(--accent); font-size: 0.8rem;
  text-transform: uppercase; letter-spacing: 0.05em;
}}
.summary-panel summary::-webkit-details-marker {{ display: none; }}
.summary-copy p {{ margin: 8px 0 0; font-size: 0.86rem; color: var(--text-muted); }}
.takeaway {{ color: var(--accent2); }}
.theme-tags {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }}
.btn-load-more {{
  display: block; margin: 14px auto 2px; padding: 8px 18px;
  background: var(--surface2); color: var(--accent); border: 1px solid var(--border);
  border-radius: 999px; cursor: pointer; font-size: 0.8rem;
}}
.btn-load-more:hover {{ background: var(--border); }}

/* ── Theme clusters (Themes view) ── */
.cluster-grid {{ display: grid; gap: 16px; }}
.cluster {{
  background: rgba(17,24,39,0.84); border: 1px solid var(--border);
  border-radius: 18px; overflow: hidden; backdrop-filter: blur(10px);
}}
.cluster-head {{
  display: flex; justify-content: space-between; align-items: center;
  padding: 14px 16px; border-bottom: 1px solid var(--border);
  background: rgba(15,23,39,0.9);
}}
.cluster-head h2 {{ margin: 0; font-size: 1.05rem; letter-spacing: 0.02em; }}
.gone-note {{ color: var(--text-muted); font-size: 0.72rem; border: 1px solid var(--border);
  border-radius: 999px; padding: 1px 7px; margin-left: 6px; white-space: nowrap; }}
.cluster-extra {{ color: var(--text-muted); font-weight: 400; font-size: 0.75rem; margin-left: 4px; }}
.cluster-count {{ color: var(--text-muted); font-weight: 400; font-size: 0.8rem; margin-left: 6px; }}
.cluster-meta {{ color: var(--text-muted); font-size: 0.76rem; margin-top: 2px; }}
.cross-fund-badge {{
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 0.68rem; font-weight: 700; color: #0b1220;
  background: linear-gradient(135deg, var(--accent), var(--accent2));
  margin-left: 8px; vertical-align: middle;
}}
.new-badge {{
  display: inline-block; padding: 2px 8px; border-radius: 999px;
  font-size: 0.68rem; font-weight: 700; color: #fff;
  background: #f85149; margin-left: 6px; vertical-align: middle;
}}
.cluster-articles {{ padding: 6px 14px 14px; }}
.cluster-item, .cluster-articles > .pool-article {{
  border-bottom: 1px solid rgba(38,50,71,0.5); padding: 8px 0;
}}
.cluster-item:last-child, .cluster-articles > .pool-article:last-child {{ border-bottom: none; }}
.inline-takeaway {{
  margin: 4px 0 2px 60px; font-size: 0.82rem; line-height: 1.4;
  color: var(--accent2); font-style: italic;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden;
}}
.listing-teaser {{
  margin: 4px 0 2px 60px; font-size: 0.82rem; line-height: 1.45;
  color: var(--text-muted);
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical;
  overflow: hidden;
}}
.teaser-label {{ font-size: 0.72rem; opacity: 0.8; margin-right: 4px; }}
/* Hide inline takeaway when article lives inside the Timeline wrapper.
   The same <article> card is shared across views; keeps Timeline dense. */
.timeline-wrap .inline-takeaway {{
  display: none !important;
}}

/* ── Compact table (General cluster) ── */
.compact-table {{
  width: 100%; border-collapse: collapse; font-size: 0.82rem;
  padding: 0; margin: 0;
}}
.compact-table tr {{ border-bottom: 1px solid rgba(38,50,71,0.5); }}
.compact-table tr:last-child {{ border-bottom: none; }}
.compact-table td {{ padding: 6px 8px; vertical-align: middle; }}
.compact-table .ct-date {{ width: 78px; color: var(--text-muted); font-variant-numeric: tabular-nums; white-space: nowrap; }}
.compact-table a {{ color: var(--text); }}
.compact-table a:hover {{ color: var(--accent); }}
.general-cluster .compact-table {{ padding: 4px 14px 10px; }}

/* ── Sidebar ── */
.sidebar {{ display: grid; gap: 18px; }}
.sidebar-section {{ padding: 12px 14px 14px; }}
.section-title {{ margin: 0 0 10px; font-size: 0.96rem; text-transform: uppercase; letter-spacing: 0.04em; }}
.fund-stack, .theme-stack {{ display: grid; gap: 10px; }}
.fund-panel {{
  border: 1px solid var(--border); border-left: 3px solid var(--fund-accent);
  border-radius: 14px; padding: 10px 12px; background: var(--surface3);
}}
.fund-head, .fund-meta {{ display: flex; justify-content: space-between; gap: 10px; align-items: baseline; }}
.fund-head h3 {{ margin: 0; font-size: 0.94rem; }}
.fund-count, .fund-meta {{ color: var(--text-muted); font-size: 0.74rem; }}
.fund-links {{
  list-style: none; padding: 0; margin: 10px 0 0; display: grid; gap: 6px;
}}
.fund-links li {{
  display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 8px;
  align-items: start; font-size: 0.8rem;
}}
.fund-links a {{
  color: var(--text); display: -webkit-box; -webkit-line-clamp: 2;
  -webkit-box-orient: vertical; overflow: hidden; white-space: normal;
}}
.fund-links a:hover {{ color: var(--accent); }}
.theme-group a {{ color: var(--text); }}
.theme-group a:hover {{ color: var(--accent); }}
.theme-group {{
  border: 1px solid var(--border); border-radius: 14px;
  padding: 10px 12px; background: var(--surface3);
}}
.theme-group h3 {{ margin: 0 0 8px 0; font-size: 0.88rem; }}
.theme-group .count {{ color: var(--text-muted); font-weight: normal; font-size: 0.8rem; }}
.theme-group ul {{
  list-style: none; padding: 0; margin: 0; display: grid; gap: 6px; font-size: 0.8rem;
}}
.theme-group li {{ line-height: 1.35; }}

.muted {{ color: var(--text-muted); }}
.hidden-by-filter {{ display: none !important; }}

/* ── Fund distribution chart (Funds view header) ── */
.fund-distribution {{
  margin-bottom: 20px; padding: 14px 16px;
  background: rgba(17,24,39,0.5); border: 1px solid var(--border); border-radius: 12px;
}}
.fund-dist-title {{
  font-size: 0.88rem; margin: 0 0 12px; color: var(--text-muted);
  font-weight: 600; letter-spacing: 0.01em;
}}
.fund-dist-rows {{ display: grid; gap: 7px; }}
.fund-dist-row {{
  display: grid; grid-template-columns: 170px 1fr 44px; gap: 12px;
  align-items: center; font-size: 0.82rem;
}}
.fund-dist-name {{
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  font-weight: 600;
}}
.fund-dist-track {{
  background: rgba(255,255,255,0.06); border-radius: 4px; height: 10px; overflow: hidden;
}}
.fund-dist-bar {{
  height: 100%; border-radius: 4px; min-width: 2px;
  transition: width 0.3s ease;
}}
.fund-dist-count {{
  text-align: right; color: var(--text-muted);
  font-variant-numeric: tabular-nums; font-weight: 600;
}}
@media (max-width: 720px) {{
  .fund-dist-row {{ grid-template-columns: 110px 1fr 36px; gap: 8px; font-size: 0.76rem; }}
}}

/* ── Fund section (Funds view) ── */
.fund-section {{ border-left: 3px solid var(--fund-accent, var(--accent)); }}
.fund-section .cluster-head h2 {{ display: flex; align-items: center; gap: 10px; }}

/* ── Footer ── */
.footer {{
  margin-top: 22px; padding: 16px 0; border-top: 1px solid var(--border);
  text-align: center; color: var(--text-muted); font-size: 0.8rem;
}}
@media (max-width: 980px) {{
  .board {{ grid-template-columns: 1fr; }}
  .summary-panel {{ margin-left: 32px; }}
  .inline-takeaway, .listing-teaser {{ margin-left: 32px; }}
}}
@media (max-width: 720px) {{
  .container {{ padding: 14px 14px 22px; }}
  .row-main {{ flex-wrap: wrap; }}
  .headline {{ white-space: normal; overflow: visible; }}
  .summary-panel {{ margin-left: 0; }}
  .inline-takeaway, .listing-teaser {{ margin-left: 0; }}
  .fund-links li {{ grid-template-columns: 1fr; }}
  .view-bar {{ overflow-x: auto; }}
}}
/* ── Sources (fund profile) view ── */
.sources-intro {{ color: var(--text-muted); font-size: 0.84rem; margin-bottom: 16px; line-height: 1.5; }}
.sources-grid {{
  /* min(..., 100%): a 430px floor made every card 430px wide on a 390px phone.
     The mobile rule meant to stop that sat in the @media block above, which
     this later rule overrode (stage-4 audit). */
  display: grid; grid-template-columns: repeat(auto-fill, minmax(min(430px, 100%), 1fr)); gap: 16px;
}}
.source-card {{
  background: rgba(17,24,39,0.84); border: 1px solid var(--border);
  border-left: 3px solid var(--sc-accent, var(--accent)); border-radius: 18px;
  padding: 15px 17px 13px; backdrop-filter: blur(10px);
  display: flex; flex-direction: column;
}}
.sc-head {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; }}
.sc-title {{ display: flex; align-items: center; gap: 8px; }}
.sc-flags {{ display: inline-flex; align-items: center; gap: 3px; flex-shrink: 0; }}
.flag {{ height: 13px; width: auto; border-radius: 2px; display: block; box-shadow: 0 0 0 0.5px rgba(0,0,0,0.25); }}
.sc-name {{ font-size: 1rem; font-weight: 700; }}
.sc-founded {{ color: var(--text-muted); font-size: 0.74rem; white-space: nowrap; flex-shrink: 0; }}
.sc-stats {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; }}
.sc-stat {{
  background: var(--surface2); border: 1px solid var(--border);
  border-radius: 999px; padding: 3px 9px; font-size: 0.74rem; color: var(--text-muted);
}}
.sc-stat strong {{ color: var(--text); }}
.sc-tags {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 10px; }}
.sc-tag {{ background: var(--pill); border: 1px solid var(--border); border-radius: 999px; padding: 2px 8px; font-size: 0.69rem; color: var(--text-muted); }}
.sc-desc {{ font-size: 0.84rem; color: var(--text-muted); line-height: 1.5; margin: 0 0 9px; }}
.sc-notable {{
  font-size: 0.78rem; color: var(--accent2); line-height: 1.45;
  padding-top: 9px; border-top: 1px solid rgba(38,50,71,0.6); margin-top: auto;
}}
.sc-notable::before {{ content: '★  '; opacity: 0.7; }}
.sc-footer {{ display: flex; justify-content: flex-end; margin-top: 8px; }}
.sc-link {{
  font-size: 0.73rem; color: var(--accent); opacity: 0.8;
  padding: 3px 9px; border: 1px solid var(--border); border-radius: 999px;
}}
.sc-link:hover {{ opacity: 1; text-decoration: none; background: var(--surface2); }}
.sources-aum-note {{ font-size: 0.73rem; color: var(--text-muted); margin-top: 14px; text-align: right; opacity: 0.7; }}
{TAGS_VIEW_CSS}
</style>
<noscript>
<style>
/* No-JS fallback: if JS does not run, the view-switching logic never moves
   articles out of #article-pool into the per-view containers. Expose the pool
   as a flat list so visitors still see every article. */
#article-pool {{ display: block !important; }}
#article-pool .pool-article {{ border-bottom: 1px solid var(--border); padding: 12px 0; }}
.view-bar, .view-panel {{ display: none !important; }}
</style>
</noscript>
</head>
<body class="hide-older">

<div class="header">
  <div class="container">
    <div>
      <a href="/" style="font-size:0.82rem;color:var(--text-muted);text-decoration:none;">&larr; <span class="lang-en">Back to Infrastructure</span><span class="lang-zh" style="display:none">返回基础设施</span></a>
      <h1><span class="lang-en">Hedge Fund Research Insights</span><span class="lang-zh" style="display:none">对冲基金研究洞察</span></h1>
      <div class="deck"><span class="lang-en">Cross-fund research aggregator — filter by tags, or scan by timeline or fund.</span><span class="lang-zh" style="display:none">跨基金研究聚合 — 按标签筛选（多选取交集），或按时间线、基金浏览。</span></div>
      <div class="stats" data-built="{today_str}">
        <span><span class="lang-en"><b data-stat="total">{total}</b> articles</span><span class="lang-zh" style="display:none">共 <b>{total}</b> 篇</span></span>
        <span><span class="lang-en"><b data-stat="added-week">{added_this_week}</b> added this week, <b data-stat="published-week">{new_this_week}</b> of them published this week</span><span class="lang-zh" style="display:none">本周新收录 <b>{added_this_week}</b>，其中本周发表 <b>{new_this_week}</b></span></span>
        <span><span class="lang-en"><b data-stat="funds">{production_source_count}</b> funds tracked</span><span class="lang-zh" style="display:none">跟踪 <b>{production_source_count}</b> 家基金</span></span>
        <span title="Newest article on the page; the page itself was built at {now}">
          <span class="lang-en">Data through {_esc(data_through)}</span>
          <span class="lang-zh" style="display:none">数据截至 {_esc(data_through)}</span>
        </span>
        <span class="muted">
          <span class="lang-en">page built {now}</span>
          <span class="lang-zh" style="display:none">页面生成于 {now}</span>
        </span>
      </div>
    </div>
    <div class="header-actions">
      {older_toggle_btn}
      <button class="btn-toggle" onclick="toggleLang()">CN / EN</button>
    </div>
  </div>
</div>

<!-- Hidden article pool: single-copy source of truth. JS moves cards from
     here into whichever view is active, then returns them on view switch. -->
<div id="article-pool" style="display:none">
{article_pool_html}
</div>

<div class="container">
  <div class="view-bar">
    <button class="view-btn active" data-view="tags" onclick="switchView('tags')"><span class="lang-en">Tags</span><span class="lang-zh" style="display:none">标签</span></button>
    <button class="view-btn" data-view="timeline" onclick="switchView('timeline')"><span class="lang-en">Timeline</span><span class="lang-zh" style="display:none">时间线</span></button>
    <button class="view-btn" data-view="funds" onclick="switchView('funds')"><span class="lang-en">Funds</span><span class="lang-zh" style="display:none">基金</span></button>
    <button class="view-btn" data-view="sources" onclick="switchView('sources')"><span class="lang-en">Sources</span><span class="lang-zh" style="display:none">来源介绍</span></button>
  </div>

  <!-- ═══ TAGS VIEW (default) ═══ -->
  <div class="view-panel active" id="view-tags">
    <div class="tv-layout">
      <aside class="rail tv-railbox" id="tv-railbox">
        <div class="rail-head"><h2><span class="lang-en">Tags</span><span class="lang-zh" style="display:none">标签</span></h2>
          <span class="rail-copy"><span class="lang-en">5 groups · 41 tags</span><span class="lang-zh" style="display:none">5 组 · 41 个</span></span></div>
        <div id="tv-rail"></div>
      </aside>
      <section class="rail">
        <div class="rail-head"><h2><span class="lang-en">Articles</span><span class="lang-zh" style="display:none">文章</span></h2>
          <span class="rail-copy"><span class="lang-en">Newest first · several tags = all of them</span><span class="lang-zh" style="display:none">新的在前 · 多选时取交集</span></span></div>
        <div class="tv-top">
          <label class="tv-search" for="tv-q"><svg viewBox="0 0 24 24" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
            <input id="tv-q" type="search" autocomplete="off" placeholder="Search title, fund, takeaway or tag · 搜索标题、机构、要点或标签"></label>
          <button type="button" class="tv-ft" id="tv-ft"><span class="lang-en">Filter tags</span><span class="lang-zh" style="display:none">筛选标签</span></button>
        </div>
        <div class="tv-bar"><span class="tv-count" id="tv-count"></span><span id="tv-active"></span></div>
        <div id="tv-list"></div>
        <div class="tv-empty" id="tv-empty" style="display:none"></div>
        <div class="tv-more-wrap"><button type="button" class="btn-load-more" id="tv-more" style="display:none"></button></div>
      </section>
    </div>
  </div>

  <!-- ═══ TIMELINE VIEW ═══ -->
  <div class="view-panel" id="view-timeline">
    <div class="board">
      <section class="rail">
        <div class="rail-head">
          <div>
            <h2><span class="lang-en">Bulletin Feed</span><span class="lang-zh" style="display:none">研究公告</span></h2>
            <div class="rail-copy"><span class="lang-en">Chronological feed — expand rows to inspect.</span><span class="lang-zh" style="display:none">按时间排序 — 展开查看详情。</span></div>
          </div>
        </div>
        {timeline_html}
        {load_more_btn}
      </section>

      <aside class="sidebar">
        <section class="rail sidebar-section">
          <h2 class="section-title"><span class="lang-en">Funds</span><span class="lang-zh" style="display:none">基金</span></h2>
          <div class="fund-stack">{fund_grid_html}</div>
        </section>
      </aside>
    </div>
  </div>

  <!-- ═══ FUNDS VIEW ═══ -->
  <div class="view-panel" id="view-funds">
    {fund_distribution_html}
    <div class="cluster-grid">
      {funds_view_html}
    </div>
  </div>

  <!-- ═══ SOURCES VIEW ═══ -->
  <div class="view-panel" id="view-sources">
    <p class="sources-intro lang-en">{production_source_count} production sources — curated for research quality, content accessibility, and institutional relevance.</p>
    <p class="sources-intro lang-zh" style="display:none">{production_source_count} 个生产来源，按研究质量、内容可访问性和机构相关性精选。</p>
    <div class="sources-grid">
{sources_view_html}
    </div>
    <p class="sources-aum-note lang-en">AUM figures as of latest available estimates. Cambridge Associates figure reflects advisory assets, not directly managed AUM.</p>
    <p class="sources-aum-note lang-zh" style="display:none">AUM 数据为最新可得估算值。Cambridge Associates 数字反映受托咨询资产，非直接管理规模。</p>
  </div>
</div>

<div class="footer">
  <span class="lang-en">Hedge Fund Research Monitor &middot; Auto-generated dashboard</span><span class="lang-zh" style="display:none">对冲基金研究监控 &middot; 自动生成</span>
</div>

{details_island}
{older_island}
{taxonomy_island}

<script>
let langZh = false;

/* ── View switching ──
 * Each article card lives in #article-pool and is moved into the active view's
 * containers on every switchView call. Moving (not cloning) keeps one DOM node
 * per article; the pool is the resting place between switches.
 */
function returnArticlesToPool() {{
  const pool = document.getElementById('article-pool');
  if (!pool) return;
  document.querySelectorAll('article.pool-article').forEach(a => {{
    if (a.parentElement !== pool) pool.appendChild(a);
  }});
}}

/* The reader pressed "Load more": rebuilding the timeline (Show older injects
   rows and switches view again) must not fold it back to 20 rows. */
let tlExpanded = false;

function populateViewFromPool(viewName) {{
  const pool = document.getElementById('article-pool');
  if (!pool) return;
  const panel = document.getElementById('view-' + viewName);
  if (!panel) return;

  if (viewName === 'timeline') {{
    const target = panel.querySelector('.timeline-wrap');
    if (!target) return;
    const initialVisible = tlExpanded ? Infinity : parseInt(target.dataset.initialVisible || '20', 10);
    /* Pool DOM order is scrambled after any themes/funds hydration, so sort
       by data-seq (baked-in global date-descending rank) to restore the feed. */
    Array.from(pool.querySelectorAll('article.pool-article'))
      .sort((x, y) => (parseInt(x.dataset.seq, 10) || 0) - (parseInt(y.dataset.seq, 10) || 0))
      .forEach((a, i) => {{
      a.classList.toggle('timeline-extra', i >= initialVisible);
      a.style.display = i >= initialVisible ? 'none' : '';
      target.appendChild(a);
    }});
    updateLoadMoreCount();
  }} else if (viewName === 'tags') {{
    tvRender();
  }} else if (viewName === 'funds') {{
    panel.querySelectorAll('.cluster-articles[data-article-ids]').forEach(target => {{
      const ids = (target.dataset.articleIds || '').split(' ').filter(Boolean);
      ids.forEach(id => {{
        const article = pool.querySelector('#a-' + CSS.escape(id));
        if (article) {{
          article.classList.remove('timeline-extra');
          article.style.display = '';
          target.appendChild(article);
        }}
      }});
    }});
  }}
  /* sources view has no pool articles — it's static fund-profile cards */
}}

function switchView(name) {{
  returnArticlesToPool();
  populateViewFromPool(name);
  document.querySelectorAll('.view-panel').forEach(p => p.classList.remove('active'));
  document.querySelectorAll('.view-btn').forEach(b => b.classList.remove('active'));
  const panel = document.getElementById('view-' + name);
  if (panel) panel.classList.add('active');
  const btn = document.querySelector('.view-btn[data-view="' + name + '"]');
  if (btn) btn.classList.add('active');
  bindRowToggles();
}}

function applyLang(root) {{
  root.querySelectorAll('.lang-en').forEach(el => el.style.display = langZh ? 'none' : '');
  root.querySelectorAll('.lang-zh').forEach(el => el.style.display = langZh ? '' : 'none');
}}

function toggleLang() {{
  langZh = !langZh;
  applyLang(document);
  const active = document.querySelector('.view-btn.active');
  if (active && active.dataset.view === 'tags') tvRender();
}}

/* Older articles are not in the initial DOM — they arrive as HTML strings in
   #older-articles-data and are injected the first time the reader asks for
   them. Injecting into the pool is enough: populateViewFromPool re-sorts the
   pool by data-seq on every view switch, so they land in the right places. */
let __olderLoaded = false;
function ensureOlderLoaded() {{
  if (__olderLoaded) return;
  const island = document.getElementById('older-articles-data');
  const pool = document.getElementById('article-pool');
  if (!island || !pool) {{ __olderLoaded = true; return; }}
  let parts;
  try {{
    parts = JSON.parse(island.textContent);
  }} catch (e) {{
    console.error('older-articles-data parse failed', e);
    __olderLoaded = true;
    return;
  }}
  const holder = document.createElement('div');
  holder.innerHTML = parts.join('');
  /* The rows are rendered in English; a reader who switched to CN before
     asking for them got English chips and takeaways (second stage-3 review R9). */
  applyLang(holder);
  while (holder.firstChild) pool.appendChild(holder.firstChild);
  __olderLoaded = true;
  /* There is no `currentView` global — the active view is recorded on the
     toolbar button. switchView() rebuilds the view from the pool and rebinds
     row toggles, which is exactly what the freshly injected nodes need. */
  const activeBtn = document.querySelector('.view-btn.active');
  switchView(activeBtn ? activeBtn.dataset.view : 'tags');
}}

function toggleOlder() {{
  const body = document.body;
  const btn = document.getElementById('btn-show-older');
  if (body.classList.contains('hide-older')) ensureOlderLoaded();
  body.classList.toggle('hide-older');
  if (btn) {{
    const showing = !body.classList.contains('hide-older');
    btn.classList.toggle('active', showing);
    /* Update label so it inverts on the second click. We only swap the
       leading verb; the count parenthesis stays intact in both langs. */
    btn.querySelectorAll('.lang-en').forEach(el => {{
      el.textContent = el.textContent.replace(showing ? 'Show older' : 'Hide older',
                                              showing ? 'Hide older' : 'Show older');
    }});
    btn.querySelectorAll('.lang-zh').forEach(el => {{
      el.textContent = el.textContent.replace(showing ? '显示更旧' : '隐藏更旧',
                                              showing ? '隐藏更旧' : '显示更旧');
    }});
  }}
  /* If timeline view is active, refresh the Load-more counter — older rows
     becoming visible changes the "remaining hidden" set. */
  if (typeof updateLoadMoreCount === 'function') updateLoadMoreCount();
  const activeView = document.querySelector('.view-btn.active');
  if (activeView && activeView.dataset.view === 'tags') tvRender();
}}

/* ── Row toggle (Open/Close) + lazy <details> hydration ──
 * After the unified-pool refactor each article is a .pool-article; legacy
 * .timeline-row / .cluster-item selectors remain as fallback in case future
 * views reintroduce those wrappers.
 *
 * Hydration: <details> shells are emitted with only <summary> inside.
 * Full analysis bodies live in the #article-details-data JSON island and
 * are injected into the matching <details> on first open. Cuts initial DOM
 * construction by ~50% (~6000 nodes → ~3000) since most users never expand
 * more than a handful of articles per session.
 */
const ARTICLE_DETAILS = (() => {{
  const el = document.getElementById('article-details-data');
  if (!el) return {{}};
  try {{ return JSON.parse(el.textContent); }}
  catch (e) {{ console.error('article-details parse failed', e); return {{}}; }}
}})();

function hydrateArticleDetails(article) {{
  const details = article && article.querySelector('.summary-panel');
  if (!details || details.dataset.hydrated === 'true') return;
  const d = ARTICLE_DETAILS[article.id];
  if (!d) {{
    // Older article (>RECENT_DAYS): LLM analysis omitted from JSON island to
    // keep initial parse cost flat. Show a bilingual "see source above" notice
    // so the user knows why the panel is empty.
    details.insertAdjacentHTML('beforeend',
      '<div class="summary-copy lang-en"><em class="older-notice">Older article — see source link above for full content.</em></div>' +
      '<div class="summary-copy lang-zh" style="display:none"><em class="older-notice">较旧文章 — 请查看上方源链接获取完整内容。</em></div>'
    );
    details.dataset.hydrated = 'true';
    if (langZh) {{
      details.querySelectorAll('.lang-en').forEach(el => el.style.display = 'none');
      details.querySelectorAll('.lang-zh').forEach(el => el.style.display = '');
    }}
    return;
  }}
  details.insertAdjacentHTML('beforeend',
    '<div class="summary-copy lang-en">' +
      '<p class="takeaway"><strong>Takeaway:</strong> ' + d.tk_en + '</p>' +
      '<p>' + d.bd_en + '</p>' +
    '</div>' +
    '<div class="summary-copy lang-zh" style="display:none">' +
      '<p class="takeaway"><strong>要点:</strong> ' + d.tk_zh + '</p>' +
      '<p>' + d.bd_zh + '</p>' +
    '</div>'
  );
  details.dataset.hydrated = 'true';
  // Apply current lang state so newly-injected lang-en/lang-zh follow the
  // already-toggled UI; lang-zh starts with inline display:none which is
  // correct for default (English) mode.
  if (langZh) {{
    details.querySelectorAll('.lang-en').forEach(el => el.style.display = 'none');
    details.querySelectorAll('.lang-zh').forEach(el => el.style.display = '');
  }}
}}

function bindRowToggles() {{
  document.querySelectorAll('.row-toggle').forEach(btn => {{
    if (btn._bound) return;
    btn._bound = true;
    const parent = btn.closest('.pool-article')
                || btn.closest('.timeline-row')
                || btn.closest('.cluster-item');
    if (!parent) return;
    const details = parent.querySelector('.summary-panel');
    if (!details) return;
    btn.addEventListener('click', () => {{
      if (!details.open) hydrateArticleDetails(parent);
      details.open = !details.open;
      btn.textContent = details.open ? 'Close' : 'Open';
    }});
    details.addEventListener('toggle', () => {{
      if (details.open) hydrateArticleDetails(parent);
      btn.textContent = details.open ? 'Close' : 'Open';
    }});
  }});
}}
bindRowToggles();

/* The timeline's own button, by id: '.btn-load-more' first matched the Tags
   view's #tv-more, so the count never updated and the button never went away.
   Counts only rows a click would show: older rows stay hidden while
   body.hide-older is set. */
function updateLoadMoreCount() {{
  const btn = document.getElementById('tl-more');
  if (!btn) return;
  const hideOlder = document.body.classList.contains('hide-older');
  const remaining = Array.from(document.querySelectorAll('#view-timeline .timeline-extra'))
    .filter(el => el.style.display === 'none' && !(hideOlder && el.dataset.age === 'older')).length;
  if (remaining > 0) {{
    btn.innerHTML = '<span class="lang-en">Load more (' + remaining + ' remaining)</span>'
      + '<span class="lang-zh">加载更多（还有 ' + remaining + ' 篇）</span>';
    applyLang(btn);
    btn.style.display = '';
  }} else {{
    btn.style.display = 'none';
  }}
}}

function showAll() {{
  tlExpanded = true;
  document.querySelectorAll('.timeline-wrap article.pool-article').forEach(el => {{
    el.style.display = '';
    el.classList.remove('timeline-extra');
  }});
  updateLoadMoreCount();
  bindRowToggles();
}}

{tags_js}
/* Populate the default (tags) view on initial page load. */
populateViewFromPool('tags');
bindRowToggles();
</script>

</body>
</html>"""

    return page


# The published files are group- and world-readable: nginx reads them, and a
# temp file is created 0600.
PUBLISHED_MODE = 0o664


def publish_html(output_file: Path, html_content: str) -> Path:
    """Write HTML and gzipped HTML to the configured output path.

    Both are staged next to their target and renamed into place only after
    both were written: an in-place write left nginx serving a truncated 4MB
    page if anything failed mid-write, and briefly served an .html and a .gz
    that disagreed.

    Stage-4 audit (2026-10-09) closed the two gaps left: the second rename
    failing left html v2 beside gz v1 -- readers are served the .gz, so they
    got the old page while every check read the new .html -- and a temp file
    whose write failed half way was never registered, so it stayed behind.
    Temp names are now registered before writing, and the old pair is kept
    until both renames succeed; if the second fails, the first is put back.
    """
    output_file.parent.mkdir(parents=True, exist_ok=True)
    gzip_path = output_file.with_suffix(output_file.suffix + ".gz")

    def write_gz(path: Path) -> None:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(html_content)

    staged: list[tuple[Path, Path]] = []
    kept: list[tuple[Path, Path]] = []      # (copy of the old file, target)
    try:
        for target, write in ((output_file, lambda p: p.write_text(html_content, encoding="utf-8")),
                              (gzip_path, write_gz)):
            real = Path(os.path.realpath(target))
            tmp = real.with_name(f".{real.name}.tmp{os.getpid()}")
            staged.append((tmp, real))
            write(tmp)
            os.chmod(tmp, PUBLISHED_MODE)    # a 0600 temp file would be unreadable to nginx
        for _, real in staged:
            if real.exists():
                old = real.with_name(f".{real.name}.old{os.getpid()}")
                os.link(real, old)
                kept.append((old, real))
        done: list[Path] = []
        try:
            for tmp, real in staged:
                os.replace(tmp, real)
                done.append(real)
        except OSError:
            for old, real in kept:
                if real in done:
                    os.replace(old, real)
            raise
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
        for old, _ in kept:
            old.unlink(missing_ok=True)
    return gzip_path


def _warn(msg: str) -> None:
    try:
        print(f"WARN: {msg}", file=sys.stderr)
    except Exception:  # noqa: BLE001 -- 告警本身失败也不能影响发布
        pass


# 状态目录与 /var/www/overview 同在本机根盘（2026-11-21 核实：同一 ext4、无配额）：附加步骤的 I/O
# 与 publish_html 自己的写入同盘，盘卡住时 publish_html 同样会卡，附加步骤不引入新的卡住方式；
# 特殊文件（FIFO、设备）靠非阻塞打开 + 普通文件检查拒掉。记录文件不截短（每次约 350 字节）。
# 接受的边界：备份与记录是同步本地 I/O，盘卡住多久，入口就等多久——与 publish_html 本身相同，不另设时限。
BACKUP_MAX_BYTES = 32 * 1024 * 1024      # 单页超过这个大小就不备份
BACKUP_MIN_FREE = 2 * 1024 ** 3          # 状态目录所在盘剩余不足 2 GiB（+2×页面）就不备份（把空间留给发布）
BACKUP_MIN_INODES = 10000                # 剩余 inode 不足也不备份


def _state_root() -> Path | None:
    try:
        return Path(GMIA_STATE_ROOT) if GMIA_STATE_ROOT else None
    except Exception:  # noqa: BLE001
        return None


def _live_pair(output_file: Path) -> bool:
    """正文与 .gz 的实际落点（分别 realpath）都恰好在站点根下、且同名配对，才算线上发布。"""
    try:
        root = os.path.realpath(SITE_ROOT)
        body = os.path.realpath(output_file)
        gz = os.path.realpath(output_file.with_suffix(output_file.suffix + ".gz"))
        return (os.path.dirname(body) == root and os.path.dirname(gz) == root
                and os.path.basename(gz) == os.path.basename(body) + ".gz")
    except Exception:  # noqa: BLE001
        return False


def _open_regular(path: Path, flags: int, mode: int = 0o600) -> int:
    """不跟随链接、不阻塞地打开；打开后不是普通文件（FIFO、设备……）就关掉并报错，绝不卡住。"""
    import stat
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} 不是普通文件")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _close_quietly(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except Exception:  # noqa: BLE001
            pass


def _try_lock() -> tuple[int | None, str]:
    """GMIA 自己的锁（只有 GMIA 的写入方用）。**只试一次、不等待**：拿不到就返回 (None, 原因)，
    调用方照常发布（今天本来就没有锁）。普通异常都不外漏；中断（KeyboardInterrupt 等）照常上传，fd 已关。"""
    import fcntl
    root = _state_root()
    if root is None:
        return None, "no-state-root"
    fd = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        fd = _open_regular(root / "lock", os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held, fd = fd, None
        return held, "held"
    except BlockingIOError:
        _warn("GMIA 发布锁被占用（另一个 GMIA 发布正在进行？），不持锁照常发布")
        return None, "busy"
    except Exception as e:  # noqa: BLE001
        _warn(f"GMIA 发布锁出错（{type(e).__name__}: {e}），不持锁照常发布")
        return None, "error"
    finally:
        _close_quietly(fd)


def _copy_regular(src: Path, dst: Path, budget: int) -> int:
    """从「非阻塞打开、fstat 确认是普通文件」的同一个 fd 复制（源在检查后被换成 FIFO 也不会卡）；保留 mtime。
    实际复制量超过 budget 字节（源被换大或还在长）就报错，由调用方删残件。返回复制的字节数。"""
    sfd = _open_regular(src, os.O_RDONLY)
    copied = 0
    try:
        st = os.fstat(sfd)
        if st.st_size > budget:
            raise OSError(f"{src} 实际大小 {st.st_size} 超过备份余额 {budget}")
        dfd = _open_regular(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            while True:
                chunk = os.read(sfd, 1 << 20)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > budget:
                    raise OSError(f"{src} 复制中超过备份余额 {budget}")
                view = memoryview(chunk)
                while view:
                    view = view[os.write(dfd, view):]
        finally:
            os.close(dfd)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
        return copied
    finally:
        os.close(sfd)


def _gz_matches(gz_path: Path, body_path: Path) -> bool:
    """分块解压 .gz 并与正文逐块比较；解压长度一旦超过正文即判不符。内存占用只有 1 MiB 级。"""
    size = body_path.stat().st_size
    pos = 0
    with gzip.open(gz_path, "rb") as g, open(body_path, "rb") as b:
        while True:
            chunk = g.read(1 << 20)
            if not chunk:
                break
            pos += len(chunk)
            if pos > size or b.read(len(chunk)) != chunk:
                return False
    return pos == size


def _backup_live(page: Path) -> str | None:
    """持锁时才备份：线上现有正文与 .gz 复制进备份目录，每页只留最近 KEEP_BACKUPS 份。
    空间/inode 不足、页面过大、旧备份删不掉、任何错误 → 跳过并告警；复制到一半失败会删掉这份残件。"""
    import stat
    root = _state_root()
    if root is None:
        return None
    bdir = None
    try:
        try:
            st = os.lstat(page)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode):
            _warn(f"{page} 不是普通文件，跳过备份")
            return None
        gz = page.with_name(page.name + ".gz")
        gz_ok = os.path.lexists(gz) and stat.S_ISREG(os.lstat(gz).st_mode)
        size = st.st_size + (os.lstat(gz).st_size if gz_ok else 0)
        if size > BACKUP_MAX_BYTES:
            _warn(f"页面 {size} 字节超过备份上限，跳过备份")
            return None
        root.mkdir(parents=True, exist_ok=True)
        vfs = os.statvfs(root)
        if vfs.f_bavail * vfs.f_frsize < BACKUP_MIN_FREE + 2 * size or vfs.f_favail < BACKUP_MIN_INODES:
            _warn("磁盘余量（空间或 inode）不足，跳过发布前备份（把资源留给发布）")
            return None
        broot = root / "backup"
        broot.mkdir(parents=True, exist_ok=True)
        mine = sorted(d for d in broot.iterdir() if d.name.endswith("-" + page.name))
        for old in mine[:max(len(mine) - (KEEP_BACKUPS - 1), 0)]:   # 先删旧的，再写新的
            shutil.rmtree(old, ignore_errors=True)
            if os.path.lexists(old):
                _warn(f"旧备份 {old} 删不掉，本次跳过备份（避免越积越多）")
                return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        bdir = broot / f"{stamp}-{os.getpid()}-{page.name}"
        bdir.mkdir()
        left = BACKUP_MAX_BYTES - _copy_regular(page, bdir / page.name, BACKUP_MAX_BYTES)
        if gz_ok:
            _copy_regular(gz, bdir / gz.name, left)
            # 正文与 .gz 是分两次复制的；中间若有锁忙降级的发布插进来，两者会来自不同版本——不算成功备份
            if not _gz_matches(bdir / gz.name, bdir / page.name):
                raise OSError("备份中正文与 .gz 不是同一版本（复制期间页面被改写）")
        done, bdir = str(bdir), None
        return done
    except Exception as e:  # noqa: BLE001
        _warn(f"发布前备份失败（{type(e).__name__}: {e}），照常发布")
        return None
    finally:
        if bdir is not None:                       # 失败或被中断：删掉这份残件
            shutil.rmtree(bdir, ignore_errors=True)


def _record(rec: dict) -> None:
    """追加一行发布记录（纯 ASCII；一次 write；写不全只告警）。不截短。
    所有写入方先抢同一把非阻塞记录锁，抢不到就告警并跳过这一行（不与别人交错）。"""
    import fcntl
    root = _state_root()
    if root is None:
        return
    line = (json.dumps(rec, ensure_ascii=True) + "\n").encode("ascii")
    root.mkdir(parents=True, exist_ok=True)
    lk = _open_regular(root / "records.lock", os.O_RDWR | os.O_CREAT)
    try:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _warn("发布记录锁被占用，跳过本次记录")
            return
        _append_record(root / "records.jsonl", line)
    finally:
        os.close(lk)


def _append_record(path: Path, line: bytes) -> None:
    fd = _open_regular(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            line = b"\n" + line        # 上一条没写完整：先补换行，让这一条能独立解析
        n = os.write(fd, line)
    finally:
        os.close(fd)
    if n != len(line):
        _warn(f"发布记录只写入 {n}/{len(line)} 字节")


def publish_live(output_file: Path, html_content: str) -> Path:
    """写线上时用（site-publish 第 3 期 V0.5）：试一次 GMIA 锁 → 持锁才备份 → **原样的 publish_html** → 记一行记录。
    锁、备份、记录都尽力而为：普通异常只告警，绝不挡住发布；只有 publish_html 自己的失败才失败（同以前）。
    不在站点根（预览、开发机）或正文/.gz 落点不成对时，直接 publish_html，与以前完全相同。"""
    if not _live_pair(Path(output_file)):
        return publish_html(output_file, html_content)
    fd, lock_state, backup = None, "error", None
    try:
        try:
            fd, lock_state = _try_lock()
            if fd is not None:
                backup = _backup_live(Path(os.path.realpath(output_file)))
        except Exception as e:  # noqa: BLE001
            _warn(f"发布前附加步骤出错（{type(e).__name__}: {e}），照常发布")
        gz = publish_html(output_file, html_content)
        try:
            now = datetime.now(timezone.utc)
            _record({"ts_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "ts_bjt": now.astimezone(BJT).strftime("%Y-%m-%d %H:%M BJT"),
                     "page": Path(output_file).name,
                     "html_sha256": hashlib.sha256(html_content.encode("utf-8")).hexdigest(),
                     "backup_dir": backup, "lock": lock_state, "pid": os.getpid()})
        except Exception as e:  # noqa: BLE001
            _warn(f"发布记录写入失败（{type(e).__name__}: {e}）")
        return gz
    finally:
        _close_quietly(fd)


# publish.py exit code when the dashboard was written but the docs-site sync
# failed. run_pipeline.sh records it as Stage4:docs-sync and still runs Stage 5.
DOCS_SYNC_FAILED = 3
# The page failed the stage-5 checks before going live: nothing was written,
# the previous page stays up. run_pipeline.sh records Stage4:precheck.
PRECHECK_FAILED = 4


def _precheck(html_content: str, articles: list[dict]) -> list[str]:
    """Run scripts/check_dashboard_html.py's checks on the page before it is
    written (stage-4 audit P6: stage 5 only ever saw the page once it was
    live). Returns one line per failed check."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_check_dashboard_html", BASE_DIR / "scripts" / "check_dashboard_html.py")
    chk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chk)
    ids = set(_load_sources())
    counts = chk.recount(articles, ids, chk.built_date(html_content)) if ids else None
    result = chk.check_dashboard(html_content, ids, counts=counts)
    return [f"{c['check']}: {c['detail']}" for c in result["checks"] if not c["passed"]]
DOCS_PAGE_RELPATH = "pages/hedge-fund-research.html"


def sync_docs_site(docs_repo: Path, html_content: str,
                   relpath: str = DOCS_PAGE_RELPATH) -> bool:
    """Copy the page into docs-site, commit only that file, and push.

    relpath names which page: the bulletin by default, and the stage-1 health
    page (scripts/publish_health.py) passes its own. Two generators writing
    into one shared repo is exactly why the commit takes a pathspec.

    Returns False when the commit or push fails, after saying so on stderr.
    docs-site is shared with other crons, so:
      - the commit takes a pathspec; until 2026-09-14 a bare `git commit -m`
        would also have committed whatever another writer had staged;
      - nothing pulls or rebases here, because the working tree routinely
        holds other writers' uncommitted changes. A local commit left by a
        rejected push is carried by the next successful one.
    An absent docs-site (a dev machine) is not a failure.
    """
    try:
        return _sync_docs_site(docs_repo, html_content, relpath)
    except Exception as e:   # noqa: BLE001 -- any failure here is "page live, sync failed"
        # A PermissionError copying the page used to escape as exit 1, which
        # run_pipeline.sh reads as "not published" and skips stage 5 although
        # the page was already live (stage-4 audit P9).
        print(f"ERROR: docs-site sync failed: {type(e).__name__}: {e}", file=sys.stderr)
        return False


def _sync_docs_site(docs_repo: Path, html_content: str, relpath: str) -> bool:
    import subprocess

    page = docs_repo / relpath
    if not page.parent.exists():
        print("docs-site: not present, skipping sync")
        return True

    def git(*args):
        return subprocess.run(["git", "-C", str(docs_repo), *args], capture_output=True, text=True)

    page.write_text(html_content, encoding="utf-8")

    file_tracked = git("ls-files", "--error-unmatch", relpath).returncode == 0
    no_new_content = file_tracked and \
        git("diff", "HEAD", "--quiet", "--", relpath).returncode == 0

    ahead = git("rev-list", "--count", "@{u}..HEAD")
    has_pending_push = ahead.returncode == 0 and ahead.stdout.strip() not in ("", "0")

    if no_new_content and not has_pending_push:
        print("docs-site: no change, skipping commit")
        return True

    stamp = datetime.now(BJT).strftime("%Y-%m-%d %H:%M BJT")
    message = f"sync: {Path(relpath).name} from pipeline ({stamp})"
    steps = []
    if not no_new_content:
        steps += [("add", ("add", "--", relpath)),
                  ("commit", ("commit", "-m", message, "--", relpath))]
    steps.append(("push", ("push",)))
    for step, args in steps:
        result = git(*args)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            print(f"ERROR: docs-site sync failed at git {step}: "
                  f"{detail[-1] if detail else 'no output'}", file=sys.stderr)
            return False
    print(f"Synced docs-site: {page}")
    return True


def main() -> int:
    """Load data, generate HTML, publish it, and sync the page into docs-site."""
    parser = argparse.ArgumentParser(description="Hedge Fund Research — HTML publisher")
    parser.add_argument(
        "--output",
        default=os.environ.get("HEDGE_FUND_RESEARCH_OUTPUT", str(OUTPUT_FILE)),
        help="Output HTML path (default: /var/www/overview/hedge-fund-research.html)",
    )
    args = parser.parse_args()

    articles = load_articles()
    html_content = generate_html(articles)

    problems = _precheck(html_content, articles)
    if problems:
        print("ERROR: the new page failed its checks; the live page is left as it was:", file=sys.stderr)
        for line in problems:
            print(f"  ✗ {line}", file=sys.stderr)
        return PRECHECK_FAILED

    output_file = Path(args.output)
    gzip_path = publish_live(output_file, html_content)
    print(f"Written {len(html_content)} bytes to {output_file}")
    print(f"Gzipped: {gzip_path}")

    if not sync_docs_site(Path.home() / "docs-site", html_content):
        return DOCS_SYNC_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
