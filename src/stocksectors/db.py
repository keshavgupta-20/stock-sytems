"""SQLite connection, schema, migrations and small shared queries."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 7   # 5: ocr_tasks, processing_runs, processing_run_events (CREATE IF NOT EXISTS)
                     # 6: ocr_tasks.job_json (whole-report extraction on an OCR worker)
                     # 7: company_links.source_url (a revenue figure from outside the report)
UNCLASSIFIED = "Unclassified"
OTHER = "Other Businesses"   # system bucket: tiny or unplaceable businesses, never shown in the tree
SYSTEM_NODES = (UNCLASSIFIED, OTHER)

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS companies (
  id           INTEGER PRIMARY KEY,
  symbol       TEXT UNIQUE NOT NULL,
  name         TEXT NOT NULL,
  isin         TEXT UNIQUE NOT NULL,
  series       TEXT,
  listing_date TEXT,
  watchlist    INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pipeline_status (
  company_id   INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year  TEXT NOT NULL,
  report_path  TEXT,
  stage        TEXT NOT NULL DEFAULT 'pending',
  message      TEXT,
  report_deleted_at  TEXT,
  report_bytes_freed INTEGER,
  updated_at   TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (company_id, fiscal_year)
);

CREATE TABLE IF NOT EXISTS taxonomy_nodes (
  id          INTEGER PRIMARY KEY,
  parent_id   INTEGER REFERENCES taxonomy_nodes(id),
  name        TEXT NOT NULL,
  level       INTEGER NOT NULL,
  description TEXT,
  status      TEXT NOT NULL DEFAULT 'approved',
  created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (parent_id, name)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_root_name ON taxonomy_nodes(name) WHERE parent_id IS NULL;

CREATE TABLE IF NOT EXISTS node_aliases (
  id      INTEGER PRIMARY KEY,
  node_id INTEGER NOT NULL REFERENCES taxonomy_nodes(id),
  alias   TEXT NOT NULL,
  UNIQUE (node_id, alias)
);

CREATE TABLE IF NOT EXISTS proposals (
  id              INTEGER PRIMARY KEY,
  company_id      INTEGER REFERENCES companies(id),
  fiscal_year     TEXT,
  proposed_name   TEXT NOT NULL,
  parent_node_id  INTEGER REFERENCES taxonomy_nodes(id),
  parent_proposal_id INTEGER REFERENCES proposals(id),
  proposed_level  INTEGER NOT NULL,
  description     TEXT,
  reason          TEXT,
  evidence_page   INTEGER,
  closest_matches TEXT,
  status          TEXT NOT NULL DEFAULT 'pending',
  decided_node_id INTEGER REFERENCES taxonomy_nodes(id),
  decided_at      TEXT,
  created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS company_links (
  id             INTEGER PRIMARY KEY,
  company_id     INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year    TEXT NOT NULL,
  business_name  TEXT NOT NULL,
  description    TEXT,
  node_id        INTEGER NOT NULL REFERENCES taxonomy_nodes(id),
  proposal_id    INTEGER REFERENCES proposals(id),
  revenue_cr     REAL,
  revenue_prev_cr REAL,
  growth_pct     REAL,
  revenue_share  REAL,
  profit_cr      REAL,
  role           TEXT,
  revenue_source TEXT,
  evidence_page  INTEGER,
  confidence     REAL,
  created_at     TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (company_id, fiscal_year, business_name)
);

CREATE TABLE IF NOT EXISTS company_financials (
  company_id       INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year      TEXT NOT NULL,
  source_report_fy TEXT NOT NULL,
  basis            TEXT NOT NULL,
  total_revenue_cr REAL NOT NULL,
  page             INTEGER,
  revenue_source   TEXT NOT NULL,
  PRIMARY KEY (company_id, fiscal_year, source_report_fy)
);

CREATE TABLE IF NOT EXISTS notes (
  id         INTEGER PRIMARY KEY,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  body       TEXT NOT NULL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS segment_facts (
  id           INTEGER PRIMARY KEY,
  company_id   INTEGER NOT NULL REFERENCES companies(id),
  period_end   TEXT NOT NULL,
  column_type  TEXT NOT NULL,
  consolidated INTEGER NOT NULL,
  segment_name TEXT NOT NULL,
  revenue_cr   REAL,
  pbit_cr      REAL,
  source_file  TEXT,
  UNIQUE (company_id, period_end, column_type, consolidated, segment_name)
);

-- version 2: import checks per company-year
CREATE TABLE IF NOT EXISTS company_checks (
  company_id    INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year   TEXT NOT NULL,
  coverage_pct  REAL,
  shares_total_pct REAL,
  flags         TEXT,
  revenue_table TEXT,
  ai_checks     TEXT,
  PRIMARY KEY (company_id, fiscal_year)
);

-- version 3: owner queue of failed company-years (Module 11)
CREATE TABLE IF NOT EXISTS holds (
  id INTEGER PRIMARY KEY,
  symbol TEXT NOT NULL,
  fy TEXT NOT NULL,
  step TEXT NOT NULL,             -- download | validate | extract | classify
  attempt INTEGER NOT NULL,       -- 1 = first hold, 2+ = after the owner's replacement
  reason TEXT NOT NULL,           -- code, e.g. download_failed, pages_too_few
  detail TEXT,
  action_needed TEXT NOT NULL,
  status TEXT NOT NULL,           -- waiting_owner | blocked | retrying | resolved | skipped
  owner_note TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_holds_open ON holds(symbol, fy, status);

-- company-years the owner set aside by hand until their report is out (Waiting tab)
CREATE TABLE IF NOT EXISTS waiting (
  id          INTEGER PRIMARY KEY,
  symbol      TEXT NOT NULL,
  fy          TEXT NOT NULL,
  reason      TEXT NOT NULL,
  expected_by TEXT,                         -- ISO date the owner expects the report
  from_hold   TEXT,                         -- JSON copy of the hold it came from + prev_stage
  status      TEXT NOT NULL DEFAULT 'waiting',   -- waiting | moved_back | removed
  owner_note  TEXT,
  created_at  TEXT NOT NULL,
  closed_at   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_waiting_open ON waiting(symbol, fy) WHERE status = 'waiting';

-- version 5: remote OCR tasks (ocr.backend: azure). One row per page batch sent to the
-- Ubuntu OCR workers; the source of truth for OCR completion (Service Bus is at-least-once)
CREATE TABLE IF NOT EXISTS ocr_tasks (
  task_id             TEXT PRIMARY KEY,           -- uuid4, stable across redeliveries
  idempotency_key     TEXT UNIQUE NOT NULL,       -- sha256 of everything that changes the output
  company_id          INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year         TEXT NOT NULL,
  report_fingerprint  TEXT NOT NULL,              -- sha256 of the ordered part sha256 values
  source_sha256       TEXT NOT NULL,              -- this PDF part
  source_blob         TEXT NOT NULL,              -- container/name of the PDF part
  result_blob         TEXT,                       -- container/name of the result JSON
  part_index          INTEGER NOT NULL,
  mode                TEXT NOT NULL,              -- full_page | pictures
  language            TEXT NOT NULL,
  dpi                 INTEGER NOT NULL,
  pages_json          TEXT NOT NULL,              -- [{"local_page_index", "global_page_index"}]
  job_json            TEXT,                       -- mode extract: parts + report context
  page_count          INTEGER NOT NULL,
  ocr_profile_version TEXT NOT NULL,
  status              TEXT NOT NULL,   -- pending|published|processing|retrying|completed|dead_letter|cancelled
  attempt_count       INTEGER NOT NULL DEFAULT 0,
  worker_id           TEXT,
  worker_build        TEXT,
  last_error          TEXT,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  published_at        TEXT,
  started_at          TEXT,
  completed_at        TEXT
);
CREATE INDEX IF NOT EXISTS ix_ocr_tasks_status ON ocr_tasks(status);
CREATE INDEX IF NOT EXISTS ix_ocr_tasks_company ON ocr_tasks(company_id, fiscal_year);

-- version 5: background runs (fetch / extract / import ...) survive an API restart
CREATE TABLE IF NOT EXISTS processing_runs (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL,
  title         TEXT NOT NULL,
  status        TEXT NOT NULL,       -- running | done | failed | stopped | interrupted
  params_json   TEXT,
  progress_json TEXT,
  summary       TEXT,
  last_error    TEXT,
  started_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  finished_at   TEXT
);
CREATE TABLE IF NOT EXISTS processing_run_events (
  run_id     INTEGER NOT NULL REFERENCES processing_runs(id) ON DELETE CASCADE,
  seq        INTEGER NOT NULL,
  type       TEXT NOT NULL,
  ts         TEXT NOT NULL,
  event_json TEXT NOT NULL,
  PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_runs_status ON processing_runs(status);

CREATE INDEX IF NOT EXISTS ix_links_node ON company_links(node_id);
CREATE INDEX IF NOT EXISTS ix_links_company ON company_links(company_id, fiscal_year);
CREATE INDEX IF NOT EXISTS ix_links_proposal ON company_links(proposal_id);
CREATE INDEX IF NOT EXISTS ix_proposals_status ON proposals(status);
"""


def now() -> str:
    """Local time as ISO string, seconds precision (used for all timestamps we write)."""
    return datetime.now().isoformat(sep=" ", timespec="seconds")


# columns added to existing tables after version 1 (name, SQL type)
LINK_COLUMNS_V2 = [("is_main", "INTEGER"), ("revenue_basis", "TEXT"), ("revenue_table", "TEXT"),
                   ("as_printed", "TEXT"), ("unit_printed", "TEXT"),
                   ("revenue_prev_note", "TEXT"), ("growth_flag", "TEXT"), ("flags", "TEXT"),
                   ("source_url", "TEXT")]   # version 7: revenue_table "external"


def _migrate(conn: sqlite3.Connection) -> None:
    have = {r[1] for r in conn.execute("PRAGMA table_info(company_links)")}
    for name, sql_type in LINK_COLUMNS_V2:
        if name not in have:
            conn.execute(f"ALTER TABLE company_links ADD COLUMN {name} {sql_type}")
    # version 3: size NSE announced for the downloaded file (validation check V2)
    have = {r[1] for r in conn.execute("PRAGMA table_info(pipeline_status)")}
    if "expected_bytes" not in have:
        conn.execute("ALTER TABLE pipeline_status ADD COLUMN expected_bytes INTEGER")
    # version 4: a retired node remembers where it went (merge / clean-up), so old files still import
    have = {r[1] for r in conn.execute("PRAGMA table_info(taxonomy_nodes)")}
    if "merged_into" not in have:
        conn.execute("ALTER TABLE taxonomy_nodes ADD COLUMN merged_into INTEGER")
    # version 6: an OCR task can be a whole-report extraction job (remote_extract.py)
    have = {r[1] for r in conn.execute("PRAGMA table_info(ocr_tasks)")}
    if "job_json" not in have:
        conn.execute("ALTER TABLE ocr_tasks ADD COLUMN job_json TEXT")
    conn.execute("UPDATE schema_version SET version = ? WHERE version < ?",
                 (SCHEMA_VERSION, SCHEMA_VERSION))


_initialised: set[str] = set()   # database files whose schema this process has checked
BUSY_TIMEOUT_MS = 10_000


def _open(path: Path, check_same_thread: bool, readonly: bool) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True,
                               check_same_thread=check_same_thread,
                               timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        conn = sqlite3.connect(str(path), check_same_thread=check_same_thread,
                               timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if not readonly:
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init(path: Path | str) -> None:
    """Create tables if missing, run migrations, set WAL mode (stored in the file).

    Run once per process (API startup, each CLI command); :func:`connect` does it on the
    first connection to a file in this process, so scripts and tests need no extra call.
    """
    path = Path(path)
    memory = str(path) == ":memory:"
    if not memory:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = _open(path, True, False)
    try:
        _init_conn(conn, memory)
    finally:
        conn.close()
    if not memory:
        _initialised.add(str(path.resolve()))


def _init_conn(conn: sqlite3.Connection, memory: bool) -> None:
    if not memory:
        # WAL: readers never wait for a writer, and a writer never waits for readers
        conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 0:
        conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
    _migrate(conn)
    conn.commit()


def connect(path: Path | str, check_same_thread: bool = True,
            readonly: bool = False) -> sqlite3.Connection:
    """Open the database: row_factory, foreign keys, busy timeout. No schema work and no
    writes, except that the first connection to a file in this process runs :func:`init`.

    readonly=True opens the file with mode=ro (for GET requests): it never takes the
    write lock, so it is never blocked by a running job.
    """
    path = Path(path)
    if str(path) == ":memory:":
        conn = _open(path, check_same_thread, False)
        _init_conn(conn, True)
        return conn
    if str(path.resolve()) not in _initialised or not path.exists():
        init(path)
    return _open(path, check_same_thread, readonly)


def ensure_unclassified(conn: sqlite3.Connection) -> int:
    """Create the system node 'Unclassified' (level 1) if missing; return its id."""
    row = conn.execute("SELECT id FROM taxonomy_nodes WHERE parent_id IS NULL AND name = ?",
                       (UNCLASSIFIED,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO taxonomy_nodes (parent_id, name, level, description) VALUES (NULL, ?, 1, ?)",
        (UNCLASSIFIED, "System node: businesses waiting for a new sector to be approved"))
    conn.commit()
    return cur.lastrowid


def ensure_other(conn: sqlite3.Connection) -> int:
    """Create the system node 'Other Businesses' (level 1) if missing; return its id."""
    row = conn.execute("SELECT id FROM taxonomy_nodes WHERE parent_id IS NULL AND name = ?",
                       (OTHER,)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO taxonomy_nodes (parent_id, name, level, description) VALUES (NULL, ?, 1, ?)",
        (OTHER, "System bucket: businesses under the minimum share or with no revenue and no "
                "existing node. Shown on the company page, never in the sector tree"))
    return cur.lastrowid


def other_id(conn: sqlite3.Connection) -> int | None:
    """Id of the Other Businesses bucket, or None if it was never needed."""
    row = conn.execute("SELECT id FROM taxonomy_nodes WHERE parent_id IS NULL AND name = ?",
                       (OTHER,)).fetchone()
    return row["id"] if row else None


def live_node(conn: sqlite3.Connection, node_id: int) -> int | None:
    """Follow merged_into from a retired node to the node that replaced it (None if none)."""
    seen = set()
    while node_id is not None and node_id not in seen:
        seen.add(node_id)
        row = conn.execute("SELECT status, merged_into FROM taxonomy_nodes WHERE id = ?",
                           (node_id,)).fetchone()
        if row is None:
            return None
        if row["status"] == "approved":
            return node_id
        node_id = row["merged_into"]
    return None


def unclassified_id(conn: sqlite3.Connection) -> int | None:
    """Id of the Unclassified node, or None if init-db has not run."""
    row = conn.execute("SELECT id FROM taxonomy_nodes WHERE parent_id IS NULL AND name = ?",
                       (UNCLASSIFIED,)).fetchone()
    return row["id"] if row else None


def node_path(conn: sqlite3.Connection, node_id: int) -> list[str]:
    """Names from sector down to this node."""
    rows = conn.execute("""
        WITH RECURSIVE up(id, parent_id, name, depth) AS (
          SELECT id, parent_id, name, 0 FROM taxonomy_nodes WHERE id = ?
          UNION ALL
          SELECT t.id, t.parent_id, t.name, up.depth + 1
          FROM taxonomy_nodes t JOIN up ON t.id = up.parent_id)
        SELECT name FROM up ORDER BY depth DESC""", (node_id,)).fetchall()
    return [r["name"] for r in rows]


def children(conn: sqlite3.Connection, parent_id: int | None) -> list[sqlite3.Row]:
    """Approved children of a node; parent_id None = sectors (Unclassified excluded)."""
    if parent_id is None:
        return conn.execute(
            "SELECT * FROM taxonomy_nodes WHERE parent_id IS NULL AND status = 'approved' "
            "AND name NOT IN (?, ?) ORDER BY name", SYSTEM_NODES).fetchall()
    return conn.execute(
        "SELECT * FROM taxonomy_nodes WHERE parent_id = ? AND status = 'approved' ORDER BY name",
        (parent_id,)).fetchall()


def norm(name: str) -> str:
    """Normalise a node name for matching: trimmed, lower case, '&' = 'and', single spaces."""
    s = (name or "").strip().lower().replace("&", " and ")
    return " ".join(s.split())


def aliases(conn: sqlite3.Connection, node_id: int) -> list[str]:
    """Aliases of one node."""
    return [r["alias"] for r in conn.execute(
        "SELECT alias FROM node_aliases WHERE node_id = ? ORDER BY alias", (node_id,))]


def find_child(conn: sqlite3.Connection, parent_id: int | None, name: str) -> int | None:
    """Approved child of parent whose name or alias matches name (normalised)."""
    target = norm(name)
    for row in children(conn, parent_id):
        if norm(row["name"]) == target or any(norm(a) == target for a in aliases(conn, row["id"])):
            return row["id"]
    return None


def find_node_by_path(conn: sqlite3.Connection, names: list[str]) -> int | None:
    """Walk the tree by exact name or alias, case-insensitive."""
    parent: int | None = None
    for name in names:
        parent = find_child(conn, parent, name)
        if parent is None:
            return None
    return parent


def set_stage(conn: sqlite3.Connection, company_id: int, fy: str, stage: str,
              message: str | None = None, report_path: str | None = None,
              commit: bool = True) -> None:
    """Insert or update pipeline_status for one company-year."""
    conn.execute("""
        INSERT INTO pipeline_status (company_id, fiscal_year, stage, message, report_path, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (company_id, fiscal_year) DO UPDATE SET
          stage = excluded.stage, message = excluded.message,
          report_path = COALESCE(excluded.report_path, pipeline_status.report_path),
          updated_at = excluded.updated_at""",
                 (company_id, fy, stage, message, report_path, now()))
    if commit:
        conn.commit()


def get_stage(conn: sqlite3.Connection, company_id: int, fy: str) -> sqlite3.Row | None:
    """pipeline_status row for one company-year, or None."""
    return conn.execute("SELECT * FROM pipeline_status WHERE company_id = ? AND fiscal_year = ?",
                        (company_id, fy)).fetchone()


def subtree_ids(conn: sqlite3.Connection, node_id: int) -> list[int]:
    """Node and all descendants (recursive CTE)."""
    rows = conn.execute("""
        WITH RECURSIVE sub(id) AS (
          SELECT ? UNION ALL
          SELECT t.id FROM taxonomy_nodes t JOIN sub ON t.parent_id = sub.id)
        SELECT id FROM sub""", (node_id,)).fetchall()
    return [r["id"] for r in rows]


def company_by_symbol(conn: sqlite3.Connection, symbol: str) -> sqlite3.Row | None:
    """Company row by NSE symbol (case-insensitive)."""
    return conn.execute("SELECT * FROM companies WHERE symbol = ?",
                        (symbol.strip().upper(),)).fetchone()
