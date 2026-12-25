"""Compliance mode (TASKBOOK §4.2, §4.10; user's floor 12-20).

GMIA_COMPLIANT=1: no made-up identity on any fetch -- no browser user agent,
viewport, stored session or init script; no User-Agent / Accept-Language /
browser Accept / Sec-* on plain requests; only the approved cookies. GMO's
Referer and region cookie stay (§8-1). GMIA_HEADFUL=1: a window.
Neither set: every call is exactly what it was before.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import gmia_compliance as gc  # noqa: E402

# Every module that runs on the Mini (§4.2 coverage list) or under a restored
# EC2 entry after a rollback.
COVERED = ["fetch_articles.py", "fetch_content.py", "msci_gate.py", "listing_templates.py",
           "playwright_nav.py", "validate_entrypoints.py", "scripts/refine_dates.py",
           "scripts/gmia-fetcher-health.py", "scripts/content_audit.py",
           "scripts/compare_fetchers.py"]
# Entry scripts: importing each must install the request guard under the switch.
ENTRIES = ["fetch_articles.py", "fetch_content.py", "validate_entrypoints.py",
           "scripts/refine_dates.py", "scripts/gmia-fetcher-health.py",
           "scripts/content_audit.py", "scripts/compare_fetchers.py"]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv("GMIA_COMPLIANT", "1")
    monkeypatch.delenv("GMIA_HEADFUL", raising=False)


@pytest.fixture
def off(monkeypatch):
    monkeypatch.delenv("GMIA_COMPLIANT", raising=False)
    monkeypatch.delenv("GMIA_HEADFUL", raising=False)


class _Rec:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append((name, a, k))
            return self
        return f


class _P:
    def __init__(self):
        self.chromium = _Rec()


UA = {"user_agent": "Mozilla/5.0 X", "viewport": {"width": 1440, "height": 900},
      "storage_state": "/x.json", "locale": "en-US", "accept_downloads": True}


# ------------------------------------------------------------------ switch off = unchanged

def test_off_hands_every_argument_through(off):
    p = _P()
    gc.launch(p)
    gc.launch(p, headless=None)
    assert p.chromium.calls == [("launch", (), {"headless": True}), ("launch", (), {})]
    b = _Rec()
    gc.new_context(b, **UA)
    assert b.calls == [("new_context", (), UA)]
    ctx = _Rec()
    assert gc.add_init_script(ctx, "x=1") is True and ctx.calls == [("add_init_script", ("x=1",), {})]
    h = {"User-Agent": "Mozilla", "Accept-Language": "en"}
    assert gc.headers(h) is h
    c = {"disclaimer": "en-us/Institution"}
    assert gc.cookies(c) is c
    assert gc.attestation_allowed("man-group") and gc.use_saved_session()


def test_off_installs_no_request_guard():
    env = {k: v for k, v in os.environ.items() if k not in ("GMIA_COMPLIANT", "GMIA_HEADFUL")}
    out = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import fetch_articles, requests;"
         "print(getattr(requests.Session.request, '_gmia_guard', False))"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().endswith("False")


# ------------------------------------------------------------------ switch on

def test_on_browser_has_no_identity(on):
    p = _P()
    gc.launch(p)
    assert p.chromium.calls == [("launch", (), {"headless": True})]   # EC2 rollback: headless default
    b = _Rec()
    gc.new_context(b, **UA)
    assert b.calls == [("new_context", (), {"accept_downloads": True})]
    ctx = _Rec()
    assert gc.add_init_script(ctx, "x=1") is False and ctx.calls == []
    assert not gc.use_saved_session()


def test_headful_opens_a_window(monkeypatch):
    monkeypatch.setenv("GMIA_HEADFUL", "1")
    p = _P()
    gc.launch(p)
    gc.launch(p, headless=None)
    assert [c[2] for c in p.chromium.calls] == [{"headless": False}, {"headless": False}]


def test_on_headers_keep_only_functional_ones(on):
    h = {"User-Agent": "Mozilla", "Accept": "text/html,application/xhtml+xml",
         "Accept-Language": "en-US", "Referer": "https://www.gmo.com/x/",
         "Sec-Fetch-Mode": "navigate", "Upgrade-Insecure-Requests": "1"}
    assert gc.headers(h, "https://www.gmo.com/api/x") == {"Referer": "https://www.gmo.com/x/"}
    assert gc.headers({"Accept": "application/json"}) == {"Accept": "application/json"}
    # only GMO's Referer was approved (§8-1); AQR, GSAM, Morgan Stanley IM wait for the user
    for url in ("https://www.aqr.com/Insights", "https://am.gs.com/services/x",
                "https://www.morganstanley.com/im/x", None):
        assert gc.headers({"Referer": "https://x/"}, url) == {}


def test_on_only_approved_cookies(on):
    assert gc.cookies({"GMO_region": "NorthAmerica", "culture": "en-us",
                       "disclaimer": "en-us/Institution", "shell#lang": "en"}) == {"GMO_region": "NorthAmerica"}


def test_on_only_man_group_attestation(on):
    # 2026-12-25 the user approved Man Group's role form in compliance mode
    # (the 2026-09-15 declaration EC2 already sends); MetLife's and AQR's wait.
    assert gc.attestation_allowed("man-group") and gc.attestation_approved("man-group")
    for name in ("metlife", "aqr", "unknown"):
        assert not gc.attestation_allowed(name) and not gc.attestation_approved(name)


_GUARD_PROBE = r"""
import json, sys
sys.path.insert(0, '.')
import requests
from requests.adapters import HTTPAdapter
from requests.models import Response
sent = []
def send(self, req, **kw):
    sent.append({"h": dict(req.headers), "url": req.url})
    r = Response(); r.status_code = 200; r._content = b"{}"; r.url = req.url; r.request = req
    return r
HTTPAdapter.send = send
import fetch_articles as fa
page = "https://www.gmo.com/americas/research-library/"
# the GMO production pair (fetch_gmo) and its nightly regression twin
requests.get(page, headers=fa.HEADERS, cookies={"GMO_region": "NorthAmerica"}, timeout=5)
requests.get(page + "api", headers={**fa.HEADERS, "Referer": page},
             cookies={"GMO_region": "NorthAmerica"}, timeout=5)
# metlife's attestation cookies, a Session with HEADERS (man-group, line ~496)
requests.get("https://www.metlife.com/x", headers=fa.HEADERS, cookies=fa.METLIFE_COOKIES, timeout=5)
s = requests.Session(); s.headers.update(fa.HEADERS)
s.get("https://www.man.com/insights", timeout=5)
print(json.dumps(sent))
"""


def test_on_every_request_leaves_without_identity_but_keeps_gmo():
    import json
    env = dict(os.environ, GMIA_COMPLIANT="1")
    env.pop("GMIA_HEADFUL", None)
    out = subprocess.run([sys.executable, "-c", _GUARD_PROBE], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    sent = json.loads(out.stdout.strip().splitlines()[-1])
    assert len(sent) == 4
    for s in sent:
        h = {k.lower(): v for k, v in s["h"].items()}
        assert h.get("user-agent", "").startswith("python-requests/"), h   # requests' own default
        assert "accept-language" not in h
        assert not any(k.startswith("sec-") for k in h)
        assert "text/html" not in h.get("accept", "")
    gmo_page, gmo_api, metlife, man = ({k.lower(): v for k, v in s["h"].items()} for s in sent)
    assert gmo_page.get("cookie") == "GMO_region=NorthAmerica"
    assert gmo_api.get("cookie") == "GMO_region=NorthAmerica"
    assert gmo_api.get("referer") == "https://www.gmo.com/americas/research-library/"
    assert "cookie" not in metlife


@pytest.mark.parametrize("rel", ENTRIES)
def test_every_entry_installs_the_guard(rel):
    env = dict(os.environ, GMIA_COMPLIANT="1")
    code = ("import importlib.util, sys; sys.path.insert(0, '.'); sys.argv=['x'];"
            f"spec = importlib.util.spec_from_file_location('m', {rel!r});"
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m);"
            "import requests; print(getattr(requests.Session.request, '_gmia_guard', False))")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "True"


# ------------------------------------------------------------------ static: no way around

_DIRECT = [
    (re.compile(r"chromium\.launch\("), "launch Chromium through gmia_compliance.launch"),
    (re.compile(r"(?<!gmia_compliance)\.new_context\(\s*[^)\s]"),
     "pass context arguments through gmia_compliance.new_context"),
    (re.compile(r"(?<!gmia_compliance)\.add_init_script\("), "use gmia_compliance.add_init_script"),
]
# The one direct call left: msci_gate's saved unlock, reached only when
# gmia_compliance.use_saved_session() (tested in test_msci_compliance).
_ALLOWED = {("msci_gate.py", "req = p.request.new_context(storage_state=str(state), user_agent=USER_AGENT)")}


def _without_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def find_direct_calls(rel: str, text: str) -> list[str]:
    """Calls that skip gmia_compliance, also when the arguments start on the next line."""
    code = _without_comments(text)
    lines = text.splitlines()
    bad = []
    for rx, why in _DIRECT:
        for m in rx.finditer(code):
            n = code.count("\n", 0, m.start())
            if (rel, lines[n].strip()) not in _ALLOWED:
                bad.append(f"{rel}:{n + 1}: {why}: {lines[n].strip()}")
    return bad


@pytest.mark.parametrize("rel", COVERED)
def test_no_direct_identity_call(rel):
    bad = find_direct_calls(rel, (ROOT / rel).read_text(encoding="utf-8"))
    assert not bad, "\n".join(bad)


def test_the_static_check_sees_a_multiline_call():
    text = "ctx = browser.new_context(\n    user_agent=UA,\n)\npage = browser.new_context().new_page()\n"
    assert len(find_direct_calls("x.py", text)) == 1


# ------------------------------------------------------------------ MSCI form (§4.8a)

import json  # noqa: E402

import handoff_common as hc  # noqa: E402
import msci_gate  # noqa: E402
from test_msci_gate_20261024 import CFG, PAGE, PDF, Resp, _fake_playwright  # noqa: E402


def _msci_dir(tmp_path, monkeypatch):
    d = tmp_path / "msci"
    d.mkdir()
    (d / "msci_form.local.json").write_text(json.dumps(CFG))
    monkeypatch.setenv("GMIA_MSCI_DIR", str(d))
    return d


def test_msci_paths_follow_the_env(tmp_path, monkeypatch):
    d = _msci_dir(tmp_path, monkeypatch)
    assert msci_gate._default_paths() == (d / "msci_form.local.json", d / "msci-session-state.json")


def test_msci_compliance_neither_loads_nor_saves_a_session(tmp_path, monkeypatch, on):
    d = _msci_dir(tmp_path, monkeypatch)
    (d / "msci-session-state.json").write_text("{}")      # an old unlock on disk
    calls = []
    _fake_playwright(monkeypatch, Resp(), PDF, Resp(), calls)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is not None
    assert not any(c[0] in ("saved", "save_state") for c in calls), calls
    assert ("context", None) in calls                       # no storage_state handed in
    assert not (d / msci_gate.FORM_PAUSE_NAME).exists()     # success clears the claim


def test_msci_claims_the_pause_before_submitting(tmp_path, monkeypatch, on):
    d = _msci_dir(tmp_path, monkeypatch)
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    seen = {}

    def form(page, *a, **k):
        seen["marker"] = json.loads((d / msci_gate.FORM_PAUSE_NAME).read_text())
        return None                                          # the form failed
    monkeypatch.setattr(msci_gate, "_open_form_and_submit", form)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is None
    assert seen["marker"]["reason"] == "form submission in progress"
    after = json.loads((d / msci_gate.FORM_PAUSE_NAME).read_text())
    assert after["reason"] != "form submission in progress"  # replaced by the real reason


def test_msci_unreadable_pause_means_no_form(tmp_path, monkeypatch, on):
    d = _msci_dir(tmp_path, monkeypatch)
    (d / msci_gate.FORM_PAUSE_NAME).write_text("{not json")
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is None
    assert ("form",) not in calls


def test_msci_unwritable_claim_means_no_form(tmp_path, monkeypatch, on):
    _msci_dir(tmp_path, monkeypatch)
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    monkeypatch.setattr(msci_gate, "_pause_form", lambda marker, reason: False)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is None
    assert ("form",) not in calls


def test_msci_form_lock_held_elsewhere_means_no_form(tmp_path, monkeypatch, on):
    d = _msci_dir(tmp_path, monkeypatch)
    monkeypatch.setattr(msci_gate, "FORM_LOCK_WAIT_S", 0.2)
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    with hc.exclusive_lock(d / msci_gate.FORM_LOCK_NAME):   # another entry is filling it
        assert msci_gate.fetch_gated_pdf(PAGE, PDF) is None
    assert ("form",) not in calls
    assert not (d / msci_gate.FORM_PAUSE_NAME).exists()     # waiting is not a failure


def test_msci_switch_off_keeps_ec2s_old_reading(tmp_path, monkeypatch, off):
    """No lock, no claim; an unreadable marker is ignored, as before (review r1-04)."""
    d = _msci_dir(tmp_path, monkeypatch)
    (d / msci_gate.FORM_PAUSE_NAME).write_text("{not json")
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is not None
    assert ("form",) in calls
    assert not (d / msci_gate.FORM_LOCK_NAME).exists()


def test_msci_shadow_trial_never_submits_on_the_mini(tmp_path, monkeypatch, on):
    """Only one machine submits (§4.8a): EC2, until the handoff is live."""
    _msci_dir(tmp_path, monkeypatch)
    monkeypatch.setenv("GMIA_MSCI_FORM", "0")
    calls = []
    _fake_playwright(monkeypatch, Resp(status=403), PDF, Resp(), calls)
    assert msci_gate.fetch_gated_pdf(PAGE, PDF) is None
    assert ("form",) not in calls


_REDIRECT_PROBE = r"""
import json, requests
from requests.adapters import HTTPAdapter
from requests.models import Response
sent = []
def send(self, req, **kw):
    sent.append({"url": req.url, "h": dict(req.headers)})
    r = Response(); r.request = req; r.url = req.url; r._content = b""
    if "gmo.com" in req.url:
        r.status_code = 302; r.headers["Location"] = "https://cdn.example.net/x"
    else:
        r.status_code = 200
    return r
HTTPAdapter.send = send
import gmia_compliance
requests.get("https://www.gmo.com/api/x", headers={"Referer": "https://www.gmo.com/"}, timeout=5)
print(json.dumps(sent))
"""


def test_on_the_gmo_referer_does_not_follow_a_redirect():
    """review r2-01"""
    import json
    env = dict(os.environ, GMIA_COMPLIANT="1")
    out = subprocess.run([sys.executable, "-c", _REDIRECT_PROBE], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    first, second = json.loads(out.stdout.strip().splitlines()[-1])
    assert first["h"].get("Referer") == "https://www.gmo.com/"
    assert second["url"] == "https://cdn.example.net/x"
    assert "Referer" not in second["h"]
