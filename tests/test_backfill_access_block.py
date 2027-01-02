"""One-off backfill of the 6 refused candidates (DISCOVERY-FALLBACK §4.6)."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_spec = importlib.util.spec_from_file_location("bab", ROOT / "scripts" / "backfill_access_block.py")
bab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bab)


def _base(tmp_path, cands):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "fund_candidates.json").write_text(json.dumps(cands))
    return tmp_path


def test_the_six_get_a_block_and_request_and_keep_their_status(tmp_path):
    cands = [{"id": cid, "status": "rejected" if i % 2 else "watchlist", "notes": "n"}
             for i, cid in enumerate(bab.BACKFILL)] + [{"id": "ubs", "status": "rejected"}]
    b = _base(tmp_path, cands)
    assert bab.main(["--apply"], base=b) == 0
    out = {c["id"]: c for c in json.loads((b / "config" / "fund_candidates.json").read_text())}
    for i, (cid, (url, status)) in enumerate(bab.BACKFILL.items()):
        c = out[cid]
        assert c["status"] == ("rejected" if i % 2 else "watchlist")
        assert c["access_block"]["stage"] == "backfill" and c["access_block"]["http_status"] == status
        r = c["mini_request"]
        assert r["kind"] == "article_texts" and r["stage"] == "backfill" and r["urls"] == [url]
    assert "access_block" not in out["ubs"]
    assert len(bab.BACKFILL) == 6 and bab.BACKFILL["nuveen"][1] is None


def test_dry_run_writes_nothing_and_a_second_apply_changes_nothing(tmp_path):
    b = _base(tmp_path, [{"id": "blackstone", "status": "rejected"}])
    before = (b / "config" / "fund_candidates.json").read_text()
    assert bab.main([], base=b) == 0
    assert (b / "config" / "fund_candidates.json").read_text() == before
    bab.main(["--apply"], base=b)
    once = (b / "config" / "fund_candidates.json").read_text()
    bab.main(["--apply"], base=b)
    assert (b / "config" / "fund_candidates.json").read_text() == once
