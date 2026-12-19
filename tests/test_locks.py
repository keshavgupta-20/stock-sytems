"""B9: manifest saves from runs going on at the same time merge instead of overwriting."""
from __future__ import annotations

from stocksectors import download


def test_manifest_merge_keeps_both_rows(cfg):
    far = download._fetcher()
    path = cfg.paths.data / "manifest.csv"
    row = lambda sym: {f: "" for f in far.MANIFEST_FIELDS} | {"symbol": sym, "fy": "FY26",  # noqa: E731
                                                               "status": "downloaded"}
    far.save_manifest(path, {("OLD", "FY26"): row("OLD")})
    mine = download.Manifest(far.load_manifest(path))          # this run loads the file ...
    download.update_manifest(path, {("OTHER", "FY26"): row("OTHER")})   # ... another run adds
    mine[("MINE", "FY26")] = row("MINE")
    download.save_manifest(path, mine)
    assert set(far.load_manifest(path)) == {("OLD", "FY26"), ("OTHER", "FY26"), ("MINE", "FY26")}
    mine.pop(("OLD", "FY26"))
    download.save_manifest(path, mine)
    assert set(far.load_manifest(path)) == {("OTHER", "FY26"), ("MINE", "FY26")}
