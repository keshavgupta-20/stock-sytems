import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { idParam } from "../format";
import { useApp, useApi } from "../context";
import { growth, money, num, pct } from "../format";
import { Badge, Card, ConfirmButton, Empty, ErrorBox, Growth, Loading, NodePicker } from "../components/ui";

const EXPANDED_KEY = "tree:expanded";

// Sector tree: click a sector -> its sub-sectors open; click a sub-sector -> its own
// sub-sectors, or (at the last level) the stocks in it; click a stock -> stock page.
// The search finds any sector / sub-sector by name or alias.
export default function SectorTree() {
  const { older, newer } = useApp();
  const [params, setParams] = useSearchParams();
  const selected = idParam(params.get("node"));
  const { data, error, loading } = useApi("/api/tree");
  // the stocks of every leaf, in one request (not one per opened leaf)
  const { data: leafRows } = useApi("/api/tree/companies");
  const [showEmpty, setShowEmpty] = useState(false);
  const [creating, setCreating] = useState(false);
  // nodes without revenue in either year are hidden unless asked for (they stay on stock
  // pages); the selected node and its parents always show (e.g. a node just created)
  const nodes = useMemo(() => {
    if (!data?.nodes) return null;
    if (showEmpty) return data.nodes;
    const all = new Map(data.nodes.map((n) => [n.node_id, n]));
    const keep = new Set();
    for (let cur = all.get(selected); cur; cur = all.get(cur.parent_id)) keep.add(cur.node_id);
    return data.nodes.filter((n) => !n.empty || keep.has(n.node_id));
  }, [data, showEmpty, selected]);
  const hiddenEmpty = (data?.nodes || []).filter((n) => n.empty && !n.system).length;
  // opened nodes survive leaving the tree and coming back (S7)
  const [expanded, setExpanded] = useState(() => {
    try { return new Set(JSON.parse(sessionStorage.getItem(EXPANDED_KEY) || "[]")); } catch { return new Set(); }
  });
  useEffect(() => { sessionStorage.setItem(EXPANDED_KEY, JSON.stringify([...expanded])); }, [expanded]);
  const [query, setQuery] = useState(params.get("q") || "");

  const { byId, kidsMap, roots } = useMemo(() => {
    const byId = new Map();
    const kidsMap = new Map();
    for (const n of nodes || []) {
      byId.set(n.node_id, n);
      const k = n.parent_id ?? "root";
      if (!kidsMap.has(k)) kidsMap.set(k, []);
      kidsMap.get(k).push(n);
    }
    const rev = (n) => n.revenue_new ?? n.revenue_old ?? -1;
    for (const list of kidsMap.values()) list.sort((a, b) => rev(b) - rev(a) || a.name.localeCompare(b.name));
    const roots = (kidsMap.get("root") || []).filter((n) => !n.system || n.companies > 0)
      .sort((a, b) => Number(a.system) - Number(b.system));
    return { byId, kidsMap, roots };
  }, [nodes]);

  const ancestors = (id) => {
    const chain = [];
    let cur = byId.get(id);
    while (cur) { chain.push(cur.node_id); cur = cur.parent_id != null ? byId.get(cur.parent_id) : null; }
    return chain;
  };

  // search: nodes whose name / alias / path contains the text, plus their ancestors
  const search = useMemo(() => {
    const s = query.trim().toLowerCase();
    if (!s || !nodes) return null;
    const hits = nodes.filter((n) => !n.system && (n.name.toLowerCase().includes(s)
      || (n.aliases || []).some((a) => a.toLowerCase().includes(s)) || n.path.toLowerCase().includes(s)));
    // best first: name starts with, name contains, alias, path
    const score = (n) => (n.name.toLowerCase().startsWith(s) ? 0 : n.name.toLowerCase().includes(s) ? 1
      : (n.aliases || []).some((a) => a.toLowerCase().includes(s)) ? 2 : 3);
    hits.sort((a, b) => score(a) - score(b) || a.level - b.level || a.path.localeCompare(b.path));
    const visible = new Set();
    for (const h of hits) ancestors(h.node_id).forEach((id) => visible.add(id));
    return { text: s, hits, visible, matched: new Set(hits.filter((h) => score(h) < 3).map((h) => h.node_id)) };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [query, nodes, byId]);

  // open the ancestors of the selected node (e.g. coming back from a stock page)
  useEffect(() => {
    if (!selected || !byId.size) return;
    setExpanded((s) => new Set([...s, ...ancestors(selected)]));
    setTimeout(() => document.getElementById(`node-${selected}`)?.scrollIntoView({ block: "nearest", behavior: "smooth" }), 50);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected, byId]);

  const select = (id) => setParams(id ? { node: String(id) } : {});
  const toggle = (n) => {
    setExpanded((s) => {
      const next = new Set(s);
      if (next.has(n.node_id) && selected === n.node_id) next.delete(n.node_id);
      else next.add(n.node_id);
      return next;
    });
    select(n.node_id);
  };
  const jump = (n) => { setQuery(""); select(n.node_id); setExpanded((s) => new Set([...s, ...ancestors(n.node_id)])); };

  if (loading && !nodes) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  if (!roots.length) return (
    <div className="stack">
      <Empty hint="python cli.py import --all">The sector tree is empty. Approve proposals to create the first sectors, or create one here.</Empty>
      <NewNodeForm parent={null} onCreated={(id) => setParams({ node: String(id) })} />
    </div>
  );

  const sel = selected ? byId.get(selected) : null;
  const isOpen = (id) => (search ? search.visible.has(id) : expanded.has(id));
  const shownRoots = search ? roots.filter((r) => search.visible.has(r.node_id)) : roots;
  const total = roots.filter((r) => !r.system);

  return (
    <div className="split tree-split">
      <div className="tree-pane">
        <div className="row between">
          <div>
            <h2>Sector tree</h2>
            <div className="small muted">{total.length} sectors · {nodes.filter((n) => !n.system).length} nodes · revenue ₹ Cr</div>
          </div>
          <div className="row gap small">
            <button onClick={() => setExpanded(new Set(nodes.map((n) => n.node_id)))}>Expand all</button>
            <button onClick={() => setExpanded(new Set())}>Collapse</button>
            <button className="primary" onClick={() => setCreating((c) => !c)}>{creating ? "Close" : "+ New sector"}</button>
            {hiddenEmpty > 0 && (
              <label className="row gap small" title="Nodes whose companies have no revenue figure in either year">
                <input type="checkbox" checked={showEmpty} onChange={(e) => setShowEmpty(e.target.checked)} />
                show {hiddenEmpty} empty
              </label>
            )}
          </div>
        </div>
        {creating && <NewNodeForm parent={null} onSelectExisting={(id) => { setCreating(false); jump(byId.get(id) || { node_id: id }); }}
          onCreated={(id) => { setCreating(false); select(id); }} onCancel={() => setCreating(false)} />}
        <TreeSearch query={query} setQuery={setQuery} search={search} onPick={jump} />
        <div className="tree">
          <div className="tree-row tree-head">
            <span /><span>Sector › sub-sector › stock</span><span title="companies">Cos.</span>
            <span>{older}</span><span>{newer}</span><span>Growth</span>
          </div>
          {shownRoots.length === 0 && <div className="muted pad center">No sector or sub-sector matches “{query}”.</div>}
          {shownRoots.map((n) => (
            <TreeNode key={n.node_id} node={n} kidsMap={kidsMap} isOpen={isOpen} search={search}
              selected={selected} onToggle={toggle} leafRows={leafRows} />
          ))}
        </div>
        <div className="small muted legend-note">
          <span className="chev-demo">▸</span> has sub-sectors · <span className="stock-dot" /> stock (at the last level) ·
          growth = like-for-like {older} → {newer}
        </div>
      </div>
      <div className="detail-pane">
        {sel ? <NodeDetail node={sel} byId={byId} kidsMap={kidsMap} onSelect={select} />
          : <Overview roots={total} onSelect={select} />}
      </div>
    </div>
  );
}

function TreeSearch({ query, setQuery, search, onPick }) {
  const [active, setActive] = useState(0);
  const [open, setOpen] = useState(false);
  const ref = useRef(null);
  useEffect(() => setActive(0), [query]);
  useEffect(() => {
    const key = (e) => { if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) { e.preventDefault(); ref.current?.focus(); } };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, []);
  const hits = search?.hits.slice(0, 8) || [];
  const pick = (n) => { onPick(n); setOpen(false); ref.current?.blur(); };
  return (
    <div className="search tree-search">
      <span className="search-icon">⌕</span>
      <input ref={ref} className="full" placeholder="Find a sector or sub-sector…  (press /)" value={query}
        onChange={(e) => { setQuery(e.target.value); setOpen(true); }} onFocus={() => setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 150)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown") { e.preventDefault(); setActive((a) => Math.min(a + 1, hits.length - 1)); }
          else if (e.key === "ArrowUp") { e.preventDefault(); setActive((a) => Math.max(a - 1, 0)); }
          else if (e.key === "Enter" && hits[active]) pick(hits[active]);
          else if (e.key === "Escape") { setQuery(""); setOpen(false); }
        }} />
      {query && <button className="link clear" onClick={() => setQuery("")} title="Clear">✕</button>}
      {open && hits.length > 0 && (
        <div className="search-results">
          {hits.map((n, i) => (
            <button key={n.node_id} className={i === active ? "active-hit" : ""} onMouseDown={() => pick(n)} onMouseEnter={() => setActive(i)}>
              <div><Mark text={n.name} q={search.text} /> <span className="muted small">level {n.level} · {n.companies} cos.</span></div>
              <div className="small muted">{n.path.split(" › ").slice(0, -1).join(" › ") || "Sector"}
                {(n.aliases || []).some((a) => a.toLowerCase().includes(search.text)) && <> · alias: <Mark text={n.aliases.find((a) => a.toLowerCase().includes(search.text))} q={search.text} /></>}
              </div>
            </button>
          ))}
          {search.hits.length > hits.length && <div className="small muted pad-x">+{search.hits.length - hits.length} more shown in the tree below</div>}
        </div>
      )}
    </div>
  );
}

function Mark({ text, q }) {
  if (!q) return text;
  const i = text.toLowerCase().indexOf(q);
  if (i < 0) return text;
  return <>{text.slice(0, i)}<mark>{text.slice(i, i + q.length)}</mark>{text.slice(i + q.length)}</>;
}

function TreeNode({ node, kidsMap, isOpen, search, selected, onToggle, leafRows }) {
  const kids = (kidsMap.get(node.node_id) || []).filter((k) => !search || search.visible.has(k.node_id));
  const allKids = kidsMap.get(node.node_id) || [];
  const leaf = allKids.length === 0;
  const open = isOpen(node.node_id) && (!search || kids.length > 0);
  const matched = search?.matched.has(node.node_id);
  return (
    <div className={`tnode lvl-${Math.min(node.level, 4)}`}>
      <div id={`node-${node.node_id}`}
        className={`tree-row ${selected === node.node_id ? "sel" : ""} ${node.system ? "system" : ""} ${matched ? "hit" : ""}`}
        onClick={() => onToggle(node)} title={node.path}>
        <span className={`chev ${open || (leaf && isOpen(node.node_id) && !search) ? "open" : ""}`}>{leaf ? (node.companies ? "•" : "") : "▸"}</span>
        <span className="tree-name"><Mark text={node.name} q={search?.text} />
          {!leaf && <span className="kids small muted"> {allKids.length}</span>}</span>
        <span className="count" title="companies">{node.companies}</span>
        <span className="tree-rev muted">{node.revenue_old != null ? num(node.revenue_old) : ""}</span>
        <span className="tree-rev">{node.revenue_new != null ? num(node.revenue_new) : ""}</span>
        <span className="tree-growth"><GrowthPill v={node.growth_pct} /></span>
      </div>
      {open && !leaf && (
        <div className="tchildren">
          {kids.map((k) => (
            <TreeNode key={k.node_id} node={k} kidsMap={kidsMap} isOpen={isOpen} search={search}
              selected={selected} onToggle={onToggle} leafRows={leafRows} />
          ))}
        </div>
      )}
      {leaf && !search && isOpen(node.node_id) && node.companies > 0 && <div className="tchildren"><LeafStocks node={node} leafRows={leafRows} /></div>}
    </div>
  );
}

const GrowthPill = ({ v }) => (v == null ? <span className="muted small">—</span>
  : <span className={`gpill ${v > 0 ? "up" : v < 0 ? "down" : ""}`}>{growth(v)}</span>);

// Stocks under a last-level node, from the batch the tree loaded once. A node that is a
// leaf only because its sub-sectors are hidden (empty) is not in the batch: load it alone.
function LeafStocks({ node, leafRows }) {
  if (!leafRows) return <div className="muted small pad-x">loading stocks…</div>;
  const rows = leafRows[String(node.node_id)];
  return rows ? <StockRows node={node} rows={rows} /> : <LeafStocksFetch node={node} />;
}

function LeafStocksFetch({ node }) {
  const { data, loading, error } = useApi(`/api/tree/nodes/${node.node_id}/companies`);
  if (loading && !data) return <div className="muted small pad-x">loading stocks…</div>;
  if (error) return <div className="neg small pad-x">{error}</div>;
  return <StockRows node={node} rows={data || []} />;
}

function StockRows({ node, rows }) {
  return rows.map((c) => (
    <Link key={c.company_id} to={`/company/${c.company_id}?from=${node.node_id}`} className="tree-row stock" title={`${c.name} — ${c.role}`}>
      <span className="stock-dot" />
      <span className="tree-name"><strong>{c.symbol}</strong> <span className="muted small">{c.name}</span></span>
      <span className="small muted" title="share of this company's revenue">{pct(c.share_new ?? c.share_old)}</span>
      <span className="tree-rev muted">{c.revenue_old != null ? num(c.revenue_old) : ""}</span>
      <span className="tree-rev">{c.revenue_new != null ? num(c.revenue_new) : ""}</span>
      <span className="tree-growth"><GrowthPill v={c.growth_pct} /></span>
    </Link>
  ));
}

// Right side when nothing is selected: all sectors as cards.
function Overview({ roots, onSelect }) {
  const { older, newer } = useApp();
  return (
    <div className="stack">
      <h2>All sectors</h2>
      <div className="small muted">Choose a sector here or on the left; click again to go deeper.</div>
      <div className="tiles">
        {roots.map((k) => (
          <button key={k.node_id} className="tile" onClick={() => onSelect(k.node_id)}>
            <div className="row between full"><span className="tile-title">{k.name}</span><GrowthPill v={k.growth_pct} /></div>
            <div className="small muted">{k.companies} companies</div>
            <div className="small">{older} {money(k.revenue_old)}</div>
            <div className="small">{newer} <strong>{money(k.revenue_new)}</strong></div>
          </button>
        ))}
      </div>
    </div>
  );
}

function NodeDetail({ node, byId, kidsMap, onSelect }) {
  const { older, newer, run } = useApp();
  const navigate = useNavigate();
  const [minShare, setMinShare] = useState(0);
  const [sort, setSort] = useState("revenue_new");
  const [filter, setFilter] = useState("");
  const { data: detail } = useApi(`/api/tree/nodes/${node.node_id}`);
  const { data: comps, loading } = useApi(`/api/tree/nodes/${node.node_id}/companies?min_share=${minShare}`);
  const kids = kidsMap.get(node.node_id) || [];

  const crumbs = [];
  let cur = node;
  while (cur) { crumbs.unshift(cur); cur = cur.parent_id != null ? byId.get(cur.parent_id) : null; }

  const val = (c) => (sort === "share" ? c.share_new ?? c.share_old : c[sort]) ?? -1e9;
  const f = filter.trim().toLowerCase();
  const sorted = [...(comps || [])].filter((c) => !f || c.symbol.toLowerCase().includes(f) || c.name.toLowerCase().includes(f))
    .sort((a, b) => val(b) - val(a));

  const csv = () => {
    const head = `symbol,name,share_${older}_pct,share_${newer}_pct,revenue_${older}_cr,revenue_${newer}_cr,growth_pct,role`;
    const lines = sorted.map((c) => [c.symbol, `"${c.name.replaceAll('"', '""')}"`, c.share_old ?? "", c.share_new ?? "", c.revenue_old ?? "", c.revenue_new ?? "", c.growth_pct ?? "", c.role].join(","));
    const url = URL.createObjectURL(new Blob([[head, ...lines].join("\n")], { type: "text/csv" }));
    Object.assign(document.createElement("a"), { href: url, download: `${node.name}.csv` }).click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="stack">
      <div className="crumbs">
        <a onClick={() => onSelect(null)}>All sectors</a>
        {crumbs.map((c) => <span key={c.node_id}> › <a onClick={() => onSelect(c.node_id)}>{c.name}</a></span>)}
      </div>
      <div className="row between">
        <h2>{node.name} <Badge>level {node.level}</Badge></h2>
      </div>
      {detail?.aliases?.length > 0 && <div className="small muted">Aliases: {detail.aliases.map((a) => <code key={a}>{a}</code>)}</div>}
      <div className="metrics">
        <div className="metric"><div className="label">Companies</div><div className="value">{node.companies}</div></div>
        <div className="metric"><div className="label">Revenue {older}</div><div className="value">{money(node.revenue_old)}</div></div>
        <div className="metric"><div className="label">Revenue {newer}</div><div className="value">{money(node.revenue_new)}</div></div>
        <div className="metric"><div className="label">Growth</div><div className="value"><Growth v={node.growth_pct} /></div></div>
      </div>

      {kids.length > 0 && (
        <Card title={`Sub-sectors of ${node.name} (${kids.length})`}>
          <div className="tiles">
            {kids.map((k) => (
              <button key={k.node_id} className="tile" onClick={() => onSelect(k.node_id)}>
                <div className="row between full"><span className="tile-title">{k.name} {(kidsMap.get(k.node_id) || []).length > 0 && <span className="muted">▸</span>}</span><GrowthPill v={k.growth_pct} /></div>
                <div className="small muted">{k.companies} companies</div>
                <div className="small">{money(k.revenue_old)} → <strong>{money(k.revenue_new)}</strong></div>
              </button>
            ))}
          </div>
        </Card>
      )}

      <Card title={kids.length ? `All stocks in this branch (${sorted.length})` : `Stocks (${sorted.length})`} actions={<>
        <input placeholder="Filter stocks…" value={filter} onChange={(e) => setFilter(e.target.value)} style={{ width: 140 }} />
        <label className="small">Min share
          <select value={minShare} onChange={(e) => setMinShare(Number(e.target.value))}>
            {[0, 5, 10, 25, 40, 50, 75].map((v) => <option key={v} value={v}>{v}%</option>)}
          </select></label>
        <label className="small">Sort
          <select value={sort} onChange={(e) => setSort(e.target.value)}>
            <option value="revenue_new">Revenue {newer}</option><option value="revenue_old">Revenue {older}</option>
            <option value="growth_pct">Growth</option><option value="share">Share</option>
          </select></label>
        <button onClick={csv} disabled={!sorted.length}>CSV</button>
      </>}>
        {loading && !comps ? <Loading /> : sorted.length === 0 ? <div className="muted pad">No companies match.</div> : (
          <table className="table hover">
            <thead><tr><th>Symbol</th><th>Company</th><th className="num">Share {older}</th><th className="num">Share {newer}</th>
              <th className="num">Rev {older}</th><th className="num">Rev {newer}</th><th className="num">Growth</th><th>Role</th></tr></thead>
            <tbody>
              {sorted.map((c) => (
                <tr key={c.company_id} onClick={() => navigate(`/company/${c.company_id}?from=${node.node_id}`)}>
                  <td><Link to={`/company/${c.company_id}?from=${node.node_id}`}><strong>{c.symbol}</strong></Link></td>
                  <td>{c.name}</td>
                  <td className="num muted">{pct(c.share_old)}</td>
                  <td className="num">{pct(c.share_new)}</td>
                  <td className="num muted">{num(c.revenue_old)}</td>
                  <td className="num">{num(c.revenue_new)}</td>
                  <td className="num"><Growth v={c.growth_pct} /></td>
                  <td><Badge color={c.role === "Primary" ? "blue" : "gray"}>{c.role}</Badge></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>

      {!node.system && node.level < MAX_LEVEL && (
        <details className="card" key={`add-${node.node_id}`}>
          <summary><strong>+ Add a {LEVEL_NAMES[node.level + 1]?.toLowerCase() || "sub-sector"} under {node.name}</strong></summary>
          <NewNodeForm parent={node} onCreated={onSelect} onSelectExisting={onSelect} />
        </details>
      )}
      {!node.system && <NodeEdit node={node} run={run} onSelect={onSelect} />}
    </div>
  );
}

// The tree has exactly 3 levels (config.yaml taxonomy.max_depth); the server refuses deeper.
const MAX_LEVEL = 3;
const LEVEL_NAMES = { 1: "Sector", 2: "Industry", 3: "Sub-industry" };

// Create a sector (parent null) or a node under `parent`. While typing, existing nodes with
// a similar name at that level are shown: reuse one instead of making a near-duplicate.
function NewNodeForm({ parent, onCreated, onSelectExisting, onCancel }) {
  const { run } = useApp();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [aliases, setAliases] = useState("");
  const [similar, setSimilar] = useState(null);
  const parentId = parent?.node_id ?? null;
  const level = parent ? parent.level + 1 : 1;

  useEffect(() => {
    const q = name.trim();
    const t = setTimeout(() => {
      const qs = new URLSearchParams({ name: q });
      if (parentId != null) qs.set("parent_id", String(parentId));
      api(`/api/nodes/similar?${qs}`).then(setSimilar).catch(() => setSimilar(null));
    }, q ? 300 : 0);
    return () => clearTimeout(t);
  }, [name, parentId]);

  const close = similar?.matches?.filter((m) => m.score >= 70) || [];
  const exact = close.find((m) => m.score === 100);
  const create = async () => {
    const r = await run(() => api("/api/nodes", { method: "POST", body: {
      parent_id: parentId, name: name.trim(), description: description.trim() || null,
      aliases: aliases.split(",").map((a) => a.trim()).filter(Boolean) } }));
    if (r?.node_id) { setName(""); setDescription(""); setAliases(""); onCreated?.(r.node_id); }
  };

  if (similar?.refused) return <div className="alert info small pad">{similar.refused}</div>;
  return (
    <div className="card stack pad">
      <strong>{parent ? `New ${LEVEL_NAMES[level].toLowerCase()} under ${parent.path || parent.name}` : "New sector"}</strong>
      <div className="small muted">
        Level {level} of {MAX_LEVEL} ({LEVEL_NAMES[level]}). Use a generic name many companies would share,
        in Title Case and plural (“Tractors”, “Hotels and Resorts”), without company or brand names.
      </div>
      <input autoFocus placeholder={`${LEVEL_NAMES[level]} name`} value={name} onChange={(e) => setName(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter" && name.trim() && !exact) create(); }} />
      <input placeholder="One-line description (optional)" value={description} onChange={(e) => setDescription(e.target.value)} />
      <input placeholder="Other names, comma separated (optional)" value={aliases} onChange={(e) => setAliases(e.target.value)} />
      {close.length > 0 && (
        <div className="alert info small">
          {exact ? "This name already exists at this level:" : "Similar nodes already exist at this level; reuse one if it fits:"}
          <ul>{close.map((m) => (
            <li key={m.node_id}>
              {m.path} <span className="muted">({m.score}%)</span>{" "}
              {onSelectExisting && <button className="link small" onClick={() => onSelectExisting(m.node_id)}>open</button>}
            </li>
          ))}</ul>
        </div>
      )}
      <div className="row gap">
        <button className="primary" disabled={!name.trim()} onClick={create}>
          Create {LEVEL_NAMES[level].toLowerCase()}
        </button>
        {onCancel && <button onClick={onCancel}>Cancel</button>}
      </div>
    </div>
  );
}

function NodeEdit({ node, run, onSelect }) {
  const [name, setName] = useState(node.name);
  const [parent, setParent] = useState(null);
  const [target, setTarget] = useState(null);
  useEffect(() => { setName(node.name); setParent(null); setTarget(null); }, [node.node_id, node.name]);
  return (
    <details className="card">
      <summary><strong>Edit this node</strong> <span className="small muted">(rename, move, merge)</span></summary>
      <div className="stack pad">
        <div className="row gap">
          <input value={name} onChange={(e) => setName(e.target.value)} />
          <button disabled={!name.trim() || name === node.name}
            onClick={() => run(() => api(`/api/nodes/${node.node_id}/rename`, { method: "POST", body: { name } }))}>Rename</button>
        </div>
        <div className="row gap">
          <NodePicker value={parent} onChange={setParent} exclude={[node.node_id]} placeholder="Move under…" />
          <button disabled={!parent} onClick={() => run(() => api(`/api/nodes/${node.node_id}/move`, { method: "POST", body: { parent_id: parent } }))}>Move</button>
          <ConfirmButton onConfirm={() => run(() => api(`/api/nodes/${node.node_id}/move`, { method: "POST", body: { parent_id: null } }))}>Make it a sector</ConfirmButton>
        </div>
        <div className="row gap">
          <NodePicker value={target} onChange={setTarget} level={node.level} exclude={[node.node_id]} placeholder="Merge into…" />
          <ConfirmButton disabled={!target} onConfirm={async () => {
            const r = await run(() => api(`/api/nodes/${node.node_id}/merge`, { method: "POST", body: { target_id: target } }));
            if (r) onSelect(target);
          }}>Merge</ConfirmButton>
        </div>
      </div>
    </details>
  );
}
