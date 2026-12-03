"""Unit tests for publish.py — Stage 4 HTML dashboard."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

import os

import publish as publish_mod
from publish import BADGE_COLORS, generate_html, publish_html

BJT = timezone(timedelta(hours=8))


def _date_str(days_ago: int) -> str:
    """Return an ISO date string for `days_ago` days before today (BJT)."""
    return (datetime.now(BJT) - timedelta(days=days_ago)).strftime("%Y-%m-%d")

# --- Sample data ---

# Dates are relative, not literal: fixed dates silently cross the RECENT_DAYS
# boundary as the calendar advances, which is exactly what broke these tests on
# 2026-08-10 when older articles stopped being rendered into the initial DOM.
SAMPLE_ARTICLES = [
    {
        "id": "aaa111",
        "source_id": "man-group",
        "source_name": "Man",
        "title": "AI Boom or Bust?",
        "url": "https://man.com/ai-boom",
        "date": _date_str(8),
        "summarized": True,
        "summary_en": "Man Group analyzes AI investment cycle risks.",
        "summary_zh": "Man Group分析了AI投资周期的风险。",
        "key_takeaway_en": "AI valuations face mean reversion risk.",
        "key_takeaway_zh": "AI估值面临均值回归风险。",
        "themes": ["AI/Tech", "Equities/Value"],
    },
    {
        "id": "bbb222",
        "source_id": "bridgewater",
        "source_name": "Bridgewater",
        "title": "Global Macro Outlook Q2",
        "url": "https://bridgewater.com/macro-q2",
        "date": _date_str(12),
        "summarized": False,
    },
    {
        "id": "ccc333",
        "source_id": "gmo",
        "source_name": "GMO",
        "title": "Value in Emerging Markets",
        "url": "https://gmo.com/em-value",
        "date": _date_str(5),
        "summarized": True,
        "summary_en": "GMO makes the case for EM value stocks.",
        "summary_zh": "GMO论证了新兴市场价值股的投资理由。",
        "key_takeaway_en": "EM value is historically cheap.",
        "key_takeaway_zh": "新兴市场价值股处于历史低位。",
        "themes": ["China/EM", "Equities/Value"],
    },
]


class TestHtmlOutputValid:
    def test_html_output_valid(self) -> None:
        result = generate_html(SAMPLE_ARTICLES)
        assert "<html" in result
        assert "<body" in result  # may carry classes (e.g. hide-older)
        assert "</html>" in result
        assert "<!DOCTYPE html>" in result
        assert "Bulletin Feed" in result
        assert "Funds" in result
        assert "Themes" in result


class TestBilingualContent:
    def test_bilingual_content_present(self) -> None:
        # Use a recent date: publish.py excludes the analysis BODY (summary) of
        # articles older than RECENT_DAYS (90) from the lazy-hydration JSON island
        # to keep initial parse cost flat (inline takeaways still render at any
        # age). SAMPLE_ARTICLES carries hard-coded 2026-03 dates that have since
        # aged past 90d, which would drop the summary from the HTML — so date the
        # article relative to "now" to exercise the full bilingual body + takeaway.
        article = {**SAMPLE_ARTICLES[0], "date": _date_str(2)}
        result = generate_html([article])
        assert "AI valuations face mean reversion risk." in result  # key_takeaway_en (inline)
        assert "Man Group analyzes AI investment cycle risks." in result  # summary_en (island)
        assert "AI估值面临均值回归风险。" in result  # key_takeaway_zh (inline)
        assert "Man Group分析了AI投资周期的风险。" in result  # summary_zh (island)


class TestTimelineSorted:
    def test_timeline_sorted_by_date(self) -> None:
        result = generate_html(SAMPLE_ARTICLES)
        # GMO 2026-03-30 should appear before Man 2026-03-28
        pos_gmo = result.index("Value in Emerging Markets")
        pos_man = result.index("AI Boom or Bust?")
        assert pos_gmo < pos_man, "Newer article (GMO 03-30) should appear before older (Man 03-28)"


class TestBadgeColors:
    def test_badge_colors_cover_all_production_sources(self) -> None:
        """Every source in sources.json should have an explicit badge color.

        Missing entries fall back to gray (#8b949e), which is not a failure
        but a visual regression signal. This test is kept non-fatal by
        asserting on the contract rather than an exact set.
        """
        import json as _json
        from pathlib import Path as _Path
        config = _json.loads(
            (_Path(__file__).resolve().parent.parent / "config" / "sources.json").read_text()
        )
        source_ids = {s["id"] for s in config["sources"]}
        missing = sorted(source_ids - set(BADGE_COLORS))
        assert not missing, (
            f"Sources without an explicit BADGE_COLORS entry: {missing}. "
            f"Add a color (fallback is gray #8b949e, not a hard failure)."
        )


class TestIndexOnly:
    def test_bridgewater_index_only(self) -> None:
        result = generate_html(SAMPLE_ARTICLES)
        assert 'class="index-chip">Index</span>' in result


class TestTagsView:
    """2026-10-08: the Themes view (one primary theme per article) became a
    Tags view over the 41-tag taxonomy, filtered by intersection."""
    TAGGED = dict(SAMPLE_ARTICLES[0], id="tg1", tags=["research", "us", "equities", "ai_tech", "no_such_tag"])

    def test_cards_carry_clickable_chips_type_first_and_unknown_ids_skipped(self) -> None:
        import re
        html = generate_html([self.TAGGED])
        card = html[html.index('id="a-tg1"'):]
        chips = re.findall(r'class="tv-chip[^"]*" data-tag="([^"]+)"', card[:card.index("</article>")])
        assert chips == ["research", "us", "equities", "ai_tech"]
        assert "AI &amp; technology" in card and "AI 与科技" in card

    def test_pool_articles_carry_their_known_tags(self) -> None:
        import re
        tag = re.search(r'<article[^>]*id="a-tg1"[^>]*>', generate_html([self.TAGGED])).group(0)
        assert 'data-tags="research us equities ai_tech"' in tag

    def test_an_untagged_article_has_no_chips(self) -> None:
        html = generate_html([dict(SAMPLE_ARTICLES[1])])
        card = html[html.index('id="a-bbb222"'):]
        assert 'data-tags=""' in card[:400] and "tv-chip" not in card[:card.index("</article>")]

    def test_the_rail_lists_all_41_tags_and_the_tags_view_is_the_default(self) -> None:
        import json, re
        html = generate_html([self.TAGGED])
        data = json.loads(re.search(r'<script type="application/json" id="taxonomy-data">(.*?)</script>', html, re.S).group(1))
        assert [g["key"] for g in data["groups"]] == ["article_type", "regions", "assets", "topics", "methods"]
        assert sum(len(g["tags"]) for g in data["groups"]) == 41
        assert '<div class="view-panel active" id="view-tags">' in html
        assert 'data-view="tags"' in html and "populateViewFromPool('tags')" in html

    def test_no_theme_section_or_filter_is_left(self) -> None:
        html = generate_html(SAMPLE_ARTICLES)
        for gone in ("filter-pill\"", "data-themes=", 'id="view-themes"', "filterSingleTheme(", "theme-group\""):
            assert gone not in html, gone


class TestBulletinLayout:
    def test_summary_is_in_collapsible_panel(self) -> None:
        result = generate_html(SAMPLE_ARTICLES)
        assert 'class="summary-panel"' in result
        assert 'class="row-toggle"' in result

    def test_sidebar_fund_panels_present(self) -> None:
        result = generate_html(SAMPLE_ARTICLES)
        assert 'class="fund-panel"' in result
        assert "tracked" in result


class TestEmptyArticles:
    def test_empty_articles_graceful(self) -> None:
        result = generate_html([])
        assert "<html" in result
        assert "</html>" in result
        assert "0 articles" in result


class TestPublishHtml:
    def test_writes_html_and_gzip(self, preview_dir) -> None:
        output = preview_dir / "dashboard.html"
        gzip_path = publish_html(output, "<html>ok</html>")

        assert output.read_text(encoding="utf-8") == "<html>ok</html>"
        assert gzip_path == Path(str(output) + ".gz")
        assert gzip_path.exists()


class TestArticlePool:
    """After the size-reduction refactor, each article card is rendered exactly once
    in a hidden #article-pool; view containers reference articles by id so JS can
    move/return article DOM nodes on view switch."""

    def test_each_article_rendered_exactly_once(self) -> None:
        """Each article's id appears exactly once as an <article> element."""
        result = generate_html(SAMPLE_ARTICLES)
        for a in SAMPLE_ARTICLES:
            occurrences = result.count(f'id="a-{a["id"]}"')
            assert occurrences == 1, (
                f"Article {a['id']} rendered {occurrences} times, expected 1"
            )

    def test_pool_is_hidden_by_default(self) -> None:
        """The article pool itself is display:none (articles move out via JS)."""
        result = generate_html(SAMPLE_ARTICLES)
        assert 'id="article-pool"' in result
        import re
        pool_tag = re.search(r'<div[^>]*id="article-pool"[^>]*>', result)
        assert pool_tag is not None, "article-pool container missing"
        assert 'display:none' in pool_tag.group(0).replace(' ', ''), (
            f"article-pool tag missing display:none — got: {pool_tag.group(0)}"
        )

    def test_pool_articles_carry_filter_data_attributes(self) -> None:
        """Each pool article carries data-source-id and data-date so
        view-switching JS can move the right articles into the right views
        (data-tags: TestTagsView)."""
        result = generate_html(SAMPLE_ARTICLES)
        import re
        tag = re.search(r'<article[^>]*id="a-aaa111"[^>]*>', result)
        assert tag is not None, "Pool article aaa111 missing"
        tag_str = tag.group(0)
        assert 'data-source-id="man-group"' in tag_str
        assert f'data-date="{_date_str(8)}"' in tag_str

    def test_theme_clusters_reference_article_ids(self) -> None:
        """Themes view clusters carry data-article-ids referencing pool items
        instead of inlining the full article HTML."""
        result = generate_html(SAMPLE_ARTICLES)
        import re
        containers = re.findall(
            r'<div class="cluster-articles"[^>]*data-article-ids="([^"]*)"',
            result,
        )
        assert len(containers) > 0, (
            "Themes view should emit cluster-articles containers with "
            "data-article-ids attributes"
        )
        all_ids = set()
        for c in containers:
            all_ids.update(c.split())
        for a in SAMPLE_ARTICLES:
            if a.get("summarized") and a.get("themes"):
                assert a["id"] in all_ids, (
                    f"Article {a['id']} not referenced by any cluster container"
                )

    def test_funds_view_references_article_ids(self) -> None:
        """Funds view containers also reference pool articles by id."""
        result = generate_html(SAMPLE_ARTICLES)
        import re
        fund_containers = re.findall(
            r'<section class="cluster fund-section"[^>]*data-source-id="([^"]+)"[\s\S]*?'
            r'<div class="cluster-articles"[^>]*data-article-ids="([^"]*)"',
            result,
        )
        assert len(fund_containers) > 0, (
            "Funds view should emit fund-section containers with "
            "data-source-id and data-article-ids"
        )
        seen_sources = {src for src, _ in fund_containers}
        for a in SAMPLE_ARTICLES:
            assert a["source_id"] in seen_sources, (
                f"Fund {a['source_id']} has no fund-section container"
            )

    def test_timeline_wrap_is_empty_container(self) -> None:
        """Timeline view contains an empty .timeline-wrap (articles injected by JS)."""
        result = generate_html(SAMPLE_ARTICLES)
        import re
        m = re.search(
            r'<div class="timeline-wrap"[^>]*>([\s\S]*?)</div>',
            result,
        )
        assert m is not None, "timeline-wrap missing"
        inner = m.group(1)
        assert '<article' not in inner, (
            "Timeline wrap should start empty — articles are moved in by JS on "
            f"view switch. Found article tag inside: {inner[:200]}"
        )

    def test_pool_articles_carry_data_seq_in_global_date_order(self) -> None:
        """Each pool article carries data-seq = its position in the global
        date-descending order, so the timeline view can restore chronological
        order no matter how theme/fund hydration has shuffled the pool DOM."""
        result = generate_html(SAMPLE_ARTICLES)
        import re
        seqs = {}
        for m in re.finditer(
            r'<article id="a-([^"]+)" class="pool-article"[^>]*data-seq="(\d+)"',
            result,
        ):
            seqs[m.group(1)] = int(m.group(2))
        assert set(seqs) == {a["id"] for a in SAMPLE_ARTICLES}, (
            f"Every pool article needs a data-seq attribute — got {seqs}"
        )
        # Date-descending: ccc333 (03-30) < aaa111 (03-28) < bbb222 (03-25)
        assert seqs["ccc333"] < seqs["aaa111"] < seqs["bbb222"], (
            f"data-seq must follow global date-descending order, got {seqs}"
        )

    def test_timeline_populate_sorts_pool_by_seq(self) -> None:
        """The timeline branch of populateViewFromPool must sort pool articles
        by data-seq before appending — pool DOM order is scrambled after any
        themes/funds hydration (returnArticlesToPool appends in document order),
        so appending unsorted breaks the chronological feed."""
        result = generate_html(SAMPLE_ARTICLES)
        timeline_branch = result.split("if (viewName === 'timeline')")[1] \
                                .split("else if")[0]
        assert "dataset.seq" in timeline_branch and ".sort(" in timeline_branch, (
            "Timeline populate must sort articles by dataset.seq — relying on "
            "pool DOM order regresses to fund/theme-grouped output"
        )


class TestFundDistributionChart:
    """The Funds view opens with a compact horizontal bar chart showing how many
    articles each fund has — pure CSS, no JS dependency."""

    SKEWED_ARTICLES = [
        {"id": "m1", "source_id": "man-group", "source_name": "Man", "title": "A", "url": "u", "date": _date_str(23), "summarized": False},
        {"id": "m2", "source_id": "man-group", "source_name": "Man", "title": "B", "url": "u", "date": _date_str(22), "summarized": False},
        {"id": "m3", "source_id": "man-group", "source_name": "Man", "title": "C", "url": "u", "date": _date_str(21), "summarized": False},
        {"id": "m4", "source_id": "man-group", "source_name": "Man", "title": "D", "url": "u", "date": _date_str(20), "summarized": False},
        {"id": "b1", "source_id": "bridgewater", "source_name": "Bridgewater", "title": "E", "url": "u", "date": _date_str(23), "summarized": False},
        {"id": "b2", "source_id": "bridgewater", "source_name": "Bridgewater", "title": "F", "url": "u", "date": _date_str(22), "summarized": False},
        {"id": "g1", "source_id": "gmo", "source_name": "GMO", "title": "G", "url": "u", "date": _date_str(23), "summarized": False},
    ]

    def test_distribution_container_present(self) -> None:
        result = generate_html(self.SKEWED_ARTICLES)
        assert 'class="fund-distribution"' in result, (
            "Funds view should include a .fund-distribution chart container"
        )

    def test_row_per_fund_with_articles(self) -> None:
        """Each fund with >=1 article gets a .fund-dist-row."""
        result = generate_html(self.SKEWED_ARTICLES)
        import re
        rows = re.findall(
            r'<div class="fund-dist-row"[^>]*data-source-id="([^"]+)"',
            result,
        )
        assert set(rows) == {"man-group", "bridgewater", "gmo"}, (
            f"Expected rows for man-group/bridgewater/gmo, got {rows}"
        )

    def test_counts_displayed_in_rows(self) -> None:
        """Each row displays the article count in a .fund-dist-count span."""
        result = generate_html(self.SKEWED_ARTICLES)
        import re
        for sid, expected_count in [("man-group", 4), ("bridgewater", 2), ("gmo", 1)]:
            m = re.search(
                rf'<div class="fund-dist-row"[^>]*data-source-id="{sid}"[\s\S]*?'
                rf'<span class="fund-dist-count"[^>]*>(\d+)</span>',
                result,
            )
            assert m is not None, f"No count span found for {sid}"
            assert int(m.group(1)) == expected_count, (
                f"{sid}: expected count {expected_count}, got {m.group(1)}"
            )

    def test_bar_width_proportional_to_max(self) -> None:
        """The top fund's bar is 100%; others are (count/max)*100%."""
        result = generate_html(self.SKEWED_ARTICLES)
        import re
        m_top = re.search(
            r'<div class="fund-dist-row"[^>]*data-source-id="man-group"[\s\S]*?'
            r'<div class="fund-dist-bar"[^>]*style="[^"]*width:\s*([\d.]+)%',
            result,
        )
        assert m_top is not None, "man-group bar not found"
        assert float(m_top.group(1)) == 100.0, (
            f"Top fund bar should be 100%, got {m_top.group(1)}%"
        )
        m_mid = re.search(
            r'<div class="fund-dist-row"[^>]*data-source-id="bridgewater"[\s\S]*?'
            r'<div class="fund-dist-bar"[^>]*style="[^"]*width:\s*([\d.]+)%',
            result,
        )
        assert m_mid is not None, "bridgewater bar not found"
        assert 49.0 <= float(m_mid.group(1)) <= 51.0, (
            f"bridgewater bar should be ~50%, got {m_mid.group(1)}%"
        )


class TestOlderArticleFolding:
    """UI folds articles older than RECENT_DAYS (90d) by default. Pool articles
    carry data-age="recent"|"older"; body starts with class hide-older; a toolbar
    button reveals older articles when present. Older articles' LLM analysis
    bodies are also excluded from the inline JSON island to keep parse cost flat
    (2026-05-29 — tightened from 180d to 90d for perf)."""

    # Articles spanning recent (≤90d) and older (>90d) buckets.
    # Dates computed dynamically to keep tests stable across calendar drift.
    MIXED_ARTICLES = [
        {  # Recent — well inside 90d window
            "id": "rec1", "source_id": "man-group", "source_name": "Man",
            "title": "Recent Macro Note", "url": "https://man.com/recent",
            "date": _date_str(30), "summarized": True,
            "summary_en": "Recent macro analysis.", "summary_zh": "近期宏观分析。",
            "key_takeaway_en": "Macro tailwinds.", "key_takeaway_zh": "宏观顺风。",
            "themes": ["Macro/Rates"],
        },
        {  # Recent — close to 90d boundary (89d ago, should still be recent)
            "id": "rec2", "source_id": "bridgewater", "source_name": "Bridgewater",
            "title": "Boundary Recent", "url": "https://bridgewater.com/boundary",
            "date": _date_str(89), "summarized": False,
        },
        {  # Older — just past 90d boundary (91d ago)
            "id": "old1", "source_id": "gmo", "source_name": "GMO",
            "title": "Just Over Boundary", "url": "https://gmo.com/just-over",
            "date": _date_str(91), "summarized": True,
            "summary_en": "Older but still relevant.", "summary_zh": "较旧但仍相关。",
            "key_takeaway_en": "Long-term thesis.", "key_takeaway_zh": "长期论点。",
            "themes": ["Equities/Value"],
        },
        {  # Older — way out (1 year ago)
            "id": "old2", "source_id": "ark-invest", "source_name": "ARK",
            "title": "Year Old Report", "url": "https://ark.com/year-old",
            "date": _date_str(365), "summarized": False,
        },
    ]

    ALL_RECENT_ARTICLES = [
        {"id": "r1", "source_id": "man-group", "source_name": "Man",
         "title": "Fresh A", "url": "u", "date": _date_str(10), "summarized": False},
        {"id": "r2", "source_id": "gmo", "source_name": "GMO",
         "title": "Fresh B", "url": "u", "date": _date_str(60), "summarized": False},
    ]

    def test_recent_article_has_data_age_recent(self) -> None:
        result = generate_html(self.MIXED_ARTICLES)
        import re
        for aid in ("rec1", "rec2"):
            tag = re.search(rf'<article[^>]*id="a-{aid}"[^>]*>', result)
            assert tag is not None, f"pool article {aid} missing"
            assert 'data-age="recent"' in tag.group(0), (
                f"{aid} should be tagged data-age=recent (it's ≤90d), got: {tag.group(0)}"
            )

    def test_older_article_has_data_age_older(self) -> None:
        """Older articles keep data-age="older", but since 2026-08-10 they live
        in the #older-articles-data island rather than the initial DOM, so the
        markup is asserted there."""
        result = generate_html(self.MIXED_ARTICLES)
        import re
        island = result.split('id="older-articles-data">', 1)[1].split("</script>", 1)[0]
        for aid in ("old1", "old2"):
            tag = re.search(rf'<article[^>]*id=\\"a-{aid}\\"[^>]*>', island) \
                or re.search(rf'<article[^>]*id="a-{aid}"[^>]*>', island)
            assert tag, f"{aid} missing from the deferred-articles island"
            # This article's own tag, not anywhere in the island (code review 2026-10-12).
            assert re.search(r'data-age=\\?"older\\?"', tag.group(0)), (
                f"{aid} should still carry data-age=older inside the island"
            )
            assert f'id="a-{aid}"' not in result.split('id="older-articles-data"')[0], (
                f"{aid} must not be in the initial DOM any more"
            )

    def test_90d_boundary_inclusive(self) -> None:
        """Articles dated exactly 90 days ago count as recent (>= cutoff)."""
        articles = [
            {"id": "edge", "source_id": "man-group", "source_name": "Man",
             "title": "Edge", "url": "u", "date": _date_str(90), "summarized": False},
        ]
        result = generate_html(articles)
        import re
        tag = re.search(r'<article[^>]*id="a-edge"[^>]*>', result)
        assert tag is not None
        assert 'data-age="recent"' in tag.group(0), (
            f"Article exactly 90d old should be recent (inclusive boundary), got: {tag.group(0)}"
        )

    def test_older_article_details_excluded_from_json_island(self) -> None:
        """Articles >RECENT_DAYS have their LLM analysis bodies excluded from the
        inline JSON island. The <article> shell still renders (so 'Show older'
        reveals title + source link), but bodies don't add parse cost upfront.

        old1 is summarized + has body text "Older but still relevant." — this
        text must NOT appear anywhere in the rendered HTML, because the article
        was excluded from the JSON island."""
        import json, re
        result = generate_html(self.MIXED_ARTICLES)

        # rec1 (≤90d summarized) MUST be in JSON island
        m = re.search(r'<script[^>]*id="article-details-data"[^>]*>(.*?)</script>',
                      result, re.S)
        assert m, "JSON island must be present"
        inline = json.loads(m.group(1))
        assert "a-rec1" in inline, \
            f"recent summarized article should be in JSON island, got keys: {list(inline)}"

        # old1 (>90d summarized) MUST NOT be in JSON island
        assert "a-old1" not in inline, \
            f"older summarized article should be excluded, got keys: {list(inline)}"

        # And old1's body text must not appear anywhere in HTML
        assert "Older but still relevant." not in result, (
            "Older article body should be entirely absent from HTML"
        )
        # But old1's <article> shell must still ship — since 2026-08-10 inside the
        # deferred island (JSON-escaped), which "Show older" injects on demand.
        older_island = result.split('id="older-articles-data">', 1)[1].split("</script>", 1)[0]
        assert "a-old1" in older_island, (
            "older article shell must ship in the deferred island so Show older can inject it"
        )

    def test_js_renders_older_notice_when_details_missing(self) -> None:
        """JS hydrate function falls back to a bilingual 'see source above' notice
        when the JSON island has no entry for an article (older case). Verify the
        notice text appears in the JS template (the older-notice class is the marker)."""
        result = generate_html(self.MIXED_ARTICLES)
        assert "older-notice" in result, \
            "JS hydrate fallback (older-notice class) must be present in JS template"
        assert "Older article — see source link above" in result
        assert "请查看上方源链接" in result

    def test_unknown_date_defaults_to_recent(self) -> None:
        """Missing/empty date field — fall back to 'recent' so data isn't silently hidden."""
        articles = [
            {"id": "nodate", "source_id": "man-group", "source_name": "Man",
             "title": "No Date", "url": "u", "date": "", "summarized": False},
        ]
        result = generate_html(articles)
        import re
        tag = re.search(r'<article[^>]*id="a-nodate"[^>]*>', result)
        assert tag is not None
        assert 'data-age="recent"' in tag.group(0), (
            "Articles without a parseable date should default to 'recent' "
            "(safer: visible by default, not silently folded)"
        )

    def test_body_has_hide_older_class_by_default(self) -> None:
        """Body element carries `hide-older` class on initial render so CSS
        folds older articles by default."""
        result = generate_html(self.MIXED_ARTICLES)
        import re
        body_tag = re.search(r'<body[^>]*>', result)
        assert body_tag is not None, "body tag missing"
        assert 'hide-older' in body_tag.group(0), (
            f"body should start with class hide-older, got: {body_tag.group(0)}"
        )

    def test_hide_older_css_rule_present(self) -> None:
        """CSS hides data-age=older articles when body has hide-older class."""
        result = generate_html(self.MIXED_ARTICLES)
        # Normalize whitespace for robust matching
        compact = " ".join(result.split())
        assert 'body.hide-older' in compact, "missing body.hide-older CSS scope"
        assert 'data-age="older"' in compact or "data-age='older'" in compact

    def test_show_older_toggle_button_rendered_when_older_exist(self) -> None:
        """Toolbar shows a toggle button when there are older articles."""
        result = generate_html(self.MIXED_ARTICLES)
        import re
        btn = re.search(
            r'<button[^>]*id="btn-show-older"[^>]*>([\s\S]*?)</button>',
            result,
        )
        assert btn is not None, "btn-show-older button missing when 2 older articles exist"
        body = btn.group(1)
        assert "(2)" in body, (
            f"button body should display older count (2), got: {body!r}"
        )
        # Bilingual labels expected (lang-en/lang-zh spans toggle visibility via toggleLang).
        assert "Show older" in body, f"missing English label, got: {body!r}"
        assert "显示更旧" in body, f"missing Chinese label, got: {body!r}"

    def test_no_toggle_button_when_all_recent(self) -> None:
        """When 0 older articles exist, the toggle button is suppressed."""
        result = generate_html(self.ALL_RECENT_ARTICLES)
        assert 'id="btn-show-older"' not in result, (
            "button must not appear when there are no older articles"
        )

    def test_toggle_button_wires_to_toggleOlder(self) -> None:
        """Button onclick (or addEventListener target) names toggleOlder."""
        result = generate_html(self.MIXED_ARTICLES)
        assert 'toggleOlder' in result, (
            "publish.py must emit a toggleOlder() JS handler for the button"
        )


# --- Audit fixes 2026-08-10 (docs page audit) ---------------------------------

class TestMonthOnlyDates:
    """Month-granularity dates must not be rendered as a specific future day.

    fetch_articles.parse_date deliberately normalises "Aug 2026" to the LAST day
    of the month so staleness checks don't penalise month-granularity publishers
    ~30 days early. That is right for the backend, but the dashboard was showing
    the normalised value verbatim, so on 2026-08-10 the top of the page read
    "2026-08-31" — three weeks in the future. date_raw carries the original.
    """

    def _article(self, **over):
        a = {
            "id": "m1", "source_id": "man-group", "source_name": "Man",
            "title": "Portable Alpha", "url": "https://man.com/pa",
            "date": "2026-08-31", "date_raw": "Aug 2026", "summarized": False,
        }
        a.update(over)
        return a

    def test_month_only_date_shows_raw_not_normalised_day(self):
        html = generate_html([self._article()])
        assert "Aug 2026" in html, "should surface the original month-granularity label"
        assert ">2026-08-31<" not in html, "must not render the month-end normalised day"

    def test_day_precision_date_still_renders_iso(self):
        html = generate_html([self._article(date="2026-08-04", date_raw="August 4, 2026")])
        assert "2026-08-04" in html

    def test_missing_date_raw_falls_back_to_iso(self):
        a = self._article()
        del a["date_raw"]
        html = generate_html([a])
        assert "2026-08-31" in html, "without date_raw there is nothing better to show"


class TestNewThisWeekBounds:
    """`new this week` counted `date >= week_ago` with no upper bound, so the
    month-end normalised articles above inflated it (46 shown vs 41 real)."""

    def test_future_dated_articles_are_not_counted_as_new(self):
        future = (datetime.now(BJT) + timedelta(days=21)).strftime("%Y-%m-%d")
        arts = [
            {"id": "f1", "source_id": "man-group", "source_name": "Man", "title": "Future",
             "url": "https://man.com/f", "date": future, "date_raw": "Aug 2026", "summarized": False},
            {"id": "r1", "source_id": "man-group", "source_name": "Man", "title": "Recent",
             "url": "https://man.com/r", "date": _date_str(2), "summarized": False},
        ]
        html = generate_html(arts)
        assert 'data-stat="published-week">1<' in html, "only the genuinely recent article counts"


class TestUnregisteredSourcesFiltered:
    """Sources dropped from sources.json (e.g. pgim, demoted 2026-07) kept their
    historical articles on the page, so the header said 39 funds while 40 were
    actually displayed."""

    def test_article_from_unknown_source_is_not_rendered(self):
        arts = [
            {"id": "k1", "source_id": "man-group", "source_name": "Man", "title": "Known",
             "url": "https://man.com/k", "date": _date_str(1), "summarized": False},
            {"id": "u1", "source_id": "pgim", "source_name": "PGIM", "title": "Retired Source",
             "url": "https://pgim.com/u", "date": _date_str(1), "summarized": False},
        ]
        html = generate_html(arts)
        assert "Known" in html
        assert "Retired Source" not in html, "demoted source must not appear on the page"


class TestOlderArticlesLazyLoaded:
    """Articles past RECENT_DAYS must not be in the initial DOM.

    They were rendered in full and merely hidden with `display:none`, so the
    browser still parsed and built every node — 409 of 1074 articles (~17k DOM
    nodes) for content nobody had asked to see. They now ship as HTML strings in
    a JSON island and are injected on first "Show older" click.
    """

    def _arts(self):
        return [
            {"id": "recent1", "source_id": "man-group", "source_name": "Man",
             "title": "Recent Piece", "url": "https://man.com/r",
             "date": _date_str(5), "summarized": False},
            {"id": "old1", "source_id": "man-group", "source_name": "Man",
             "title": "Ancient Piece", "url": "https://man.com/o",
             "date": _date_str(400), "summarized": False},
        ]

    def test_older_article_not_in_initial_pool(self):
        html = generate_html(self._arts())
        import re
        # Only the <article> cards matter here; the compact table and fund list
        # still render every article server-side (deliberately out of scope).
        initial = html.split('id="older-articles-data"')[0]
        cards = "".join(re.findall(r"<article\b.*?</article>", initial, re.S))
        assert "Recent Piece" in cards
        assert "Ancient Piece" not in cards, "older article must not be an <article> in the initial DOM"

    def test_older_article_present_in_data_island(self):
        html = generate_html(self._arts())
        assert 'id="older-articles-data"' in html, "island holding deferred articles must exist"
        island = html.split('id="older-articles-data">', 1)[1].split("</script>", 1)[0]
        assert "Ancient Piece" in island
        assert "Recent Piece" not in island

    def test_no_island_when_nothing_is_old(self):
        html = generate_html([self._arts()[0]])
        assert 'id="older-articles-data"' not in html

    def test_toggle_injects_before_revealing(self):
        html = generate_html(self._arts())
        assert "older-articles-data" in html
        # the toggle must consult the island, not just flip a CSS class
        assert "ensureOlderLoaded" in html


class TestSidebarFundCountIsNotTheDisplaySlice:
    """"N tracked" must count the fund's articles, not the five it shows.

    Live on the page 2026-09-10: all 42 fund panels read "5 tracked", including
    man-group's, which has 50 articles. The sidebar deliberately lists only the
    five most recent (`fund_all.get(sid, [])[:5]`), and both the tracked count
    and the analyzed count were taken from that slice — a count computed after
    the step that throws the data away.

    Dates are relative for the reason the file header gives: a literal date
    silently crosses the RECENT_DAYS boundary as the calendar advances.
    """

    def _fund(self, n: int) -> list[dict]:
        return [{
            "id": f"a{i}", "source_id": "aqr", "source_name": "AQR",
            "title": f"Article {i}", "url": f"https://aqr.com/{i}",
            "date": _date_str(i), "summarized": True,
            "summary_en": "s", "summary_zh": "摘要", "themes": ["Quant/Factor"],
            "key_takeaway_en": "k", "key_takeaway_zh": "要",
        } for i in range(n)]

    def test_a_fund_with_more_than_five_articles_reports_all_of_them(self):
        html = generate_html(self._fund(12))
        assert '<span class="fund-count">12 tracked</span>' in html, (
            "the sidebar reported the size of its own display slice")

    def test_the_analyzed_count_is_not_capped_by_the_slice_either(self):
        html = generate_html(self._fund(12))
        assert "<span>12 analyzed</span>" in html

    def test_a_fund_with_fewer_than_five_is_unchanged(self):
        html = generate_html(self._fund(3))
        assert '<span class="fund-count">3 tracked</span>' in html

    def test_the_sidebar_still_lists_only_five(self):
        # The slice itself is deliberate — this pins that the fix did not turn
        # the panel into a 50-item list.
        html = generate_html(self._fund(12))
        # Locate AQR's panel by name: panels render for every configured
        # source in order, so panel[0] is whichever fund sorts first (and has
        # no articles in this fixture).
        panel = html.split("<h3>AQR Capital Management</h3>", 1)[1].split("</section>", 1)[0]
        assert panel.count("<li>") == 5


class TestLatestDateIsShownAsPublished:
    """"Latest" must show what the source published, not the sort key.

    Live on the page 2026-09-11: three funds read "Latest: 2026-09-30" — 19
    days in the future — and one read "Latest: None".

    Month-granularity dates ("Sep 2026") are normalised upstream to the
    month's LAST day so staleness checks don't fire ~30 days early; that is
    deliberate and `_display_date` exists precisely to undo it for the reader.
    Its own docstring records the same bug being fixed once already ("on
    2026-08-10 the page led with 2026-08-31"). Both Latest fields were still
    rendering the raw sort key, so the Timeline row showed "Sep 2026" while
    the Funds view showed "2026-09-30" for the same article.

    "None" is a different slip: `.get("date", "n/a")` only returns the default
    when the key is ABSENT, and 23 rows carry the key with value null.
    """

    def _article(self, **over):
        a = {"id": "x1", "source_id": "aqr", "source_name": "AQR",
             "title": "T", "url": "https://aqr.com/1", "date": _date_str(1),
             "summarized": True, "summary_en": "s", "summary_zh": "摘",
             "themes": ["Quant/Factor"], "key_takeaway_en": "k", "key_takeaway_zh": "要"}
        a.update(over)
        return a

    def _latest_labels(self, html: str) -> list[str]:
        import re
        return (re.findall(r'Latest: ([^<]*)', html) + re.findall(r'<span>Latest ([^<]*)</span>', html))

    def test_a_month_only_date_shows_the_month_not_a_future_day(self):
        # date_raw is the label the source actually published.
        art = self._article(date="2026-09-30", date_raw="Sep 2026")
        labels = self._latest_labels(generate_html([art]))
        assert "Sep 2026" in labels, labels
        assert "2026-09-30" not in labels, (
            "a month-granularity article was dated to the last day of the month")

    def test_a_missing_date_shows_na_not_none(self):
        art = self._article(date=None, date_raw="")
        labels = self._latest_labels(generate_html([art]))
        assert "None" not in labels, labels
        assert "n/a" in labels

    def test_an_ordinary_date_is_unchanged(self):
        d = _date_str(2)
        art = self._article(date=d, date_raw=d)
        assert d in self._latest_labels(generate_html([art]))

    def test_the_month_label_cannot_carry_markup(self):
        r"""The anchored regex is the real guarantee here, not the escaping.

        The first version of this test fed `date_raw='Sep <img src=x ...> 2026'`
        and asserted the markup came out escaped — but _MONTH_ONLY_RAW is
        `^[A-Za-z]{3,9}\.?\s+\d{4}$`, so that string never matches and
        _display_date falls back to the ISO date; the markup never reached the
        page at all. The assertion was about a scenario the code makes
        impossible. `_esc` stays as defence in depth, but what would actually
        regress is someone loosening this pattern, so that is what is pinned.
        """
        from publish import _MONTH_ONLY_RAW, _display_date
        for hostile in ('Sep <img src=x onerror=alert(1)> 2026',
                        '<script>alert(1)</script>',
                        'Sep 2026"><script>x</script>'):
            assert not _MONTH_ONLY_RAW.match(hostile), hostile
            assert _display_date({"date": "2026-09-30", "date_raw": hostile}) == "2026-09-30"
        assert _MONTH_ONLY_RAW.match("Sep 2026")
        assert _MONTH_ONLY_RAW.match("September 2026")


class TestInjectedIslandsAreEscaped:
    """Code review 2026-10-10 flagged ``holder.innerHTML = parts.join('')``
    (older articles) and ``insertAdjacentHTML`` (lazy details) as stored XSS
    "if the Python generator does not HTML-escape". It does: both islands hold
    markup built by _article_card, which escapes every scraped/LLM string. These
    pin that. Each field gets its own marker and the escaped marker must be
    found, so a field that silently stops reaching the island fails here
    instead of passing vacuously (the date_raw test above was once vacuous).
    """

    HOSTILE = '<img src=x onerror=alert(1)><script>alert(2)</script>'

    def _page(self, days_old):
        a = {"id": "a1", "source_id": "gmo", "url": "https://www.gmo.com/x",
             "date": _date_str(days_old), "summarized": True, "themes": ["Macro/Rates"],
             "tags": ["us"]}
        for f in ("title", "source_name", "summary_en", "summary_zh",
                  "key_takeaway_en", "key_takeaway_zh"):
            a[f] = f"{f.upper()}{self.HOSTILE}"
        return generate_html([a])

    @staticmethod
    def _island(page, island_id):
        raw = page.split(f'id="{island_id}">', 1)[1].split("</script>", 1)[0]
        return json.loads(raw.replace("<\\/", "</"))

    def test_older_articles_island_is_escaped(self):
        markup = "".join(self._island(self._page(200), "older-articles-data"))
        for f in ("title", "source_name", "key_takeaway_en", "key_takeaway_zh"):
            assert f"{f.upper()}&lt;img" in markup, f"{f} did not reach the older-articles island"
        assert "<img" not in markup and "<script" not in markup

    def test_details_island_is_escaped(self):
        # Older articles' details are left out of this island by design, so a
        # recent article carries the summaries and takeaways here.
        payload = json.dumps(self._island(self._page(10), "article-details-data"), ensure_ascii=False)
        for f in ("summary_en", "summary_zh", "key_takeaway_en", "key_takeaway_zh"):
            assert f"{f.upper()}&lt;img" in payload, f"{f} did not reach the details island"
        assert "<img" not in payload and "<script" not in payload


class TestHeaderShowsDataRecency:
    """2026-09-16: the header's only timestamp was the moment publish.py ran,
    so a rebuild with no new data (a template fix, a re-publish) advanced
    "Updated" and the page claimed today's data. The render time stays -- it
    answers "is the page stale?" -- but the data date is what a reader needs.
    """
    def _header(self, html):
        start = html.index('<div class="stats"')
        return html[start:html.index("</div>", start)]

    def _data_through(self, html):
        import re
        m = re.search(r'Data through ([0-9-]+|n/a)', self._header(html))
        return m.group(1) if m else None

    def test_the_header_carries_the_newest_article_date(self):
        arts = [dict(SAMPLE_ARTICLES[0], id="h1", date=_date_str(8)),
                dict(SAMPLE_ARTICLES[0], id="h2", date=_date_str(30))]
        assert self._data_through(generate_html(arts)) == _date_str(8)

    def test_the_data_date_is_not_todays_date_when_the_data_is_old(self):
        """The render time still says today -- that is the point of having both."""
        arts = [dict(SAMPLE_ARTICLES[0], id="h1", date=_date_str(9))]
        html = generate_html(arts)
        assert self._data_through(html) == _date_str(9)
        assert f"page built {_date_str(0)}" in self._header(html)

    def test_a_future_dated_article_does_not_set_the_data_date(self):
        """Month-granularity dates normalise to the month end, so a row can be
        dated after today (the same trap that inflated 'new this week')."""
        arts = [dict(SAMPLE_ARTICLES[0], id="h1", date=_date_str(5)),
                dict(SAMPLE_ARTICLES[0], id="h2", date=_date_str(-20))]
        assert self._data_through(generate_html(arts)) == _date_str(5)

    def test_both_the_data_date_and_the_render_time_are_labelled_in_both_languages(self):
        head = self._header(generate_html([dict(SAMPLE_ARTICLES[0], id="h1", date=_date_str(3))]))
        assert "Data through" in head and "数据截至" in head
        assert "page built" in head and "页面生成" in head

    def test_no_articles_still_renders(self):
        assert self._data_through(generate_html([])) == "n/a"


class TestAtomicPublish:
    """2026-09-16: the page and its .gz were written in place, so a crash or a
    full disk mid-write left nginx serving a truncated dashboard (4.3MB of it,
    written over ~seconds), and for a moment the .html and the .gz disagreed.
    Both are now written beside the target and renamed into place.
    """
    def test_a_failed_write_leaves_the_previous_page_intact(self, preview_dir, monkeypatch):
        import gzip as gz
        out = preview_dir / "page.html"
        out.write_text("OLD PAGE")
        (preview_dir / "page.html.gz").write_bytes(gz.compress(b"OLD PAGE"))

        def boom(*a, **k):
            raise OSError("No space left on device")

        monkeypatch.setattr(publish_mod.gzip, "open", boom)
        with pytest.raises(OSError):
            publish_html(out, "NEW PAGE")
        assert out.read_text() == "OLD PAGE", "the old page was overwritten before the .gz succeeded"
        assert gz.decompress((preview_dir / "page.html.gz").read_bytes()) == b"OLD PAGE"
        assert not list(preview_dir.glob("*.tmp*")), "a temporary file was left behind"

    def test_a_successful_write_replaces_both_files(self, preview_dir):
        import gzip as gz
        out = preview_dir / "page.html"
        out.write_text("OLD PAGE")
        publish_html(out, "NEW PAGE")
        assert out.read_text() == "NEW PAGE"
        assert gz.decompress((preview_dir / "page.html.gz").read_bytes()) == b"NEW PAGE"
        assert not list(preview_dir.glob("*.tmp*"))

    def test_the_published_files_are_readable_whatever_the_umask(self, preview_dir):
        """The cron's umask is not the page's business: nginx must be able to
        read it, and a staged file inherits the umask, not the old file's mode."""
        out = preview_dir / "page.html"
        old = os.umask(0o077)
        try:
            publish_html(out, "NEW PAGE")
        finally:
            os.umask(old)
        for p in (out, preview_dir / "page.html.gz"):
            assert p.stat().st_mode & 0o777 == publish_mod.PUBLISHED_MODE, \
                f"{p.name} is {oct(p.stat().st_mode & 0o777)}, not readable by nginx"

    def test_both_files_are_renamed_into_place_not_written_over(self, preview_dir, monkeypatch):
        """Renaming is what makes the swap atomic; copying into the live file
        is the bug this replaced."""
        renamed = []
        real_replace = os.replace
        monkeypatch.setattr(publish_mod.os, "replace",
                            lambda src, dst, **k: renamed.append(Path(dst).name) or real_replace(src, dst, **k))
        out = preview_dir / "page.html"
        publish_html(out, "NEW PAGE")
        assert sorted(renamed) == ["page.html", "page.html.gz"]

    def test_a_symlinked_output_path_is_refused(self, preview_dir):
        """live-pages P2a (Codex r2 B1): previews never follow links; a linked target is refused and
        neither the link nor what it points at changes."""
        real = preview_dir / "real.html"
        real.write_text("OLD")
        link = preview_dir / "page.html"
        link.symlink_to(real)
        with pytest.raises(Exception):
            publish_html(link, "NEW PAGE")
        assert link.is_symlink() and real.read_text() == "OLD"


class TestWithdrawnOriginals:
    """2026-09-16: 8 research-affiliates pieces were unpublished by the site
    (404, absent from its sitemap of 190 articles, no renamed slug), and one
    blue-owl piece is refused by its own server. We keep the body and the
    summary; what the page must not do is offer a headline that 404s with no
    warning. A row stamped url_status="gone" keeps the link (the reader may
    still want the archive) and says so next to it.
    """
    GONE = dict(SAMPLE_ARTICLES[0], id="g1", url_status="gone",
                url_checked_at="2026-09-16", title="Winning the Long Game")

    def test_a_withdrawn_original_is_marked_in_both_languages(self):
        html = generate_html([self.GONE])
        assert "原文已下架" in html and "original removed" in html

    def test_an_ordinary_article_carries_no_marker(self):
        html = generate_html([dict(SAMPLE_ARTICLES[0], id="ok1")])
        assert "原文已下架" not in html and "original removed" not in html

    def test_the_link_and_the_summary_survive(self):
        html = generate_html([self.GONE])
        assert self.GONE["url"] in html
        assert self.GONE["summary_en"] in html


class TestDuplicatesAreNotRendered:
    """A body we already show under another article must not appear twice.

    2026-09-17: janus-henderson's "Charts for the beach 2026" was ingested a
    second time when its listing date moved, and stage 3's near-duplicate check
    declined it (analysis_label duplicate_body). Declined articles are still
    rendered as title-only rows -- right for ark-invest, whose pages are
    blocked but real, and wrong here: the document is already on the page under
    the article that owns it.
    """
    OWNER = dict(SAMPLE_ARTICLES[0], id="own1", title="Charts for the beach 2026")
    DUPE = dict(SAMPLE_ARTICLES[0], id="dup1", title="Charts for the beach 2026",
                summarized=False, analysis_status="insufficient_content",
                analysis_label="duplicate_body", summary_en="", summary_zh="",
                key_takeaway_en="", key_takeaway_zh="", themes=[])

    def test_a_duplicate_body_row_is_not_rendered(self):
        html = generate_html([self.OWNER, self.DUPE])
        assert html.count("own1") >= 1
        assert "dup1" not in html

    def test_other_declines_are_still_rendered(self):
        """ark-invest's blocked pages are real articles with no body; they stay
        on the page as title and link (the user's 2026-09-15 decision)."""
        blocked = dict(self.DUPE, id="blk1", title="Blocked piece",
                       analysis_label="title_only")
        html = generate_html([self.OWNER, blocked])
        assert "blk1" in html

    def test_the_owner_survives_alone(self):
        html = generate_html([self.DUPE])
        assert "dup1" not in html


class TestListingTeaser:
    """2026-10-30: ARK's pages refuse this server, so its rows had a bare
    headline although the feed carries a one-paragraph blurb. A row the model
    never summarised now shows that blurb under the headline -- the
    publisher's own words, untranslated, for deciding whether to open the
    original. It is never sent to the model (user, 2026-10-30).
    """
    BLURB = "Quantum computing has become a hot topic in the Bitcoin ecosystem."
    TITLE_ONLY = dict(SAMPLE_ARTICLES[1], id="ark1", source_id="ark-invest",
                      summary=BLURB)

    def test_a_title_only_row_shows_its_blurb(self):
        html = generate_html([self.TITLE_ONLY])
        assert self.BLURB in html
        assert "出版方简介" in html and "Publisher blurb" in html

    def test_a_summarised_row_shows_the_analysis_not_the_blurb(self):
        done = dict(SAMPLE_ARTICLES[0], id="s1", summary=self.BLURB)
        assert self.BLURB not in generate_html([done])

    def test_a_row_without_a_blurb_renders_no_empty_teaser(self):
        bare = dict(self.TITLE_ONLY, summary="  ")
        assert 'class="listing-teaser"' not in generate_html([bare])

    def test_the_wordpress_footer_is_dropped(self):
        row = dict(self.TITLE_ONLY, summary=(
            "France's fiscal credibility is weakening. The post The French "
            "budgetary crisis appeared first on Fulcrum Asset Management."))
        html = generate_html([row])
        assert "France&#x27;s fiscal credibility is weakening." in html
        assert "appeared first on" not in html

    def test_the_blurb_is_escaped(self):
        row = dict(self.TITLE_ONLY, summary='<img src=x onerror="alert(1)">')
        html = generate_html([row])
        assert "<img src=x" not in html


class TestFutureDatedArticles:
    """A month-granular date must not park an article at the top of the page
    for the rest of the month (audit B7).

    fetch_articles.parse_date resolves "September 2026" to the month's LAST day
    so staleness checks do not fire ~30 days early. On 2026-09-17 that left 22
    stored rows dated 2026-09-30 -- man-group, baillie-gifford, troweprice,
    brookfield, research-affiliates -- and publish.py sorted on that raw value,
    so a piece labelled only "September 2026" outranked every genuinely newer
    article until the month ended. _display_date already showed the label
    rather than the invented day; the ordering never did.

    Every row records fetched_at, the moment we first saw it, which is a far
    better estimate of when a month-granular piece appeared than the last day
    of its month. So recency uses min(date, fetched_at, today): an article is
    never treated as newer than the day it was published, the day we saw it, or
    today.
    """
    def _row(self, i, date, fetched=None, **kw):
        row = dict(SAMPLE_ARTICLES[0], id=f"f{i}", title=f"Piece {i}", date=date, **kw)
        row.pop("fetched_at", None)          # only what this test passes, never the template's
        if fetched:
            row["fetched_at"] = fetched
        return row

    def test_a_month_granular_piece_sorts_by_when_we_saw_it(self):
        month_end = _date_str(-13)                       # e.g. 2026-09-30 seen on the 2nd
        seen = _date_str(15)
        rows = [self._row(1, month_end, fetched=f"{seen}T03:49:32+08:00", date_raw="September 2026"),
                self._row(2, _date_str(1))]
        html = generate_html(rows)
        # By title, not by id: "f1" also occurs inside CSS colour literals.
        assert html.index("Piece 2") < html.index("Piece 1"), \
            "a piece dated to the end of the month outranked a genuinely newer article"

    def test_an_ordinary_article_is_unaffected(self):
        rows = [self._row(1, _date_str(1), fetched=f"{_date_str(0)}T03:00:00+08:00"),
                self._row(2, _date_str(9), fetched=f"{_date_str(8)}T03:00:00+08:00")]
        html = generate_html(rows)
        assert html.index("Piece 1") < html.index("Piece 2")

    def test_a_future_row_without_fetched_at_is_capped_at_today(self):
        rows = [self._row(1, _date_str(-20), date_raw="September 2026"),
                self._row(2, _date_str(0))]
        html = generate_html(rows)
        start = html.index('<div class="stats"')
        head = html[start:html.index("</div>", start)]
        assert _date_str(-20) not in head

    def test_a_future_row_is_never_ordered_ahead_of_today(self):
        """It is excluded from the counts, but it is still rendered, so its
        ordering key must be capped: an invented date cannot outrank a real
        one. (Equal keys are left in input order, so this is asserted on the
        key itself rather than on two positions in the HTML.)"""
        import publish as publish_mod
        today = _date_str(0)
        row = self._row(1, _date_str(-20), date_raw="September 2026")
        assert publish_mod._effective_date(row, today) == today

    def test_the_two_counts_of_new_agree(self):
        """The header capped at today and the cluster badge did not, so the
        same article was 'new this week' in one place and not the other."""
        import re
        rows = [self._row(1, _date_str(-13), fetched=f"{_date_str(40)}T03:00:00+08:00",
                          date_raw="September 2026", themes=["AI/Tech"]),
                self._row(2, _date_str(2), themes=["AI/Tech"])]
        html = generate_html(rows)
        header = re.search(r'data-stat="published-week">(\d+)<', html)
        badge = re.search(r'<span class="new-badge">(\d+) new</span>', html)
        assert header and int(header.group(1)) == 1, header and header.group(0)
        assert badge is None or int(badge.group(1)) == 1, badge and badge.group(0)
