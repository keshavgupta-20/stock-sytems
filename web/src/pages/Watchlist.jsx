import { Link } from "react-router-dom";
import { api } from "../api";
import { Card, Empty, ErrorBox, Growth, Loading } from "../components/ui";
import { useApp, useData } from "../context";
import { money } from "../format";

export default function Watchlist() {
  const { run } = useApp();
  const { data, error, loading } = useData(() => api("/api/watchlist"), []);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  const { older, newer, rows } = data;
  if (!rows.length) return <Empty>Your watchlist is empty. Use the ☆ Watchlist button on a stock page.</Empty>;
  const o = older.toLowerCase(), n = newer.toLowerCase();
  return (
    <div className="stack">
      <h2>Watchlist</h2>
      <Card>
        <table className="table hover">
          <thead><tr><th>Symbol</th><th>Company</th><th>Primary sector</th><th className="num">Revenue {newer}</th><th className="num">Growth {newer}</th><th className="num">Growth {older}</th><th className="num">Max share Δ</th><th>Latest note</th><th className="num">Alerts</th><th /></tr></thead>
          <tbody>{rows.map((r) => (
            <tr key={r.company_id}>
              <td><Link to={`/company/${r.company_id}`}><strong>{r.symbol}</strong></Link></td>
              <td className="small">{r.name}</td><td className="small">{r.primary_path || "—"}</td>
              <td className="num">{money(r[`revenue_${n}`])}</td>
              <td className="num"><Growth v={r[`growth_${n}`]} /></td><td className="num"><Growth v={r[`growth_${o}`]} /></td>
              <td className="num">{r.biggest_change_pts == null ? "—" : `${r.biggest_change_pts > 0 ? "+" : ""}${r.biggest_change_pts.toFixed(1)} pts`}</td>
              <td className="small">{r.latest_note || "—"}</td><td className="num">{r.alerts}</td>
              <td><button className="link" onClick={() => run(() => api(`/api/company/${r.company_id}/watchlist`, { method: "POST", body: { on: false } }), `${r.symbol} removed`)}>Remove</button></td>
            </tr>
          ))}</tbody>
        </table>
      </Card>
    </div>
  );
}
