"""scripts/backup_sqlite.py and scripts/verify_migration.py (moving data to Azure and back)."""
import json
import sqlite3

import pytest

from conftest import ROOT, add_company
from stocksectors import db

import sys
sys.path.insert(0, str(ROOT / "scripts"))
import backup_sqlite  # noqa: E402
import verify_migration  # noqa: E402


def test_backup_is_consistent_and_verifies(cfg, conn, tmp_path):
    add_company(conn, "ABC")
    conn.execute("INSERT INTO holds (symbol, fy, step, attempt, reason, action_needed, status, "
                 "created_at) VALUES ('ABC', 'FY26', 'validate', 1, 'x', 'y', 'waiting_owner', 'z')")
    conn.commit()
    out = tmp_path / "b" / "copy.db"
    report = backup_sqlite.backup(cfg.paths.db, out)
    assert report["integrity"] == "ok" and report["foreign_key_errors"] == 0
    assert report["counts"]["companies"] == 1 and report["counts"]["holds"] == 1
    with pytest.raises(FileExistsError):                       # never overwritten
        backup_sqlite.backup(cfg.paths.db, out)
    expect = tmp_path / "before.json"
    expect.write_text(json.dumps(report), encoding="utf-8")
    assert verify_migration.verify_db(out, expect) == 0
    c = sqlite3.connect(out)
    c.execute("DELETE FROM holds")
    c.commit()
    c.close()
    assert verify_migration.verify_db(out, expect) == 1         # a lost row is caught


def test_data_manifest_detects_missing_and_changed_files(tmp_path):
    src = tmp_path / "data"
    (src / "ABC").mkdir(parents=True)
    (src / "ABC" / "pages_FY26.txt").write_text("a", encoding="utf-8")
    (src / "manifest.csv").write_text("symbol\n", encoding="utf-8")
    m = tmp_path / "m.json"
    m.write_text(json.dumps(verify_migration.manifest(src)), encoding="utf-8")
    assert verify_migration.verify_data(src, m) == 0
    (src / "ABC" / "pages_FY26.txt").write_text("b", encoding="utf-8")
    assert verify_migration.verify_data(src, m) == 1
