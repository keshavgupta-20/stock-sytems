"""Module 9: revenue growth."""
from conftest import add_company
from stocksectors import growth


def fin(conn, cid, fy, source, value):
    conn.execute("INSERT INTO company_financials VALUES (?,?,?,?,?,?,?)",
                 (cid, fy, source, "consolidated", value, 1, "annual_report"))
    conn.commit()


def test_company_growth(conn):
    cid = add_company(conn, "GROWCO")
    fin(conn, cid, "FY25", "FY25", 1070)
    fin(conn, cid, "FY24", "FY25", 1000)
    fin(conn, cid, "FY26", "FY26", 1166)
    fin(conn, cid, "FY25", "FY26", 1070)
    assert growth.company_growth(conn, cid) == {"FY25": 7.0, "FY26": 9.0}
    assert growth.revenue_series(conn, cid) == {"FY24": 1000, "FY25": 1070, "FY26": 1166}


def test_growth_same_report(conn):
    cid = add_company(conn, "GROWCO")
    fin(conn, cid, "FY25", "FY25", 1070)
    fin(conn, cid, "FY26", "FY26", 1166)
    fin(conn, cid, "FY25", "FY26", 1080)   # restated comparative
    assert growth.company_growth(conn, cid)["FY26"] == round((1166 - 1080) / 1080 * 100, 1)
    assert growth.revenue_series(conn, cid)["FY25"] == 1070   # own report wins for the series


def test_growth_mixed_source(conn):
    cid = add_company(conn, "GROWCO")
    fin(conn, cid, "FY25", "FY25", 1070)
    fin(conn, cid, "FY26", "FY26", 1166)
    d = growth.company_growth_detail(conn, cid)["FY26"]
    assert d["growth"] == 9.0 and d["mixed_source"] is True


def test_growth_null_on_zero(conn):
    cid = add_company(conn, "GROWCO")
    fin(conn, cid, "FY26", "FY26", 100)
    fin(conn, cid, "FY25", "FY26", 0)
    assert growth.company_growth(conn, cid)["FY26"] is None


def test_node_growth(conn):
    cid = add_company(conn, "GROWCO")
    a = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'A',1)").lastrowid
    b = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,'B',2)", (a,)).lastrowid
    for name, node, cur, prev in (("x", a, 110, 100), ("y", b, 220, 200), ("z", b, 50, None)):
        conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id, "
                     "revenue_cr, revenue_prev_cr) VALUES (?, 'FY26', ?, ?, ?, ?)",
                     (cid, name, node, cur, prev))
    assert growth.node_growth(conn, a, "FY26") == 10.0
    biz = growth.business_growth(conn, cid, "FY26")
    assert [b["growth_pct"] for b in biz] == [10.0, 10.0, None]
