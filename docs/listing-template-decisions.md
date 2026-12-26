# Listing fetchers: template or hand-written

Every production source has a decision here. `listing_templates.py` drives the
ones marked TEMPLATE from a spec in `config/sources.json`; the rest keep their
hand-written function in `fetch_articles.py`.

A source moves only when `scripts/compare_fetchers.py` shows the template
returning exactly the same titles, urls and dates from the live site. Every
switched source keeps its hand-written function, so a rollback is one flag
(`listing_template_active`).

Two rules decided the close calls:

- **One source is a hack, two with the same shape is a knob.** Every knob in
  the template (`path_prefix`, `date_attr`, `wait_until`, `date_separator`,
  `sort`, field chains) has at least two users.
- **An A/B that agrees today is necessary, not sufficient.** Read the
  hand-written function for rules nothing triggers right now, and ask what
  losing them would do. Losing a rule that prevents *wrong data* is
  disqualifying; losing one that would make the fetch return *fewer or no*
  rows is not, because zero fetches already alert (per-source isolation,
  `SOURCE_BROKEN`).

`tests/test_template_decisions_doc.py` fails if this file and
`config/sources.json` disagree.

Both rules above used to depend on someone remembering them while looking at
a config file, which is not a mechanism. `scripts/template_census.py` counts
instead, monthly (cron `gmia-census`, 1st at 07:40 BJT), and says nothing
unless there is something to act on: a shape with no template type reaches
three hand-written sources, a source arrives with no `fetch_shape` declared
(auto-promote adds sources on its own, and each needs a decision and a row
here), a *shape* knob drops to one user, or a knob appears that is in
neither list in that script. Each hand-written source declares its shape in
`config/sources.json` as `fetch_shape` — declared, not guessed from the
code: a marker scan misread man-group (a case-sensitive "attestation") and
metlife-im (the word "sitemap" appears only in the comment explaining why
that approach was dropped).

Shapes with no template type today: `sitemap_plus_page` (2),
`card_list_plus_page` (2, the date is only on the article page),
`attestation` (2), `card_list_paginated` (1). Each is one source short of
being worth building.

## TEMPLATE — card_list (24)

| source | note |
| --- | --- |
| cambridge-associates | first migration |
| northleaf-capital | exposed the template's own word-fusing defect before switching |
| blue-owl-capital | `path_prefix` (PDF viewers on another path), `date_attr` |
| rothschild-co-am | `date_attr` |
| apollo-global-management | drops category, summary |
| natixis-im | `date_attr` on a custom element; its depth guard is covered by "no title, no row" (13 shallow links on the live page, none with a title div) |
| aberdeen | `wait_selector` |
| wellington | its hand-written fetcher was returning 10 rows with 6 distinct URLs; fixed first, then switched |
| pimco | `wait_until=domcontentloaded` |
| acadian-asset | month-granularity date stays in `date_raw`, which publish reads |
| troweprice | `date_separator` ("Date · Category"); U+00A0 in titles fixed on the hand-written side first |
| msci-research | `date_separator`, `date_part=after`. Reports "order differs" on about half of A/B runs: the site varies card order and serves exactly max_articles cards, so the set cannot change |
| muzinich | SSR `div.card` grid with title link and "Category \| Date" line: `date_separator` + `date_part=after`, `sort=date_desc`. Podcast cards are listed too; the content extractor refuses them (title-only) |
| fairtree | SSR resource-hub grid of `div.report-card`s, one full-card link + `h3` title; `path_prefix=/resource-hub/` keeps tag/author masks out. No date on the card (dates stay empty). Video/podcast cards (Macro Pulse, Equity Explorer) have no `div.right-content` and are refused by the extractor (title-only) |
| ariel-investments | SSR `.ar-listing-paged` grid of `a.article` cards (the card is the link), `.ar-article-title` + `.ar-article-date`; `path_prefix=/article/`, `sort=date_desc`. Listing is the `?tags=31` commentary filter |
| fiera-capital | WordPress /en/insights/ card grid (div.insight-inner, title link + .insight-date), one card per insight, plain SSR; the page carries only a lead, the body is the linked PDF, read by `_fetch_content_fiera_capital` (paced 20s per request: the site 429s after about five requests a minute) |
| doubleline | SSR WordPress /markets-insights/ grid of `div.insight-item` cards (`.item-title h4` + `.item-date span`), one card per post; `path_prefix=/markets-insights/`, `sort=date_desc`. Weekly Market Update pages carry only a ~250-char lead and the extractor refuses them (title-only). Template-only (auto-promoted 2026-11-22, no hand-written function) |
| polen-capital | SSR HubSpot /insights grid of `a.ih-featured__card` / `a.ih-card` links (the card is the link), `h2, h3` title, "Month YYYY · N min read" meta: `date_separator=·` + `date_part=before`; `path_prefix=/insights/`. Quarterly commentaries are dated "Q3 2026" (no day, `date` stays empty). Webinar pages hold only a subscribe box and the extractor refuses them (title-only). Template-only (auto-promoted 2026-11-24, no hand-written function) |
| partners-capital | SSR WordPress /insights/ grid of `a.insight-card` links (the card is the link), `.insight-card__title` + `.insight-card__date`; `path_prefix=/insights/`, `sort=date_desc`. "Inflections" notes carry the body on the page; reports carry a short lead plus a /wp-content/uploads/ PDF that the extractor reads when it opens with the title. Template-only (auto-promoted 2026-11-30, no hand-written function) |
| sculptor-capital | SSR /news/insights grid of `div.news-card` cards, `a.title` link + `span.date` (MM/DD/YYYY on the card), one card per piece, already newest-first. Written pieces (In Our View / What We See / Q&A) carry the body in `div.text-lg`; the short strategy videos hold a ~450-char blurb and are refused by the extractor (title-only), so `content_probe_top_n: 6` (the top 5 are videos). Template-only (auto-promoted 2026-12-04, no hand-written function) |
| calamos-investments | SSR /insights page of `div.media-body` cards, one `a` link + `p.literature-date` per piece, `sort=date_desc`; about five items (quarterly team outlooks plus the odd PDF paper). Blog posts carry the body in `div.wysiwyg-content` (fund disclosures `div.disclosures` dropped); PDF items go through the shared PDF-URL path. Template-only (auto-promoted 2026-12-12, no hand-written function) |
| aspect-capital | SSR /insight/ grid of `a.insight-panel` cards (the card is the link), `h2` title + `span.meta` date ("Nov. 30 2026"), `sort=date_desc`; about ten items. Card titles are cut with "…" on the listing. Pages carry only a lead: insight papers link a free /documents/ PDF under `#downloadForm`, which the extractor reads; press features and podcasts hosted elsewhere are refused (title-only). Template-only (auto-promoted 2026-12-18, no hand-written function) |
| tcw | Client-rendered /insights page filtered to the Article facet (`fetch: playwright`, `wait_selector=article span.tabular-nums`): `article` cards with an `a.hover\:underline` title link + `span.tabular-nums` date, `path_prefix=/insights/`, `sort=date_desc`; about six items. Article pages are SSR but behind an Imperva-style bot wall ("Pardon Our Interruption" to plain requests after a burst), so the extractor reads them in Playwright too: the body is the outermost `div.prose` blocks (disclaimer sections dropped); short press releases (~200 chars) are refused (title-only). Template-only (auto-promoted 2026-12-25, no hand-written function) |
| quantica-capital | SSR /en/publications page of `a[href^="/en/publication/"]` cards (the card is the link), `span.line-clamp-3` title + `span.hidden.lg\:inline-block` date, `path_prefix=/en/publication/`, `sort=date_desc`; ten Quarterly Insights issues. Each page holds a 2.6-4.3k-char abstract in `article.prose` and a "Download PDF" link to /publications/pdf/<YYYYQn>_QuanticaQuarterlyInsights.pdf (40-60k chars, opens with the title), which the extractor reads; the abstract is the fallback. Page is parsed from bytes (no charset header, requests would guess ISO-8859-1). Template-only (auto-promoted 2026-12-26, no hand-written function) |

## TEMPLATE — rss_feed (12)

| source | note |
| --- | --- |
| ark-invest | `categories` whitelist, `sort`; drops category, summary |
| amundi | ISO pubDate |
| verdad-capital | Mailchimp archive feed |
| loomis-sayles | `path_prefix`, `sort` |
| resonanz-capital | `sort` |
| fulcrum-asset-management | WordPress feed for the insights post type (`?post_type=insights`); `path_prefix`, `sort`. Template-only (auto-promoted 2026-10-24, no hand-written function) |
| bnp-paribas-am | WordPress feed of the en-au insights site (Front of mind / Portfolio perspectives / Forward thinking); every item is an article, dated pubDate, no filter needed. Template-only (auto-promoted 2026-10-31, no hand-written function). 2026-11-17: the site dropped `/financial-advisors/` from every path (old feed 404, old article URLs 301 to the new ones); feed moved to `/en-au/feed/` and the 20 stored rows were re-keyed to the new URLs |
| capital-fund-management | WordPress site feed `/feed/`, every item an insight post dated pubDate, no filter needed; podcast announcements are listed but the content fetcher refuses them (141 chars), so they stay title-only. Template-only (auto-promoted 2026-11-02, no hand-written function) |
| madison-investments | WordPress site feed `/feed/`, every item an Insights post dated pubDate (podcast episodes carry a full transcript in the page body), no filter needed; `sort`. Template-only (auto-promoted 2026-11-06, no hand-written function) |
| crescat-capital | WordPress category feed of the research letters (`/category/.../research-letter-performance-update-crescat-updates/feed/`), every item a letter dated pubDate, no filter needed; `sort`. The extractor cuts the contact block and disclosures that end every letter. Template-only (auto-promoted 2026-11-22, no hand-written function) |
| oakmark | WordPress category feed of the commentary posts (`/news-insights/category/commentary/feed/`): quarterly market commentaries and per-fund quarterly letters, every item dated pubDate, no filter needed. Template-only (auto-promoted 2026-11-27, no hand-written function) |
| gcm-grosvenor | WordPress site feed `/feed/` mixes press releases, events and "In the News" items with research (10 items, 5 research, checked 2026-12-03); the `categories` whitelist ("Investment Perspectives") keeps only the research pieces, dated pubDate; `sort`. Video pieces carry a ~400-char blurb and the extractor refuses them (title-only). Template-only (auto-promoted 2026-12-03, no hand-written function) |

## TEMPLATE — api_json (3)

| source | note |
| --- | --- |
| jpmam | AEM model.json |
| mfs-investment-management | Solr endpoint with params; entity-in-title fixed on the hand-written side first |
| rbc-bluebay | the insights page's own `/en/api/insights/` JSON (title, link, author.date), one call. Template-only (auto-promoted 2026-10-24, no hand-written function) |

## HAND-WRITTEN — the listing needs code (16)

| source | why |
| --- | --- |
| kkr | URL lives in a JSON blob in `data-cmp-data-layer`, plus an AEM path rewrite |
| bridgewater | the date is in the card's grandparent |
| brookfield | title from `aria-label`, date by regex over card text, links filtered by a path regex |
| capital-group | no card container; the title is found by climbing up to ten parents and scrubbing UI noise |
| cohen-steers | builds its own Playwright session and reads every article's JSON-LD date in-page to reuse the Cloudflare clearance cookie |
| de-shaw | title and URL recovered by regex from the card's mailto share link |
| lazard-am | `_canonical_lazard_url` rewrite, title from `aria-label` |
| partners-group | walks three pages; dd.mm.yyyy would be mis-read by parse_date |
| research-affiliates | title from an `img` alt, and the date is pulled by regex out of the anchor's mixed text |
| baillie-gifford | title from a `title` attribute — the only user a `title_attr` knob would have, since research-affiliates cannot move anyway |
| oaktree | external cards carry their target in `data-link` with `href="#"`, and audio and text versions of one memo are deduplicated by title |
| robeco | URL regex `/insights/\d{4}/\d{2}/`, dd-mm-yyyy dates |
| matthews-asia | **A/B agrees today.** Its fetcher rejoins titles split across an `h4` and the following `p`; two different pieces were once both stored as "China Innovation:". Losing it corrupts data silently |
| franklin-templeton | **A/B agrees today.** It requires a date so undated hub/collection tiles never become rows, and re-sorts by date. Neither is exercised right now |
| hamilton-lane | an api_json endpoint, but the tiles need code: "Chaptered" series hubs (Weekly Research Briefing, annual overviews) are flattened into their `ChapteredArticles` and the hub itself dropped, and Video / Podcast / "Report/Premium Content" tiles are skipped. The api_json template has no knob for either; without them hubs and text-less tiles would become rows |
| eagle-capital | `card_list` on `/archive-letters` keeps only 2 rows: 13 of 15 `a.fk-letters-card` link straight to off-host PDFs on the Webflow CDN, so the fetcher maps each PDF file name to its on-site `/letter/<slug>` page (kept only if sitemap.xml lists it), and turns the "Q3 2026" labels parse_date cannot read into quarter-end dates. Auto-promoted 2026-11-27 |

## HAND-WRITTEN — the source is a different kind of thing (9)

| source | why |
| --- | --- |
| man-group | attestation form |
| aqr | attestation form |
| gmo | scrapes its own API endpoint out of a `data-endpoint` attribute first |
| gsam | builds `gsam_summary` by joining two fields, and `fetch_content` reads it — the one extra listing field with a consumer |
| metlife-im | rewrites AEM repository paths into public URLs, sends two disclaimer cookies |
| principal-am | scavenges a live Coveo bearer token from a browser session, then POSTs |
| janus-henderson | the index carries no dates; each article page must be opened for one |
| ares-management | sitemap + per-article fetch |
| goehring-rozencwajg | sitemap + per-article fetch |

A `sitemap` type was considered for the last two and not built: what they
share (fetch the sitemap, filter locs, sort by lastmod) is thin, and what
differs (title chain, site-suffix stripping, JSON-LD vs a page selector for
the date) is most of both functions. Revisit if a third one appears.
