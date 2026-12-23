"""All read queries for the Streamlit UI. Every function takes conn and returns a
DataFrame or a dict; pages never run SQL themselves."""
from __future__ import annotations

import json
import sqlite3

import pandas as pd

from . import db, growth
from .config import get_config
from .pipeline import STAGES, nse_url
from .taxonomy import all_nodes, proposal_path

ROLE_ORDER = {"Primary": 0, "Secondary": 1, "Minor": 2, "Unknown": 3}


def _df(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> pd.DataFrame:
    cur = conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return pd.DataFrame([tuple(r) for r in cur.fetchall()], columns=cols)


def _years() -> tuple[str, str]:
    """(older, newer) report years from config, e.g. ('FY25', 'FY26')."""
    ys = sorted(get_config().years)
    return ys[0], ys[-1]


# ------------------------------------------------------------------ nodes
def _nodes(conn: sqlite3.Connection) -> pd.DataFrame:
    """All approved nodes incl. Unclassified with path, sector and ancestor ids."""
    rows = _df(conn, "SELECT id, parent_id, name, level FROM taxonomy_nodes WHERE status='approved'")
    if rows.empty:
        return rows.assign(path=[], sector=[], ancestors=[])
    parent = dict(zip(rows["id"], rows["parent_id"]))
    name = dict(zip(rows["id"], rows["name"]))
    anc_list, paths = [], []
    for nid in rows["id"]:
        chain, cur = [], nid
        while cur is not None and not pd.isna(cur) and cur in name:
            chain.append(int(cur))
            cur = parent.get(cur)
        chain.reverse()
        anc_list.append(chain)
        paths.append(" › ".join(name[c] for c in chain))
    rows["ancestors"] = anc_list
    rows["path"] = paths
    rows["sector"] = [name[a[0]] for a in anc_list]
    rows["parent_id"] = rows["parent_id"].astype("Int64")
    return rows


def node_options(conn: sqlite3.Connection, level: int | None = None) -> pd.DataFrame:
    """Approved nodes (Unclassified excluded) with path, sorted by path."""
    nodes = all_nodes(conn)
    df = pd.DataFrame([{"id": n["id"], "level": n["level"],
                        "path": n["path"].replace(" > ", " › ")} for n in nodes],
                      columns=["id", "level", "path"])
    if level is not None:
        df = df[df["level"] == level]
    return df.sort_values("path", key=lambda s: s.str.lower()).reset_index(drop=True)


# ------------------------------------------------------------------ sidebar / dashboard
def company_options(conn: sqlite3.Connection) -> pd.DataFrame:
    return _df(conn, "SELECT id, symbol, name FROM companies ORDER BY symbol")


def footer(conn: sqlite3.Connection) -> dict:
    """Company count and time of the last import."""
    n = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    last = conn.execute("SELECT MAX(updated_at) FROM pipeline_status WHERE stage='imported'"
                        ).fetchone()[0]
    return {"companies": n, "last_import": last}


def dashboard_metrics(conn: sqlite3.Connection, fy: str) -> dict:
    q = lambda sql, p=(): conn.execute(sql, p).fetchone()[0]  # noqa: E731
    return {
        "companies": q("SELECT COUNT(*) FROM companies"),
        "classified": q("SELECT COUNT(DISTINCT company_id) FROM pipeline_status "
                        "WHERE stage='imported'"),
        "pending_proposals": q("SELECT COUNT(*) FROM proposals WHERE status='pending'"),
        "alerts": q("SELECT COUNT(*) FROM pipeline_status WHERE message LIKE 'ALERT:%'"),
    }


def stage_counts(conn: sqlite3.Connection, fy: str) -> pd.DataFrame:
    found = dict(conn.execute("SELECT stage, COUNT(*) FROM pipeline_status WHERE fiscal_year = ? "
                              "GROUP BY stage", (fy,)).fetchall())
    return pd.DataFrame({"stage": STAGES, "count": [found.get(s, 0) for s in STAGES]})


def latest_imports(conn: sqlite3.Connection, limit: int = 10) -> pd.DataFrame:
    return _df(conn, "SELECT c.symbol, p.fiscal_year AS fy, p.updated_at, p.company_id "
                     "FROM pipeline_status p JOIN companies c ON c.id = p.company_id "
                     "WHERE p.stage='imported' ORDER BY p.updated_at DESC LIMIT ?", (limit,))


def alerts(conn: sqlite3.Connection, limit: int = 20) -> pd.DataFrame:
    return _df(conn, "SELECT p.company_id, c.symbol, p.fiscal_year AS fy, p.message, p.updated_at "
                     "FROM pipeline_status p JOIN companies c ON c.id = p.company_id "
                     "WHERE p.message LIKE 'ALERT:%' ORDER BY p.updated_at DESC LIMIT ?", (limit,))


def downloaded_targets(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(symbol, fy, why) waiting for extraction: downloaded years plus report files added
    or replaced by hand in data/<SYMBOL>/."""
    from .holds import extract_targets
    return extract_targets(conn)


# ------------------------------------------------------------------ company page
def company_header(conn: sqlite3.Connection, company_id: int) -> dict:
    row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if row is None:
        return {}
    primary = None
    others: list[str] = []
    other = db.other_id(conn)
    for fy in get_config().years:
        link = conn.execute("SELECT node_id FROM company_links WHERE company_id = ? AND "
                            "fiscal_year = ? AND role = 'Primary' LIMIT 1",
                            (company_id, fy)).fetchone()
        if link:
            primary = " › ".join(db.node_path(conn, link[0]))
            # every other sector this company has a business in (same year), largest first
            for r in conn.execute(
                    "SELECT node_id, SUM(COALESCE(revenue_share, 0)) s FROM company_links "
                    "WHERE company_id = ? AND fiscal_year = ? AND node_id IS NOT NULL "
                    "AND node_id NOT IN (?, ?) GROUP BY node_id ORDER BY s DESC",
                    (company_id, fy, link[0], other if other is not None else -1)):
                path = " › ".join(db.node_path(conn, r[0]))
                if path and path not in others:
                    others.append(path)
            break
    return {"symbol": row["symbol"], "name": row["name"], "isin": row["isin"],
            "listing_date": row["listing_date"], "watchlist": bool(row["watchlist"]),
            "primary_path": primary, "other_paths": others}


def company_revenue(conn: sqlite3.Connection, company_id: int) -> pd.DataFrame:
    sources = growth.revenue_sources(conn, company_id)
    detail = growth.company_growth_detail(conn, company_id)
    return pd.DataFrame([{"fy": fy, "revenue_cr": s["value"],
                          "growth_pct": detail.get(fy, {}).get("growth"),
                          "mixed_source": detail.get(fy, {}).get("mixed_source", False),
                          "source_report_fy": s["source_report_fy"], "page": s["page"],
                          "source": s["source"], "basis": s["basis"]}
                         for fy, s in sources.items()])


def _links(conn: sqlite3.Connection, where: str, params: tuple) -> pd.DataFrame:
    return _df(conn, "SELECT l.*, c.symbol, c.name AS company FROM company_links l JOIN companies c "
                     f"ON c.id = l.company_id WHERE {where}", params)


def company_exposure(conn: sqlite3.Connection, company_id: int, fy: str) -> pd.DataFrame:
    links = _links(conn, "l.company_id = ? AND l.fiscal_year = ?", (company_id, fy))
    nodes = _nodes(conn)
    if links.empty or nodes.empty:
        return pd.DataFrame(columns=["sector", "share"])
    merged = links.merge(nodes[["id", "sector"]], left_on="node_id", right_on="id")
    merged["sector"] = merged["sector"].replace(db.OTHER, "Other businesses (not a sector)")
    out = merged.groupby("sector", as_index=False)["revenue_share"].sum(min_count=1)
    out = out.rename(columns={"revenue_share": "share"}).dropna()
    return out.sort_values("share", ascending=False).reset_index(drop=True)


def company_businesses(conn: sqlite3.Connection, company_id: int, fy: str) -> pd.DataFrame:
    links = _df(conn, """
        SELECT l.id AS link_id, l.business_name AS business, l.node_id, l.revenue_cr,
               l.revenue_share AS share, l.role, l.revenue_source AS source, l.confidence,
               l.evidence_page AS page, p.proposed_name AS waiting_proposal, l.proposal_id,
               l.source_url
        FROM company_links l LEFT JOIN proposals p ON p.id = l.proposal_id
        WHERE l.company_id = ? AND l.fiscal_year = ? ORDER BY l.revenue_share DESC, l.id""",
                (company_id, fy))
    cols = ["link_id", "business", "path", "revenue_prev_cr", "revenue_cr", "growth_pct", "share",
            "role", "source", "confidence", "page", "waiting_proposal", "report_path", "nse_url",
            "source_url"]
    if links.empty:
        return pd.DataFrame(columns=cols)
    nodes = _nodes(conn).set_index("id")
    g = {b["link_id"]: b for b in growth.business_growth(conn, company_id, fy)}
    links["path"] = [nodes.loc[n, "path"] if n in nodes.index else "" for n in links["node_id"]]
    links["revenue_prev_cr"] = [g[i]["revenue_prev_cr"] for i in links["link_id"]]
    links["growth_pct"] = [g[i]["growth_pct"] for i in links["link_id"]]
    status = db.get_stage(conn, company_id, fy)
    symbol = conn.execute("SELECT symbol FROM companies WHERE id = ?", (company_id,)).fetchone()[0]
    links["report_path"] = status["report_path"] if status else None
    links["nse_url"] = nse_url(symbol, fy)
    return links[cols]


def company_share_changes(conn: sqlite3.Connection, company_id: int) -> pd.DataFrame:
    older, newer = _years()
    rows = _df(conn, "SELECT business_name, fiscal_year, revenue_share FROM company_links "
                     "WHERE company_id = ? AND fiscal_year IN (?, ?)", (company_id, older, newer))
    a, b = f"share_{older.lower()}", f"share_{newer.lower()}"
    if rows.empty:
        return pd.DataFrame(columns=["business", a, b, "change_pts"])
    rows["key"] = rows["business_name"].str.lower()
    pivot = rows.pivot_table(index="key", columns="fiscal_year", values="revenue_share",
                             aggfunc="sum", dropna=False)
    names = rows.drop_duplicates("key").set_index("key")["business_name"]
    pivot = pivot.reindex(columns=[older, newer])  # a year with no businesses yet: empty column
    out = pd.DataFrame({"business": names.reindex(pivot.index).values,
                        a: pd.to_numeric(pivot[older], errors="coerce").values,
                        b: pd.to_numeric(pivot[newer], errors="coerce").values})
    out["change_pts"] = (out[b] - out[a]).round(1)
    return out.sort_values("business").reset_index(drop=True)


def company_notes(conn: sqlite3.Connection, company_id: int) -> pd.DataFrame:
    return _df(conn, "SELECT body, created_at FROM notes WHERE company_id = ? "
                     "ORDER BY created_at DESC, id DESC", (company_id,))


def company_pipeline(conn: sqlite3.Connection, company_id: int) -> pd.DataFrame:
    return _df(conn, "SELECT fiscal_year AS fy, stage, message, report_deleted_at FROM "
                     "pipeline_status WHERE company_id = ? ORDER BY fiscal_year DESC",
               (company_id,))


# ------------------------------------------------------------------ sector tree
def _subtree_links(conn: sqlite3.Connection, fy: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(nodes, link-ancestor pairs): one row per (ancestor node, link) for the FY."""
    nodes = _nodes(conn)
    links = _links(conn, "l.fiscal_year = ?", (fy,))
    if nodes.empty or links.empty:
        return nodes, pd.DataFrame(columns=["anc", "company_id", "revenue_cr", "revenue_prev_cr",
                                            "revenue_share", "role", "symbol", "company"])
    anc = nodes.set_index("id")["ancestors"]
    other = db.other_id(conn)
    links = links[links["node_id"].isin(anc.index) & (links["node_id"] != other)].copy()
    links["anc"] = [anc[n] for n in links["node_id"]]
    return nodes, links.explode("anc").astype({"anc": int})


def _growth(cur: pd.Series, prev: pd.Series) -> float | None:
    both = cur.notna() & prev.notna()
    p = prev[both].sum()
    return round((cur[both].sum() / p - 1) * 100, 1) if p > 0 else None


def tree(conn: sqlite3.Connection, fy: str) -> pd.DataFrame:
    nodes, pairs = _subtree_links(conn, fy)
    cols = ["node_id", "parent_id", "level", "name", "path", "companies", "revenue_cr",
            "growth_pct", "system"]
    if nodes.empty:
        return pd.DataFrame(columns=cols)
    if pairs.empty:
        agg = pd.DataFrame(columns=["anc", "companies", "revenue_cr", "growth_pct"])
    else:
        agg = pairs.groupby("anc").apply(lambda g: pd.Series({
            "companies": g["company_id"].nunique(),
            "revenue_cr": g["revenue_cr"].sum(min_count=1),
            "growth_pct": _growth(g["revenue_cr"], g["revenue_prev_cr"])}),
            include_groups=False).reset_index()
    out = nodes[~(nodes["parent_id"].isna() & (nodes["name"] == db.OTHER))]
    out = out.merge(agg, left_on="id", right_on="anc", how="left")
    out["companies"] = out["companies"].fillna(0).astype(int)
    out["system"] = (out["parent_id"].isna()) & (out["name"] == db.UNCLASSIFIED)
    out = out.rename(columns={"id": "node_id"})
    return out[cols].sort_values(["system", "path"]).reset_index(drop=True)


def node_detail(conn: sqlite3.Connection, node_id: int, fy: str) -> dict:
    t = tree(conn, fy)
    row = t[t["node_id"] == node_id]
    if row.empty:
        return {}
    r = row.iloc[0]
    return {"path": r["path"], "name": r["name"], "level": int(r["level"]),
            "aliases": db.aliases(conn, node_id), "companies": int(r["companies"]),
            "revenue_cr": r["revenue_cr"], "growth_pct": r["growth_pct"],
            "system": bool(r["system"])}


def node_companies(conn: sqlite3.Connection, node_id: int, fy: str,
                   min_share: float = 0.0) -> pd.DataFrame:
    _, pairs = _subtree_links(conn, fy)
    cols = ["company_id", "symbol", "name", "share", "revenue_cr", "growth_pct", "role"]
    if pairs.empty:
        return pd.DataFrame(columns=cols)
    sub = pairs[pairs["anc"] == node_id]
    if sub.empty:
        return pd.DataFrame(columns=cols)
    out = sub.groupby(["company_id", "symbol", "company"]).apply(lambda g: pd.Series({
        "share": g["revenue_share"].sum(min_count=1),
        "revenue_cr": g["revenue_cr"].sum(min_count=1),
        "growth_pct": _growth(g["revenue_cr"], g["revenue_prev_cr"]),
        "role": min(g["role"].fillna("Unknown"), key=lambda r: ROLE_ORDER.get(r, 9))}),
        include_groups=False).reset_index().rename(columns={"company": "name"})
    out = out[out["share"].fillna(0) >= min_share]
    return out[cols].sort_values("share", ascending=False, na_position="last").reset_index(drop=True)


# ------------------------------------------------------------------ both years together
def _per_company(pairs: pd.DataFrame) -> dict[tuple[int, int], dict]:
    """(ancestor node, company) -> revenue, previous-year revenue, share, growth, role.
    One vectorized groupby (a Python loop per group took over a second on the full data)."""
    out: dict[tuple[int, int], dict] = {}
    if pairs.empty:
        return out
    p = pairs.copy()
    both = p["revenue_cr"].notna() & p["revenue_prev_cr"].notna()
    p["cur_b"] = p["revenue_cr"].where(both, 0.0)       # like-for-like: rows with both years
    p["prev_b"] = p["revenue_prev_cr"].where(both, 0.0)
    p["role"] = p["role"].fillna("Unknown")
    p["rank"] = p["role"].map(ROLE_ORDER).fillna(9)
    p = p.sort_values("rank", kind="stable")             # first row per group = main role
    g = p.groupby(["anc", "company_id"], sort=False)
    agg = g.agg(symbol=("symbol", "first"), name=("company", "first"), role=("role", "first"),
                cur_b=("cur_b", "sum"), prev_b=("prev_b", "sum"))
    agg["share"] = g["revenue_share"].sum(min_count=1)
    agg["rev"] = g["revenue_cr"].sum(min_count=1)
    agg["prev"] = g["revenue_prev_cr"].sum(min_count=1)
    for (anc, cid), r in zip(agg.index, agg.itertuples(index=False)):
        out[(int(anc), int(cid))] = {
            "symbol": r.symbol, "name": r.name, "share": r.share, "rev": r.rev, "prev": r.prev,
            "growth": round((r.cur_b / r.prev_b - 1) * 100, 1) if r.prev_b > 0 else None,
            "role": r.role}
    return out


def _nan(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else v


def _combine(new: dict | None, old: dict | None) -> dict:
    """One company in one node over both years. Older-year revenue comes from the older
    report, or (when that year is not imported) from the newer report's comparative."""
    rev_new = _nan(new["rev"]) if new else None
    rev_old = _nan(old["rev"]) if old else None
    if rev_old is None and new:
        rev_old = _nan(new["prev"])
    growth = new["growth"] if new else None
    if growth is None and rev_new is not None and rev_old:
        growth = round((rev_new / rev_old - 1) * 100, 1)
    return {"revenue_new": rev_new, "revenue_old": rev_old, "growth_pct": growth,
            "share_new": _nan(new["share"]) if new else None,
            "share_old": _nan(old["share"]) if old else None,
            "role": (new or old)["role"]}


def tree_combined(conn: sqlite3.Connection) -> dict:
    """Every approved node with companies (either year), revenue of both years and the
    like-for-like growth. Revenue of a node = sum over its companies (see _combine)."""
    older, newer = _years()
    nodes, pn = _subtree_links(conn, newer)
    _, po = _subtree_links(conn, older)
    a_new, a_old = _per_company(pn), _per_company(po)
    by_node: dict[int, list[dict]] = {}
    for key in set(a_new) | set(a_old):
        by_node.setdefault(key[0], []).append(_combine(a_new.get(key), a_old.get(key)))
    rows = []
    for r in nodes.itertuples():
        if pd.isna(r.parent_id) and r.name == db.OTHER:
            continue  # the Other businesses bucket is not a sector
        comps = by_node.get(int(r.id), [])
        new_sum = sum(c["revenue_new"] for c in comps if c["revenue_new"] is not None)
        old_sum = sum(c["revenue_old"] for c in comps if c["revenue_old"] is not None)
        both = [c for c in comps if c["revenue_new"] is not None and c["revenue_old"]]
        base = sum(c["revenue_old"] for c in both)
        rows.append({
            "node_id": int(r.id), "level": int(r.level), "name": r.name, "path": r.path,
            "parent_id": None if pd.isna(r.parent_id) else int(r.parent_id),
            "companies": len(comps),
            "revenue_new": new_sum if any(c["revenue_new"] is not None for c in comps) else None,
            "revenue_old": old_sum if any(c["revenue_old"] is not None for c in comps) else None,
            "growth_pct": round((sum(c["revenue_new"] for c in both) / base - 1) * 100, 1)
            if base > 0 else None,
            "system": pd.isna(r.parent_id) and r.name == db.UNCLASSIFIED})
        rows[-1]["empty"] = rows[-1]["revenue_new"] is None and rows[-1]["revenue_old"] is None
    rows.sort(key=lambda x: (x["system"], x["path"]))
    return {"older": older, "newer": newer, "nodes": rows}


def node_companies_combined(conn: sqlite3.Connection, node_id: int,
                            min_share: float = 0.0) -> list[dict]:
    """Companies with a business in this node or below, both years side by side."""
    return _companies_by_node(conn, {node_id}, min_share).get(node_id, [])


def leaf_companies_combined(conn: sqlite3.Connection, min_share: float = 0.0) -> dict[int, list[dict]]:
    """node_companies_combined for every leaf node (no approved children) at once: what
    the sector tree shows under each opened leaf, in one query instead of one per leaf."""
    parents = {r[0] for r in conn.execute(
        "SELECT DISTINCT parent_id FROM taxonomy_nodes WHERE status = 'approved' "
        "AND parent_id IS NOT NULL")}
    leaves = {r[0] for r in conn.execute(
        "SELECT id FROM taxonomy_nodes WHERE status = 'approved'")} - parents
    return _companies_by_node(conn, leaves, min_share)


def _companies_by_node(conn: sqlite3.Connection, node_ids: set[int],
                       min_share: float) -> dict[int, list[dict]]:
    older, newer = _years()
    _, pn = _subtree_links(conn, newer)
    _, po = _subtree_links(conn, older)
    a_new = {k: v for k, v in _per_company(pn).items() if k[0] in node_ids}
    a_old = {k: v for k, v in _per_company(po).items() if k[0] in node_ids}
    out: dict[int, list[dict]] = {}
    for key in set(a_new) | set(a_old):
        node, cid = key
        base = a_new.get(key) or a_old.get(key)
        row = {"company_id": cid, "symbol": base["symbol"], "name": base["name"],
               **_combine(a_new.get(key), a_old.get(key))}
        share = row["share_new"] if row["share_new"] is not None else row["share_old"]
        if (share or 0) >= min_share:
            out.setdefault(node, []).append(row)
    for rows in out.values():
        rows.sort(key=lambda x: -(x["revenue_new"] or x["revenue_old"] or 0))
    return out


def sector_growth(conn: sqlite3.Connection) -> list[dict]:
    """Level-1 sectors with both years' revenue and growth (dashboard)."""
    t = tree_combined(conn)
    return [n for n in t["nodes"] if n["parent_id"] is None and (n["companies"] or not n["system"])]


def all_stocks(conn: sqlite3.Connection) -> dict:
    """Every company in one list (All stocks page): primary sector, total revenue of both
    years and growth, businesses, stage per year, open hold, watchlist."""
    older, newer = _years()
    fin: dict[int, dict] = {}
    for r in conn.execute("SELECT company_id, fiscal_year, source_report_fy, total_revenue_cr "
                          "FROM company_financials"):
        fin.setdefault(r[0], {})[(r[1], r[2])] = r[3]
    stages: dict[int, dict] = {}
    for r in conn.execute("SELECT company_id, fiscal_year, stage FROM pipeline_status"):
        stages.setdefault(r[0], {})[r[1]] = r[2]
    nodes = _nodes(conn)
    path_of = dict(zip(nodes["id"], nodes["path"])) if not nodes.empty else {}
    sector_of = dict(zip(nodes["id"], nodes["sector"])) if not nodes.empty else {}
    primary: dict[int, int] = {}
    biz: dict[int, int] = {}
    every: dict[int, dict[int, float]] = {}   # company -> {node: revenue share} (all businesses)
    other = db.other_id(conn)  # the Other businesses bucket is not a sector
    for fy in (older, newer):          # newer wins
        for r in conn.execute("SELECT company_id, node_id FROM company_links WHERE fiscal_year = ? "
                              "AND role = 'Primary'", (fy,)):
            primary[r[0]] = r[1]
        year: dict[int, dict[int, float]] = {}
        for r in conn.execute("SELECT company_id, node_id, revenue_share FROM company_links "
                              "WHERE fiscal_year = ? AND node_id IS NOT NULL", (fy,)):
            if r[1] == other or r[1] not in sector_of:
                continue
            nodes_of = year.setdefault(r[0], {})
            nodes_of[r[1]] = nodes_of.get(r[1], 0) + (r[2] or 0)
        every.update(year)
        for r in conn.execute("SELECT company_id, COUNT(*) FROM company_links WHERE fiscal_year = ? "
                              "GROUP BY company_id", (fy,)):
            biz[r[0]] = r[1]
    held = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM holds WHERE status IN "
                                       "('waiting_owner', 'blocked', 'retrying')")}
    rows = []
    for c in conn.execute("SELECT id, symbol, name, series, watchlist FROM companies ORDER BY symbol"):
        f = fin.get(c["id"], {})
        rev_new = f.get((newer, newer))
        prev_same = f.get((older, newer))            # comparative column of the newer report
        rev_old = f.get((older, older), prev_same)
        base = prev_same if rev_new is not None and prev_same else rev_old
        growth = round((rev_new / base - 1) * 100, 1) if rev_new is not None and base else None
        node = primary.get(c["id"])
        if node is not None and node == other:
            node = None
        st = stages.get(c["id"], {})
        mine = sorted(every.get(c["id"], {}).items(), key=lambda kv: (kv[0] != node, -kv[1]))
        all_sectors = list(dict.fromkeys(sector_of[n] for n, _ in mine))
        rows.append({"company_id": c["id"], "symbol": c["symbol"], "name": c["name"],
                     "series": c["series"], "watchlist": bool(c["watchlist"]),
                     "sector": sector_of.get(node), "primary_path": path_of.get(node),
                     "primary_node_id": node, "sectors": all_sectors,
                     "paths": [{"node_id": int(n), "path": path_of.get(n), "share": round(s, 1)}
                               for n, s in mine],
                     "revenue_old": rev_old, "revenue_new": rev_new,
                     "growth_pct": growth, "businesses": biz.get(c["id"], 0),
                     "stage_old": st.get(older), "stage_new": st.get(newer),
                     "on_hold": c["symbol"] in held})
    return {"older": older, "newer": newer, "rows": rows}


def node_aliases(conn: sqlite3.Connection) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    for r in conn.execute("SELECT node_id, alias FROM node_aliases"):
        out.setdefault(r[0], []).append(r[1])
    return out


# ------------------------------------------------------------------ approvals
def pending_proposals(conn: sqlite3.Connection, company_id: int | None = None,
                      level: int | None = None) -> pd.DataFrame:
    cols = ["id", "level", "name", "parent_path", "parent_proposal_id", "ready", "description",
            "reason", "symbol", "fy", "page", "closest", "waiting_links", "report_path", "nse_url",
            "parent_name", "companies", "below"]
    props = _df(conn, "SELECT p.*, c.symbol FROM proposals p LEFT JOIN companies c ON "
                      "c.id = p.company_id WHERE p.status = 'pending' ORDER BY p.id")
    if props.empty:
        return pd.DataFrame(columns=cols)
    parent_of = dict(zip(props["id"], props["parent_proposal_id"]))
    links = _df(conn, "SELECT company_id, proposal_id FROM company_links WHERE proposal_id IS NOT NULL")
    waiting: dict[int, int] = {}
    companies_of: dict[int, set] = {}
    for cid, pid in zip(links["company_id"], links["proposal_id"]):
        cur = pid
        while cur is not None and not pd.isna(cur):
            waiting[int(cur)] = waiting.get(int(cur), 0) + 1
            companies_of.setdefault(int(cur), set()).add(cid)
            cur = parent_of.get(cur)
    symbol_of = dict(conn.execute("SELECT id, symbol FROM companies").fetchall())
    children: dict[int, list[int]] = {}
    for pid, par in parent_of.items():
        if par is not None and not pd.isna(par):
            children.setdefault(int(par), []).append(int(pid))

    def _below(pid: int) -> int:
        return sum(1 + _below(k) for k in children.get(pid, []))

    rows = []
    for p in props.to_dict("records"):
        if level is not None and p["proposed_level"] != level:
            continue
        if company_id is not None and p["company_id"] != company_id and \
                company_id not in companies_of.get(p["id"], set()):
            continue
        pp = p["parent_proposal_id"]
        if pp is not None and not pd.isna(pp):
            parent = conn.execute("SELECT proposed_name FROM proposals WHERE id = ?",
                                  (int(pp),)).fetchone()[0]
            parent_path = f"under proposed '{parent}' #{int(pp)}"
            parent_name = parent
        elif p["parent_node_id"] is not None and not pd.isna(p["parent_node_id"]):
            parent_path = " › ".join(db.node_path(conn, int(p["parent_node_id"])))
            parent_name = parent_path
        else:
            parent_path, parent_name = "New sector", None
        status = conn.execute("SELECT report_path FROM pipeline_status WHERE company_id = ? AND "
                              "fiscal_year = ?", (p["company_id"], p["fiscal_year"])).fetchone()
        rows.append({
            "id": p["id"], "level": p["proposed_level"], "name": p["proposed_name"],
            "parent_path": parent_path, "parent_name": parent_name,
            "parent_proposal_id": None if pp is None or pd.isna(pp) else int(pp),
            "ready": pp is None or pd.isna(pp), "description": p["description"],
            "reason": p["reason"], "symbol": p["symbol"], "fy": p["fiscal_year"],
            "page": p["evidence_page"], "closest": json.loads(p["closest_matches"] or "[]"),
            "waiting_links": waiting.get(p["id"], 0),
            "report_path": status["report_path"] if status else None,
            "nse_url": nse_url(p["symbol"], p["fiscal_year"]) if p["symbol"] else None,
            "companies": sorted({symbol_of.get(c, str(c)) for c in companies_of.get(p["id"], set())}),
            "below": _below(int(p["id"]))})
    return pd.DataFrame(rows, columns=cols)


def proposal_companies(conn: sqlite3.Connection) -> pd.DataFrame:
    """Companies that have pending proposals or links waiting for one (approval filter)."""
    return _df(conn, """
        SELECT DISTINCT c.id, c.symbol FROM companies c WHERE c.id IN (
          SELECT company_id FROM proposals WHERE status = 'pending'
          UNION SELECT company_id FROM company_links WHERE proposal_id IS NOT NULL)
        ORDER BY c.symbol""")


# ------------------------------------------------------------------ pipeline / watchlist
def pipeline_rows(conn: sqlite3.Connection, stages: tuple[str, ...], fy: str | None, search: str,
                  page: int, page_size: int) -> tuple[pd.DataFrame, int]:
    """Pipeline rows for one fiscal year, or every year when fy is None."""
    where, params = (["p.fiscal_year = ?"], [fy]) if fy else (["1 = 1"], [])
    if stages:
        where.append(f"p.stage IN ({','.join('?' * len(stages))})")
        params += list(stages)
    if search:
        where.append("(c.symbol LIKE ? OR c.name LIKE ?)")
        params += [f"%{search.upper()}%", f"%{search}%"]
    clause = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(*) FROM pipeline_status p JOIN companies c ON "
                         f"c.id = p.company_id WHERE {clause}", params).fetchone()[0]
    df = _df(conn, f"""
        SELECT p.company_id, c.symbol, c.name AS company, p.fiscal_year AS fy, p.stage,
               p.message, p.report_path, p.report_deleted_at, p.updated_at
        FROM pipeline_status p JOIN companies c ON c.id = p.company_id WHERE {clause}
        ORDER BY p.updated_at DESC, c.symbol, p.fiscal_year DESC LIMIT ? OFFSET ?""",
             params + [page_size, max(0, page - 1) * page_size])
    return df, total


def pipeline_stage_counts(conn: sqlite3.Connection, stages: tuple[str, ...], fy: str | None,
                          search: str) -> dict[str, int]:
    df, _ = pipeline_rows(conn, stages, fy, search, 1, 10 ** 7)
    return df["stage"].value_counts().to_dict() if not df.empty else {}


def watchlist_rows(conn: sqlite3.Connection) -> pd.DataFrame:
    older, newer = _years()
    cols = ["company_id", "symbol", "name", "primary_path", f"revenue_{newer.lower()}",
            f"growth_{newer.lower()}", f"growth_{older.lower()}", "biggest_change_pts",
            "latest_note", "alerts"]
    companies = _df(conn, "SELECT id, symbol, name FROM companies WHERE watchlist = 1 "
                          "ORDER BY symbol")
    rows = []
    for c in companies.to_dict("records"):
        head = company_header(conn, c["id"])
        series = growth.revenue_series(conn, c["id"])
        g = growth.company_growth(conn, c["id"])
        changes = company_share_changes(conn, c["id"])["change_pts"].dropna()
        note = conn.execute("SELECT body FROM notes WHERE company_id = ? ORDER BY created_at DESC, "
                            "id DESC LIMIT 1", (c["id"],)).fetchone()
        n_alerts = conn.execute("SELECT COUNT(*) FROM pipeline_status WHERE company_id = ? AND "
                                "message LIKE 'ALERT:%'", (c["id"],)).fetchone()[0]
        rows.append([c["id"], c["symbol"], c["name"], head["primary_path"], series.get(newer),
                     g.get(newer), g.get(older),
                     changes.loc[changes.abs().idxmax()] if not changes.empty else None,
                     note[0][:60] if note else None, n_alerts])
    return pd.DataFrame(rows, columns=cols)


def classification_report(conn: sqlite3.Connection, fy: str) -> bytes:
    """Excel classification report (Companies + Businesses sheets) for one fiscal year."""
    from . import report
    return report.to_excel(conn, fy)


# ------------------------------------------------------------------ holds (Module 11)
def holds(conn: sqlite3.Connection, status: str | None = None) -> pd.DataFrame:
    """Holds (default: open ones), newest first, with the company id when known."""
    statuses = [status] if status else ["waiting_owner", "blocked", "retrying"]
    return _df(conn, f"SELECT h.id, h.symbol, h.fy, h.step, h.attempt, h.reason, h.detail, "
                     f"h.action_needed, h.status, h.owner_note, h.created_at, h.resolved_at, "
                     f"c.id AS company_id FROM holds h LEFT JOIN companies c ON "
                     f"c.symbol = h.symbol WHERE h.status IN ({','.join('?' * len(statuses))}) "
                     f"ORDER BY h.id DESC", statuses)


def open_holds_count(conn: sqlite3.Connection) -> int:
    """Holds waiting for the owner (waiting_owner or blocked)."""
    return conn.execute("SELECT COUNT(*) FROM holds WHERE status IN "
                        "('waiting_owner', 'blocked')").fetchone()[0]

