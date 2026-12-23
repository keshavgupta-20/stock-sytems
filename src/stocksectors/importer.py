"""Module 5: import data/<SYMBOL>/businesses_<FY>.json into the database.

All-or-nothing: a hard error rolls back and sets stage import_failed; warnings are
stored in pipeline_status.message and the import goes ahead.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from jsonschema import Draft202012Validator
from rapidfuzz import fuzz

from . import db, screener_pnl, shares, taxonomy
from .config import SCHEMA_PATH, fy_end_date, fy_shift, get_config
from .extract import page_texts, pages_included

FILE_RE = re.compile(r"^businesses_(FY\d{2})\.json$")
OTHERS_NAMES = {"others", "other", "miscellaneous", "other businesses"}


class ImportFailed(Exception):
    """Hard validation error: nothing is written."""


class HoldNeeded(Exception):
    """The file is valid but the owner must decide (Module 11 classify hold): nothing is
    written. ``reason`` is the hold reason code."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


OWNER_DEFAULTS = {"evidence_page": 0, "confidence": 1.0}


@dataclass
class ImportResult:
    """Outcome of one file import."""
    symbol: str
    fy: str
    status: str = "imported"          # imported | failed | on_hold | needs_confirmation | skipped
    businesses: int = 0
    proposals_created: int = 0
    proposals_reused: int = 0
    warnings: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    error: str | None = None

    def summary(self) -> str:
        """One line for the terminal / UI."""
        if self.status == "failed":
            return f"{self.symbol} {self.fy}: FAILED - {self.error}"
        if self.status == "on_hold":
            return f"{self.symbol} {self.fy}: ON HOLD - {self.error}"
        if self.status == "needs_confirmation":
            return f"{self.symbol} {self.fy}: not imported - {self.error}"
        if self.status == "skipped":
            return f"{self.symbol} {self.fy}: skipped (already imported)"
        return (f"{self.symbol} {self.fy}: {self.businesses} businesses, "
                f"{self.proposals_created} proposals created, {self.proposals_reused} reused, "
                f"{len(self.warnings)} warnings, {len(self.alerts)} alerts")


_validator: Draft202012Validator | None = None


def _schema_validator() -> Draft202012Validator:
    global _validator
    if _validator is None:
        _validator = Draft202012Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    return _validator


# ------------------------------------------------------------------ step 1: validate
def load_and_validate(conn: sqlite3.Connection, path: Path, symbol: str, fy: str) -> dict:
    """Parse and validate a businesses file; raises ImportFailed on any hard error."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ImportFailed(f"JSON does not parse: {e}")
    if isinstance(data, dict) and data.get("source") == "owner":
        for b in data.get("businesses") or []:
            if isinstance(b, dict):
                for key, value in OWNER_DEFAULTS.items():
                    b.setdefault(key, value)
    errors = sorted(_schema_validator().iter_errors(data), key=lambda e: list(e.path))
    if errors:
        msgs = [f"{'/'.join(str(p) for p in e.path) or '(root)'}: {e.message}" for e in errors[:3]]
        raise ImportFailed("schema: " + "; ".join(msgs))
    if data["symbol"].upper() != symbol or data["fiscal_year"] != fy:
        raise ImportFailed(f"file says {data['symbol']} {data['fiscal_year']} but is stored as "
                           f"{symbol}/businesses_{fy}.json")
    names = [b["business_name"].strip().lower() for b in data["businesses"]]
    dupes = {n for n in names if names.count(n) > 1}
    if dupes:
        raise ImportFailed(f"business_name repeated: {', '.join(sorted(dupes))}")
    unclassified = db.unclassified_id(conn)
    owner = data.get("source") == "owner"
    for b in data["businesses"]:
        _validate_path(conn, b["business_name"], b["path"], unclassified, owner)
    return data


def _is_new(e: dict) -> bool:
    return e.get("new", False) or e.get("node_id") is None


def _validate_path(conn: sqlite3.Connection, business: str, path: list[dict],
                   unclassified: int | None, owner: bool = False) -> None:
    levels = [e["level"] for e in path]
    if levels != list(range(1, len(path) + 1)):
        raise ImportFailed(f"'{business}': path levels must run 1, 2, 3... (got {levels})")
    tcfg = get_config().taxonomy
    other = db.other_id(conn)
    seen_new = False
    prev_node: int | None = None
    for e in path:
        is_new = _is_new(e)
        if seen_new and not is_new:
            raise ImportFailed(f"'{business}': level {e['level']} uses node {e.get('node_id')} "
                               "below a NEW level; every deeper level must also be new")
        if is_new and not seen_new:
            found = db.find_child(conn, prev_node, e["name"])
            if found:  # marked new but the tree already has it: not a new node
                prev_node = found
                continue
        if is_new:
            if e["level"] > tcfg.max_depth:
                raise ImportFailed(f"'{business}': new level {e['level']} '{e['name']}' is deeper "
                                   f"than {tcfg.max_depth} levels (Sector > Industry > "
                                   "Sub-industry). Stop at an existing node instead")
            if not seen_new and not owner and db.norm(e["name"]) not in OTHERS_NAMES:
                _check_reuse(conn, business, e, prev_node, tcfg.closest_required)
            seen_new = True
            continue
        live = db.live_node(conn, e["node_id"])
        if live is not None and live == other:
            return  # node was removed; the business goes to the Other bucket
        node = conn.execute("SELECT * FROM taxonomy_nodes WHERE id = ?", (live,)).fetchone() \
            if live is not None else None
        if node is None or node["id"] == unclassified:
            raise ImportFailed(f"'{business}': node_id {e['node_id']} is not an approved node in "
                               "the tree. Re-export the taxonomy and re-run the AI step")
        if node["parent_id"] != prev_node:
            raise ImportFailed(f"'{business}': node {node['id']} ({node['name']}) is not a child "
                               f"of the node chosen at level {e['level'] - 1}")
        prev_node = node["id"]


def _check_reuse(conn: sqlite3.Connection, business: str, e: dict, parent: int | None,
                 required: int) -> None:
    """A NEW node must show the closest existing nodes and say why none of them fits."""
    siblings = db.children(conn, parent)
    need = min(required, len(siblings))
    closest = [c for c in (e.get("closest") or [])
               if db.live_node(conn, c) is not None]
    if need and len(closest) < need:
        raise ImportFailed(f"'{business}': new node '{e['name']}' must list the {need} closest "
                           f"existing nodes in 'closest' (got {len(closest)}). Reuse one of them "
                           "if it fits")
    if need and not (e.get("why_not_closest") or "").strip():
        raise ImportFailed(f"'{business}': new node '{e['name']}' needs 'why_not_closest': why "
                           "none of the closest existing nodes fits")


# ------------------------------------------------------------------ step 2: resolve
class _Resolver:
    """Resolves path entries to nodes or proposals inside one import."""

    def __init__(self, conn: sqlite3.Connection, company_id: int, fy: str, result: ImportResult,
                 owner: bool = False):
        self.conn, self.company_id, self.fy, self.result = conn, company_id, fy, result
        self.owner = owner              # owner's own sectors: new nodes, no proposals
        self.nodes_created: list[str] = []
        self.created: set[int] = set()
        self.reused: set[int] = set()
        self.cfg = get_config()

    def resolve(self, business: dict, no_new: str | None = None) -> tuple[int | None, int | None]:
        """Return (deepest approved node id, deepest proposal id) for one business path.
        ``no_new``: reason a new node may not be created; the business then goes to the
        Other Businesses bucket instead of a proposal."""
        parent: tuple[str, int] | None = None
        node_id: int | None = None
        proposal_id: int | None = None
        name = business["business_name"]
        for e in business["path"]:
            if not _is_new(e):
                live = db.live_node(self.conn, e["node_id"])
                if live is not None and live == db.other_id(self.conn):
                    self.result.warnings.append(f"'{name}': node {e['node_id']} was removed from "
                                                "the tree; business put in Other businesses")
                    return live, None
                node = self.conn.execute("SELECT name FROM taxonomy_nodes WHERE id = ?",
                                         (live,)).fetchone()
                if live != e["node_id"]:
                    self.result.warnings.append(f"'{name}': node {e['node_id']} was merged into "
                                                f"{live} ({node['name']})")
                elif db.norm(node["name"]) != db.norm(e["name"]):
                    self.result.warnings.append(
                        f"'{name}': level {e['level']} says '{e['name']}' "
                        f"but node {e['node_id']} is '{node['name']}'")
                parent, node_id = ("node", live), live
                continue
            if db.norm(e["name"]) in OTHERS_NAMES:
                return db.ensure_other(self.conn), None  # the company's Other businesses
            if parent is None or parent[0] == "node":
                found = db.find_child(self.conn, parent[1] if parent else None, e["name"])
                if found:
                    parent, node_id = ("node", found), found
                    continue
            if self.owner and (parent is None or parent[0] == "node"):
                node_id = self._owner_node(parent[1] if parent else None, e)
                parent = ("node", node_id)
                continue
            if no_new and (parent is None or parent[0] == "node"):
                self.result.warnings.append(f"'{name}': no new node '{e['name']}' ({no_new}); "
                                            "put in Other businesses")
                return db.ensure_other(self.conn), None
            proposal_id = self._proposal(parent, e, business)
            parent = ("proposal", proposal_id)
        return node_id, proposal_id

    def _owner_node(self, parent_id: int | None, entry: dict) -> int:
        """Create a tree node the owner named (set-sectors), without a proposal."""
        from .proposals import ProposalError, _create_node
        level = 1 if parent_id is None else self.conn.execute(
            "SELECT level FROM taxonomy_nodes WHERE id = ?", (parent_id,)).fetchone()[0] + 1
        try:
            node_id = _create_node(self.conn, parent_id, level, entry["name"],
                                   entry.get("description"))
        except ProposalError as e:
            raise ImportFailed(str(e)) from e
        self.nodes_created.append(" > ".join(db.node_path(self.conn, node_id)))
        return node_id

    def _proposal(self, parent: tuple[str, int] | None, entry: dict, business: dict) -> int:
        pnode = parent[1] if parent and parent[0] == "node" else None
        pprop = parent[1] if parent and parent[0] == "proposal" else None
        for r in self.conn.execute(
                "SELECT id, proposed_name FROM proposals WHERE status = 'pending' AND "
                "parent_node_id IS ? AND parent_proposal_id IS ?", (pnode, pprop)):
            if db.norm(r["proposed_name"]) == db.norm(entry["name"]):
                if r["id"] not in self.created:
                    self.reused.add(r["id"])
                return r["id"]
        closest = taxonomy.closest_matches(self.conn, entry["name"], entry["level"])
        cur = self.conn.execute("""
            INSERT INTO proposals (company_id, fiscal_year, proposed_name, parent_node_id,
              parent_proposal_id, proposed_level, description, reason, evidence_page,
              closest_matches, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (self.company_id, self.fy, entry["name"].strip(), pnode, pprop, entry["level"],
             entry.get("description"), _proposal_reason(self.conn, business, entry),
             business.get("evidence_page"),
             json.dumps(closest), db.now()))
        self.created.add(cur.lastrowid)
        if closest and closest[0]["score"] >= self.cfg.matching.similar_threshold:
            self.result.warnings.append(f"proposal '{entry['name']}' looks like "
                                        f"{closest[0]['path']} (score {closest[0]['score']})")
        return cur.lastrowid


# ------------------------------------------------------------------ step 3: revenue
def _keep(value: float | None, page: int | None, included: set[int], label: str,
          warnings: list[str]) -> float | None:
    if value is None:
        return None
    if page is None or page not in included:
        warnings.append(f"{label}: revenue {value} dropped (page {page} is not in PAGES_INCLUDED)")
        return None
    return float(value)


def _external_figures(b: dict, name: str, cfg) -> tuple[float | None, float | None]:
    """revenue_table "external": a figure the report does not print, copied from another
    source (investor presentation, results filing, company website). It needs the https
    source_url and as_printed + unit_printed that convert to revenue_cr."""
    url = (b.get("source_url") or "").strip()
    if not url.startswith("https://"):
        raise ImportFailed(f"{name}: revenue_table external needs source_url (https://...)")
    rev = b.get("revenue_cr")
    if rev is None:
        return None, None
    problem = verify_printed(b.get("as_printed"), b.get("unit_printed"), float(rev),
                             b.get("as_printed") or "", cfg.shares.verify_tolerance_pct)
    if problem:
        raise ImportFailed(f"{name}: external figure: {problem}")
    prev = b.get("revenue_prev_cr")
    return float(rev), float(prev) if prev is not None else None


def _check_other_bucket(rows: list[dict], share_list: list[float | None], other_node: int,
                        cfg) -> None:
    """Hold when Other businesses (small businesses + the rest no named business explains)
    would hold other_bucket_max_pct % of revenue or more."""
    limit = float(getattr(cfg.taxonomy, "other_bucket_max_pct", 0) or 0)
    if not limit:
        return
    parts = [(r["name"], s) for r, s in zip(rows, share_list)
             if r.get("node") == other_node and s]
    total = sum(s for _, s in parts)
    if total >= limit:
        listed = ", ".join(f"{n} {s:.1f}%" for n, s in sorted(parts, key=lambda x: -x[1]))
        raise HoldNeeded("other_too_large",
                         f"Other businesses would hold {total:.1f}% of revenue ({listed}); "
                         f"under {limit:g}% is allowed. Split it into named businesses from "
                         "the report or an external source (revenue_table external), or Force")


def _xbrl_revenue(conn: sqlite3.Connection, company_id: int, fy: str,
                  segment: str | None, consolidated: bool) -> float | None:
    if not segment:
        return None
    rows = conn.execute(
        "SELECT segment_name, revenue_cr FROM segment_facts WHERE company_id = ? AND "
        "period_end = ? AND consolidated = ? AND revenue_cr IS NOT NULL AND "
        "column_type IN ('previous_year', 'ytd_current', 'full_year')",
        (company_id, fy_end_date(fy), 1 if consolidated else 0)).fetchall()
    best = max(rows, key=lambda r: fuzz.ratio(db.norm(r["segment_name"]), db.norm(segment)),
               default=None)
    if best and fuzz.ratio(db.norm(best["segment_name"]), db.norm(segment)) >= 90:
        return best["revenue_cr"]
    return None


# ------------------------------------------------------------------ number check
UNIT_TO_CR = {"crore": 1.0, "lakh": 0.01, "million": 0.1, "billion": 100.0,
              "thousand": 1e-4, "rupees": 1e-7}
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_TERM = re.compile(r"([+\-\u2212]?)\s*(\d[\d,]*(?:\.\d+)?)")


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def verify_printed(as_printed: str | None, unit: str | None, revenue_cr: float,
                   page_text: str | None, tol_pct: float) -> str | None:
    """None if as_printed is on the page and converts to revenue_cr, else the problem.

    as_printed may be one printed number ('21,809.19') or a sum/difference of printed
    numbers ('11,635.93 - 4,047.29'); every number must appear on the page.
    """
    if not as_printed:
        return "as_printed missing"
    if unit not in UNIT_TO_CR:
        return "unit_printed missing"
    if page_text is None:
        return "page not in the pages file"
    terms = _TERM.findall(as_printed)
    if not terms:
        return f"no number in as_printed '{as_printed}'"
    on_page = {v for v in (_num(t) for t in _NUM.findall(page_text)) if v is not None}
    value = 0.0
    for sign, digits in terms:
        v = _num(digits)
        if v is None or v not in on_page:
            return f"'{digits}' is not on the page"
        value += -v if sign in "-\u2212" and sign else v
    converted = value * UNIT_TO_CR[unit]
    if revenue_cr and abs(converted - revenue_cr) / abs(revenue_cr) * 100 > tol_pct:
        return (f"'{as_printed}' {unit} = {converted:,.2f} cr, but revenue_cr is "
                f"{revenue_cr:,.2f}")
    return None


def _keep_owner(value: float | None, page: int | None, included: set[int], label: str,
                warnings: list[str]) -> float | None:
    """Owner's figures are kept as given (no page check)."""
    return None if value is None else float(value)


def _check_reconciled(share_list: list[float | None], cover: float, total: float | None) -> None:
    """Rule R5: when every business has a revenue and the total is known, the businesses
    must add up to the total (100 +/- sum_tolerance %). Raises HoldNeeded otherwise."""
    cfg = get_config().shares
    known = [s for s in share_list if s is not None]
    if total is None or not known:
        return
    if cover > cfg.over_100_pct or (None not in share_list and
                                    abs(sum(known) - 100) > cfg.sum_tolerance):
        more = sum(known) > 100
        raise HoldNeeded("revenue_not_reconciled",
                         f"business revenues add up to {sum(known):.1f}% of total revenue "
                         f"{total:,.2f} cr (allowed 100 +/- {cfg.sum_tolerance}%)"
                         + ("; more than the total: check for gross or joint-venture figures, "
                            "then fix the file or Force" if more else ""))


# ------------------------------------------------------------------ steps 4-6
def _screener_totals(symbol: str, fy: str, data: dict, pages_file: Path) -> dict:
    """Total revenue for a report without a statement of profit and loss: accepted only
    when the pages file says so and the figures match screener_pnl_<FY>.json."""
    head = pages_file.read_text(encoding="utf-8")[:3000] if pages_file.exists() else ""
    if "# TOTAL_REVENUE_SOURCE: screener" not in head:
        raise ImportFailed(f"total_revenue_source is screener, but pages_{fy}.txt does not say "
                           "the report has no P&L: take total revenue from the report's pages")
    rec = screener_pnl.load(symbol, fy)
    total, prev = data.get("total_revenue_cr"), data.get("total_revenue_prev_cr")
    problem = screener_pnl.check_copied(rec, fy, total, prev)
    if problem:
        raise ImportFailed(f"total revenue from Screener: {problem}")
    return {"total": float(total), "total_prev": float(prev) if prev is not None else None,
            "record": rec}


def _write_financials(conn: sqlite3.Connection, company_id: int, fy: str, data: dict,
                      total: float | None, total_prev: float | None,
                      screener: dict | None = None) -> None:
    """``screener``: the screener_pnl_<FY>.json record when total revenue came from it."""
    basis = screener["basis"] if screener else data.get("basis", "consolidated")
    source = ("screener" if screener else
              "owner" if data.get("source") == "owner" else "annual_report")
    conn.execute("DELETE FROM company_financials WHERE company_id = ? AND source_report_fy = ?",
                 (company_id, fy))
    for year, value, page in ((fy, total, data.get("total_revenue_page")),
                              (fy_shift(fy, -1), total_prev, data.get("total_revenue_prev_page"))):
        if value is not None:
            conn.execute("INSERT INTO company_financials VALUES (?,?,?,?,?,?,?)",
                         (company_id, year, fy, basis, value, None if screener else page,
                          source))


def change_alerts(conn: sqlite3.Connection, company_id: int, fy: str) -> list[str]:
    """Compare with the other fiscal year: Primary sector change, big share moves."""
    cfg = get_config()
    others = [y for y in cfg.years if y != fy]
    if not others:
        return []
    other = others[0]
    older, newer = sorted([fy, other])

    def year_data(year: str) -> tuple[str | None, dict[int, float]]:
        rows = conn.execute("SELECT node_id, role, revenue_share FROM company_links "
                            "WHERE company_id = ? AND fiscal_year = ?", (company_id, year)).fetchall()
        primary = next((db.node_path(conn, r["node_id"])[0] for r in rows
                        if r["role"] == "Primary"), None)
        by_node: dict[int, float] = {}
        for r in rows:
            if r["revenue_share"] is not None:
                by_node[r["node_id"]] = by_node.get(r["node_id"], 0) + r["revenue_share"]
        return primary, by_node

    p_old, s_old = year_data(older)
    p_new, s_new = year_data(newer)
    alerts = []
    if p_old and p_new and p_old != p_new:
        alerts.append(f"ALERT: Primary sector changed: {p_old} ({older}) -> {p_new} ({newer})")
    if s_old and s_new:
        for nid in sorted(set(s_old) | set(s_new)):
            a, b = s_old.get(nid, 0.0), s_new.get(nid, 0.0)
            if abs(b - a) > cfg.alerts.share_move_points:
                alerts.append(f"ALERT: {' > '.join(db.node_path(conn, nid))} share moved "
                              f"{a:.1f}% -> {b:.1f}% ({older} to {newer})")
    return alerts


def _proposal_reason(conn: sqlite3.Connection, business: dict, entry: dict) -> str | None:
    """Business reason plus the AI's 'closest existing nodes and why none fits'."""
    parts = [business.get("reason") or ""]
    names = []
    for c in entry.get("closest") or []:
        live = db.live_node(conn, c)
        if live is not None:
            names.append(" > ".join(db.node_path(conn, live)))
    if names:
        parts.append("Closest: " + "; ".join(names))
    if (entry.get("why_not_closest") or "").strip():
        parts.append("Why not: " + entry["why_not_closest"].strip())
    return " | ".join(p for p in parts if p) or None


def source_of(owner: bool) -> str:
    return "owner" if owner else "annual_report"


def _fill_residual(r: dict, rows: list[dict], total: float | None, total_prev: float | None,
                   cfg, w: list[str]) -> None:
    """The 'Other' business = total revenue minus every other business (each year).
    A figure the file gives is only compared; the computed one is stored."""
    others = [x for x in rows if not x.get("residual")]

    def rest(tot: float | None, key: str) -> float | None:
        vals = [x[key] for x in others]
        if tot is None or any(v is None for v in vals):
            return None
        return round(tot - sum(vals), 4)

    rev, prev = rest(total, "rev"), rest(total_prev, "prev")
    given = r["b"].get("revenue_cr")
    if rev is None:
        w.append(f"{r['name']}: residual not computed (total or another business has no figure)")
    elif rev < 0:
        w.append(f"{r['name']}: businesses add up to more than the total; residual {rev:,.2f} cr "
                 "set to nothing")
        rev = None
    elif given is not None and abs(given - rev) > max(0.5, abs(rev) * 0.005):
        w.append(f"{r['name']}: file says {given:,.2f} cr but total minus the other businesses "
                 f"is {rev:,.2f} cr; the computed figure is used")
    if prev is not None and prev < 0:
        prev = None
    g, gflag = shares.growth(rev, prev, cfg.growth.prev_min_pct, cfg.growth.min_pct,
                             cfg.growth.max_pct)
    r.update(rev=rev, prev=prev, growth=g, growth_flag=gflag)
    if rev is not None:
        w.append(f"{r['name']}: residual {rev:,.2f} cr (total minus the other businesses) put in "
                 "Other businesses")
        if total and rev / total * 100 > 20:
            r["flags"].append("large_residual")
            w.append(f"{r['name']}: large_residual: {rev / total * 100:.1f}% of revenue is not "
                     "explained by a named business")


def _add_auto_residual(rows: list[dict], data: dict, total: float | None,
                       total_prev: float | None, owner: bool, cfg, w: list[str]) -> None:
    """Businesses that add up to LESS than total revenue: the rest becomes an 'Others'
    business in the company's Other bucket (no sector), instead of a hold. Only when every
    business has a figure (a business without one may be the missing part) and the file has
    no residual business of its own. Adding up to MORE than the total still waits for the owner."""
    if not total or not rows or any(r.get("residual") for r in rows):
        return
    if any(r["rev"] is None for r in rows):
        return
    gap = total - sum(r["rev"] for r in rows)
    if gap <= max(0.5, total * 0.005):
        return
    names = {db.norm(r["name"]) for r in rows}
    name = "Others" if db.norm("Others") not in names else "Other revenue (not split in report)"
    r = {"name": name, "residual": True, "source": source_of(owner), "profit": None,
         "flags": ["residual", "auto_residual"],
         "b": {"business_name": name, "revenue_basis": "residual", "revenue_table": "residual",
               "description": "Revenue the report does not split by business (total minus the "
                              "named businesses), added by the importer",
               "evidence_page": data.get("total_revenue_page")}}
    _fill_residual(r, rows, total, total_prev, cfg, w)
    rows.append(r)
    w.append(f"auto_residual: named businesses cover {(total - gap) / total * 100:.1f}% of "
             f"revenue; the rest ({gap:,.2f} cr) added as '{name}' in Other businesses")


def _write_links(conn: sqlite3.Connection, company_id: int, fy: str, data: dict,
                 result: ImportResult, force: bool = False) -> None:
    cfg = get_config()
    owner = data.get("source") == "owner"
    symbol = data["symbol"].upper()
    pages_file = cfg.paths.data / symbol / f"pages_{fy}.txt"
    included = pages_included(pages_file)
    texts = page_texts(pages_file)
    if not included and not owner:
        result.warnings.append(f"pages_{fy}.txt missing or has no PAGES_INCLUDED; "
                               "all revenue figures dropped")
    w = result.warnings
    keep = _keep_owner if owner else _keep
    screener = None
    if data.get("total_revenue_source") == "screener" and not owner:
        # no P&L in the report: total revenue was copied from screener_pnl_<FY>.json
        screener = _screener_totals(symbol, fy, data, pages_file)
        total, total_prev = screener["total"], screener["total_prev"]
    else:
        total = keep(data.get("total_revenue_cr"), data.get("total_revenue_page"), included,
                     "total", w)
        total_prev = keep(data.get("total_revenue_prev_cr"),
                          data.get("total_revenue_prev_page"), included,
                          "total previous year", w)
    consolidated = data.get("basis", "consolidated") == "consolidated"
    resolver = _Resolver(conn, company_id, fy, result, owner=owner)
    unclassified = db.unclassified_id(conn) or db.ensure_unclassified(conn)
    rows = []
    residuals = [b for b in data["businesses"] if b.get("revenue_basis") == "residual"]
    if len(residuals) > 1:
        raise ImportFailed("only one business may have revenue_basis 'residual' (the Other business)")
    for b in data["businesses"]:
        name = b["business_name"].strip()
        if b.get("revenue_basis") == "residual":
            rows.append({"name": name, "b": b, "residual": True, "source": source_of(owner),
                         "profit": None, "flags": ["residual"]})
            continue
        external = b.get("revenue_table") == "external" and not owner
        if external:      # not in the report: copied from the page at source_url
            rev, prev = _external_figures(b, name, cfg)
        else:
            rev = keep(b.get("revenue_cr"), b.get("revenue_page"), included, name, w)
            prev = keep(b.get("revenue_prev_cr"), b.get("revenue_prev_page"), included,
                        f"{name} previous year", w)
        source = "owner" if owner else "external" if external else "annual_report"
        xbrl = None if owner or external else _xbrl_revenue(
            conn, company_id, fy, b.get("reported_segment"), consolidated)
        if xbrl is not None:
            rev, source = xbrl, "xbrl"
        flags: list[str] = ["external_figure"] if external and rev is not None else []
        if external and rev is not None:
            w.append(f"{name}: external_figure {rev:,.2f} cr from {b.get('source_url')}")
        if rev is not None and source == "annual_report":
            problem = verify_printed(b.get("as_printed"), b.get("unit_printed"), rev,
                                     texts.get(b.get("revenue_page")),
                                     cfg.shares.verify_tolerance_pct)
            if problem:
                flags.append("number_not_on_page")
                w.append(f"{name}: number_not_on_page ({problem}, page {b.get('revenue_page')})")
        if rev is not None and prev is None:
            flags.append("prev_missing")
            note = b.get("revenue_prev_note")
            w.append(f"{name}: prev_missing" + (f" ({note})" if note else ""))
        g, gflag = shares.growth(rev, prev, cfg.growth.prev_min_pct, cfg.growth.min_pct,
                                 cfg.growth.max_pct)
        if gflag and prev is not None:
            w.append(f"{name}: growth not_comparable ({prev:,.2f} -> {rev:,.2f} cr)")
        rows.append({"name": name, "b": b, "rev": rev, "prev": prev, "source": source,
                     "profit": b.get("profit_cr") if rev is not None else None,
                     "growth": g, "growth_flag": gflag, "flags": flags})
    for r in rows:
        if r.get("residual"):
            _fill_residual(r, rows, total, total_prev, cfg, w)
    _add_auto_residual(rows, data, total, total_prev, owner, cfg, w)
    revenues = [r["rev"] for r in rows]
    share_list = shares.compute_shares(revenues, total)
    # sector nodes: every business with a revenue figure gets its sector, whatever its size
    # (other_max_pct 0, the default). Set other_max_pct > 0 to stop a business under that %
    # from creating a NEW node. No node is ever created without revenue.
    other_max = float(getattr(cfg.taxonomy, "other_max_pct", 0) or 0)
    for r, share in zip(rows, share_list):
        if r.get("residual") or db.norm(r["name"]) in OTHERS_NAMES:
            r["node"], r["proposal"] = db.ensure_other(conn), None  # the company's Other bucket
            continue
        no_new = None
        if not owner and r["rev"] is None:
            no_new = "no revenue figure"
        elif not owner and other_max and share is not None and share < other_max:
            no_new = f"{share:.1f}% of revenue, under {other_max}%"
        node_id, proposal_id = resolver.resolve(r["b"], no_new=no_new)
        r["node"], r["proposal"] = node_id or unclassified, proposal_id
    if not owner and not force:
        _check_other_bucket(rows, share_list, db.other_id(conn), cfg)
    known = [s for s in share_list if s is not None]
    cover = shares.coverage(share_list) if known else 0.0
    company_flags: list[str] = []
    if any("external_figure" in r["flags"] for r in rows):
        company_flags.append("external_figures")
    if known and None in revenues and total is None:
        w.append("partial revenue: shares computed against the known businesses only")
    if any(s > 100 for s in known):
        w.append("a share is above 100%: check lakh/crore conversion")
    if None not in share_list and known:
        tol = cfg.shares.sum_tolerance
        if abs(sum(known) - 100) > tol:
            w.append(f"shares total {sum(known):.1f}%, outside 100 +/- {tol}")
    if cover < cfg.shares.coverage_min:
        company_flags.append("incomplete_revenue")
        w.append(f"incomplete_revenue: known revenue covers {cover:.1f}% of the total; "
                 "Primary is the business marked is_main_business")
    if not owner and not force and cfg.holds.hold_on_unreconciled:
        _check_reconciled(share_list, cover, total)
    if cover > cfg.shares.over_100_pct:
        company_flags.append("shares_over_100")
        w.append(f"shares_over_100: shares total {cover:.1f}% (gross segment figures or "
                 "overlapping tables?)")
    tables = sorted({r["b"].get("revenue_table") for r in rows
                     if r["rev"] is not None and r["b"].get("revenue_table")
                     and not r.get("residual") and r["b"].get("revenue_table") != "external"})
    if len(tables) > 1:
        company_flags.append("mixed_tables")
        w.append(f"mixed_tables: revenue taken from {', '.join(tables)}")
    is_main = [bool(r["b"].get("is_main_business")) for r in rows]
    if sum(is_main) > 1:
        w.append("more than one business has is_main_business; the first one is used")
    roles = shares.assign_roles(share_list, cfg.shares.primary_min, cfg.shares.secondary_min,
                                is_main, cfg.shares.coverage_min)
    conn.execute("DELETE FROM company_links WHERE company_id = ? AND fiscal_year = ?",
                 (company_id, fy))
    other_node = db.other_id(conn)
    for r, share, role, main in zip(rows, share_list, roles, is_main):
        b = r["b"]
        if r["node"] == other_node and not main:
            role = "Other"
        conn.execute("""
            INSERT INTO company_links (company_id, fiscal_year, business_name, description,
              node_id, proposal_id, revenue_cr, revenue_prev_cr, growth_pct, revenue_share,
              profit_cr, role, revenue_source, evidence_page, confidence, created_at,
              is_main, revenue_basis, revenue_table, as_printed, unit_printed,
              revenue_prev_note, growth_flag, flags, source_url)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (company_id, fy, r["name"], b.get("description"), r["node"], r["proposal"],
             r["rev"], r["prev"], r["growth"], share, r["profit"],
             role, r["source"], b.get("evidence_page") or None, b.get("confidence"), db.now(),
             int(main), b.get("revenue_basis"), b.get("revenue_table"), b.get("as_printed"),
             b.get("unit_printed"), b.get("revenue_prev_note"), r["growth_flag"],
             ",".join(r["flags"]) or None,
             b.get("source_url") if r["source"] == "external" else None))
    conn.execute("""
        INSERT OR REPLACE INTO company_checks (company_id, fiscal_year, coverage_pct,
          shares_total_pct, flags, revenue_table, ai_checks) VALUES (?,?,?,?,?,?,?)""",
        (company_id, fy, cover if total else None, sum(known) if known else None,
         ",".join(company_flags) or None, ", ".join(tables) or None,
         json.dumps(data["checks"]) if data.get("checks") else None))
    _write_financials(conn, company_id, fy, data, total, total_prev,
                      screener["record"] if screener else None)
    result.businesses = len(rows)
    if resolver.nodes_created:
        w.append("nodes created from the owner's sectors: " + "; ".join(resolver.nodes_created))
    result.proposals_created = len(resolver.created)
    result.proposals_reused = len(resolver.reused)


# ------------------------------------------------------------------ entry points
def import_file(conn: sqlite3.Connection, path: Path, replace_manual: bool = False,
                force: bool = False) -> ImportResult:
    """Import one businesses_<FY>.json (all-or-nothing).

    A file the importer refuses, a file marked needs_owner, or business revenues that do
    not add up to the total put the company-year on hold (Module 11, step classify).
    ``force`` (resume --force) imports past needs_owner and the revenue check.
    """
    from . import holds
    path = Path(path)
    symbol = path.parent.name.upper()
    m = FILE_RE.match(path.name)
    result = ImportResult(symbol, m.group(1) if m else "?")
    company = db.company_by_symbol(conn, symbol)
    if not m or company is None:
        result.status = "failed"
        result.error = (f"file name must be businesses_FYxx.json" if not m else
                        f"{symbol} is not in the companies table. Run: python cli.py init-db")
        return result
    fy, cid = result.fy, company["id"]
    manual = conn.execute("SELECT COUNT(*) FROM company_links WHERE company_id = ? AND "
                          "fiscal_year = ? AND revenue_source = 'manual'", (cid, fy)).fetchone()[0]
    if manual and not replace_manual:
        result.status = "needs_confirmation"
        result.error = (f"{manual} business(es) were edited by hand. Confirm in the UI or run: "
                        f"python cli.py import --symbols {symbol} --replace-manual")
        return result
    try:
        data = load_and_validate(conn, path, symbol, fy)
        if data.get("needs_owner") and not force:
            raise HoldNeeded("needs_owner", f"the AI could not classify with confidence: "
                                            f"{data['needs_owner']}")
        _write_links(conn, cid, fy, data, result, force=force)
        result.alerts = change_alerts(conn, cid, fy)
        message = "; ".join(result.alerts + result.warnings) or None
        db.set_stage(conn, cid, fy, "imported", message, commit=False)
        holds.resolve(conn, symbol, fy, "forced by owner" if force else None, commit=False)
        conn.commit()
    except ImportFailed as e:
        conn.rollback()
        result.status, result.error = "failed", str(e)
        holds.hold_classify(conn, symbol, fy, "import_rejected", f"importer refused "
                            f"businesses_{fy}.json: {e}")
        return result
    except HoldNeeded as e:
        conn.rollback()
        result.status, result.error = "on_hold", f"{e.reason}: {e}"
        holds.hold_classify(conn, symbol, fy, e.reason, str(e))
        return result
    except Exception:
        conn.rollback()
        raise
    if get_config().cleanup.auto_after_import:
        from .cleanup import cleanup_company
        for year in get_config().years:  # both reports go together (Module 10, rule 5)
            cleanup_company(conn, cid, year)
    return result


def files_to_import(conn: sqlite3.Connection, symbols: set[str] | None = None,
                    fy: str | None = None, include_imported: bool = False) -> list[Path]:
    """businesses_<FY>.json files newer than their last import (or never imported)."""
    data = get_config().paths.data
    out = []
    for path in sorted(data.glob("*/businesses_FY*.json")):
        sym = path.parent.name.upper()
        m = FILE_RE.match(path.name)
        if not m or (symbols and sym not in symbols) or (fy and m.group(1) != fy):
            continue
        company = db.company_by_symbol(conn, sym)
        status = db.get_stage(conn, company["id"], m.group(1)) if company else None
        if status and status["stage"] in ("on_hold", "skipped"):
            continue  # waits for the owner: python cli.py resume / set-sectors
        if status and status["stage"] == "imported" and not include_imported:
            imported_at = datetime.fromisoformat(status["updated_at"])
            if datetime.fromtimestamp(int(path.stat().st_mtime)) <= imported_at:
                continue
        out.append(path)
    return out
