"""Robeco card dates are re-rendered in the browser's local timezone (2026-12-25).

The site's Nuxt payload (``__NUXT_DATA__``) carries date-only strings such as
"2026-12-24", and the server HTML shows 24-12-2026. After hydration the front
end treats the date as UTC midnight and redraws it in local time, so the Mac Mini
(America/Vancouver) saw every card one day early while EC2 (UTC) was right.
fetch_robeco now takes the date from the payload and keeps the card text only
as a fallback. The fixtures are the same listing page captured on both hosts at
2026-12-25 08:42Z, trimmed to the cards plus the payload.
"""
import json
import re
from pathlib import Path

import pytest

import fetch_articles as fa

FIXTURES = Path(__file__).parent / "robeco_fixtures"
SOURCE = {
    "id": "robeco",
    "url": "https://www.robeco.com/en-int/insights",
    "expected_hostname": "robeco.com",
    "max_articles": 10,
}
BASE = "https://www.robeco.com/en-int/insights/"

# What EC2 stored for these articles (articles.jsonl), i.e. the payload dates.
EXPECTED = [
    ("2026-12-24", "2026/12/agentic-ai-in-investment-research-automate-structure-or-delegate"),
    ("2026-12-23", "2026/12/quant-chart-ipos-an-opportunity-after-the-debut"),
    ("2026-12-17", "2026/12/consumer-trends-in-2027"),
    ("2026-12-17", "2026/11/sustainable-investing-the-resilience-premium"),
    ("2026-12-15", "2026/12/ais-growing-thirst-why-data-centers-cant-solve-the-water-problem"),
    ("2026-11-24", "2026/11/2027-investment-outlook-forces-beneath-the-surface"),
    ("2026-10-28", "2026/10/what-20-years-of-defensive-equities-can-teach-investors"),
    ("2026-10-02", "2026/09/emerging-markets-and-the-new-geoeconomics"),
    ("2026-09-22", "2026/09/5-year-expected-returns-the-great-rewiring"),
    ("2026-08-25", "2026/08/agentic-ai-and-alpha"),
]


def _fetch(monkeypatch, html: str) -> list[dict]:
    monkeypatch.setattr(fa, "_get_playwright_page", lambda url, **kw: html)
    return fa.fetch_robeco(SOURCE)


def _page(host: str) -> str:
    return (FIXTURES / f"robeco-insights-20261225-{host}.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("host", ["mini", "ec2"])
def test_both_hosts_get_the_payload_dates(monkeypatch, host):
    arts = _fetch(monkeypatch, _page(host))
    assert [(a["date"], a["url"]) for a in arts] == [(d, BASE + s) for d, s in EXPECTED]


def test_mini_card_text_really_is_a_day_early():
    # Guards the fixture: if the Mini copy stopped showing the shifted text, the
    # test above would no longer prove anything.
    newest = re.compile(r"<time[^>]*>24-12-2026</time>")
    assert newest.search(_page("ec2")) and not newest.search(_page("mini"))


def test_broken_payload_falls_back_to_card_text(monkeypatch):
    html = _page("ec2")
    start = html.index('id="__NUXT_DATA__"')  # the script tag, not the header comment
    body = html.index(">", start) + 1
    html = html[:body] + "[not json" + html[body:]
    arts = _fetch(monkeypatch, html)
    assert arts[0]["date"] == "2026-12-24" and len(arts) == 10


def test_card_missing_from_payload_keeps_card_text(monkeypatch):
    # Rename the article inside the payload only (it escapes "/" as \u002F).
    cards, payload = _page("mini").split('id="__NUXT_DATA__"', 1)
    payload = payload.replace("agentic-ai-in-investment-research-automate-structure-or-delegate",
                              "some-other-slug")
    assert payload.count("some-other-slug") >= 1
    by_slug = {a["url"].rsplit("/", 1)[1]: a["date"] for a in _fetch(monkeypatch, cards + 'id="__NUXT_DATA__"' + payload)}
    # No payload entry: the card text stays (a day early on this host).
    assert by_slug["agentic-ai-in-investment-research-automate-structure-or-delegate"] == "2026-12-23"
    # The rest still come from the payload.
    assert by_slug["quant-chart-ipos-an-opportunity-after-the-debut"] == "2026-12-23"
    assert by_slug["agentic-ai-and-alpha"] == "2026-08-25"


def test_one_url_under_two_dates_keeps_card_text(monkeypatch):
    # A second payload item for the newest article with an older date, listed
    # first: we cannot tell which date is right, so the card keeps its own text
    # and stays in the top 10 (Codex r1-02).
    html = _page("ec2")
    m = fa._ROBECO_PAYLOAD_RE.search(html)
    data = json.loads(m.group(1))
    target = "/insights/2026/12/agentic-ai-in-investment-research-automate-structure-or-delegate"
    pos = next(k for k, it in enumerate(data) if isinstance(it, dict) and {"date", "link"} <= it.keys()
               and isinstance(data[it["link"]], dict) and data[data[it["link"]]["url"]] == target)
    orig = data[pos]
    data[pos] = dict(orig, date=len(data))   # old date, where the original was
    data.extend(["2026-06-01", dict(orig)])  # the correct item now comes later
    html = html[:m.start(1)] + json.dumps(data) + html[m.end(1):]
    assert fa._robeco_payload_dates(html).get(target) is None
    arts = _fetch(monkeypatch, html)
    assert arts[0]["url"].endswith(target) and arts[0]["date"] == "2026-12-24"  # EC2 card text
