"""publish_html under failure (stage-4 audit P8; P9 is obsolete since live-pages P2a).

P8: the second rename failing left html v2 next to gz v1 (readers get the gz),
    and a gz write that failed half way left a ~4MB hidden temp file per try.
P9 (the docs-site copy raising) went away with the copy: since P2a publish.py
    never writes docs-site; the preview test below pins that main() of a
    preview neither returns the old 3 nor touches a docs-site under HOME.
"""
import gzip
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import publish  # noqa: E402


def _state(d: Path):
    html = (d / "p.html").read_text()
    gz = gzip.open(d / "p.html.gz", "rt").read()
    return html, gz, sorted(p.name for p in d.iterdir())


def test_second_rename_failing_leaves_both_files_on_the_old_version(preview_dir, monkeypatch):
    publish.publish_html(preview_dir / "p.html", "v1")
    real, calls = os.replace, []

    def flaky(src, dst, **k):
        calls.append(dst)
        if len(calls) == 2:
            raise OSError("disk")
        return real(src, dst, **k)

    monkeypatch.setattr(publish.os, "replace", flaky)
    with pytest.raises(OSError):
        publish.publish_html(preview_dir / "p.html", "v2")
    monkeypatch.setattr(publish.os, "replace", real)
    html, gz, names = _state(preview_dir)
    assert (html, gz) == ("v1", "v1")
    assert names == ["p.html", "p.html.gz"], names


def test_a_half_written_gz_leaves_no_temp_file(preview_dir, monkeypatch):
    publish.publish_html(preview_dir / "p.html", "v1")
    real = gzip.open

    def half(path, *a, **k):
        f = real(path, *a, **k)

        class W:
            def __enter__(self):
                return self

            def __exit__(self, *e):
                f.close()

            def write(self, s):
                f.write(s[:1])
                raise OSError("disk full")
        return W()

    monkeypatch.setattr(publish.gzip, "open", half)
    with pytest.raises(OSError):
        publish.publish_html(preview_dir / "p.html", "v2")
    monkeypatch.setattr(publish.gzip, "open", real)
    html, gz, names = _state(preview_dir)
    assert (html, gz) == ("v1", "v1")
    assert names == ["p.html", "p.html.gz"], names


def test_a_normal_publish_moves_both(preview_dir):
    publish.publish_html(preview_dir / "p.html", "v1")
    publish.publish_html(preview_dir / "p.html", "v2")
    html, gz, names = _state(preview_dir)
    assert (html, gz, names) == ("v2", "v2", ["p.html", "p.html.gz"])


def test_main_preview_never_touches_a_docs_site_under_home(tmp_path, preview_dir, monkeypatch):
    """旧 test_main_exits_3_not_1_when_the_docs_copy_raises：拷贝没了，退出码 3 也没了。"""
    monkeypatch.setattr(publish, "load_articles", lambda: [])
    monkeypatch.setattr(publish, "generate_html", lambda articles: "<html></html>")
    monkeypatch.setattr(publish, "_precheck", lambda html, articles: [])
    home = tmp_path / "home"
    (home / "docs-site" / "pages").mkdir(parents=True)
    monkeypatch.setattr(publish.Path, "home", classmethod(lambda cls: home))
    assert publish.main(["--output", str(preview_dir / "page.html")]) == 0
    assert (preview_dir / "page.html").read_text() == "<html></html>"
    assert not list((home / "docs-site" / "pages").iterdir())
    assert not hasattr(publish, "sync_docs_site") and not hasattr(publish, "DOCS_SYNC_FAILED")
