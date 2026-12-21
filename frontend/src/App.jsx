import { useCallback, useEffect, useState } from "react";

const S = sessionStorage;
const VERDICTS = ["interested", "price_concern", "callback_requested", "renewal_claimed", "not_interested", "human_required", "unreachable", "wrong_person", "do_not_call", "unknown"];
const KINDS = ["escalation", "renewal_link", "verify_renewal", "manual_review"];
const tone = (v) => (["interested"].includes(v) ? "ok" : ["price_concern", "callback_requested"].includes(v) ? "warn" : ["do_not_call", "human_required", "wrong_person"].includes(v) ? "bad" : "");
const fmt = (d) => (d ? new Date(d).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" }) : "-");
const pct = (c) => (c == null ? "-" : Math.round(c * 100) + "%");
const words = (s) => (s || "").replaceAll("_", " ");

async function api(path, { method = "GET", body } = {}) {
  const r = await fetch("/api" + path, {
    method,
    headers: { Authorization: "Bearer " + S.tok, "X-Staff-Name": S.who || "", "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (r.status === 401 || r.status === 503) { S.clear(); location.reload(); }
  const data = await r.json().catch(() => null);
  if (!r.ok) throw new Error(typeof data?.detail === "string" ? data.detail : r.statusText);
  return data;
}

function useApi(path) {
  const [data, setData] = useState(null), [error, setError] = useState(null);
  const load = useCallback(() => { api(path).then((d) => { setData(d); setError(null); }).catch((e) => setError(e.message)); }, [path]);
  useEffect(load, [load]);
  return [data, error, load];
}
const Badge = ({ v }) => <span className={"badge " + tone(v)}>{v ? words(v) : "not scored"}</span>;
const Wait = ({ data, error, children }) => error ? <div className="panel err">Could not load: {error}</div> : data ? children : <p className="mute">Loading...</p>;
const names = {};
function Name({ id }) {
  const [n, setN] = useState(names[id]);
  useEffect(() => { if (!names[id]) api("/customers/" + id).then((c) => { names[id] = c.name; setN(c.name); }).catch(() => {}); }, [id]);
  return n || "#" + id;
}
const Bars = ({ obj }) => { const max = Math.max(1, ...Object.values(obj || {})); const e = Object.entries(obj || {});
  return e.length ? e.map(([k, v]) => <div className="bar" key={k}><span>{words(k)}</span><i style={{ width: Math.max(4, (v / max) * 220) }} />{v}</div>) : <span className="mute">Nothing yet</span>; };
const act = (fn, done) => async () => { try { await fn(); done?.(); } catch (e) { alert(e.message); } };

function Login({ onIn }) {
  const [tok, setTok] = useState(""), [who, setWho] = useState(""), [err, setErr] = useState("");
  const go = async (e) => { e.preventDefault(); S.tok = tok.trim(); S.who = who.trim();
    try { await api("/dashboard/summary"); onIn(); } catch { S.clear(); setErr("Wrong token, or the API is not reachable"); } };
  return <form className="panel login" onSubmit={go}><b>Renewal Agent</b>
    <span className="mute">Enter the service token. It stays in this browser tab only.</span>
    <input type="password" placeholder="Service token" value={tok} onChange={(e) => setTok(e.target.value)} required />
    <input placeholder="Your name (recorded on every change)" value={who} onChange={(e) => setWho(e.target.value)} required />
    <button className="p">Sign in</button><span className="err">{err}</span></form>;
}

function Dashboard({ go }) {
  const [s, error] = useApi("/dashboard/summary");
  return <Wait data={s} error={error}>{s && <>
    <div className="cards">{[["Calls today", s.calls_today, "calls"], ["Needing review", s.needs_review, "calls"],
      ["Open follow-ups", Object.values(s.follow_ups_open).reduce((a, b) => a + b, 0), "work"], ["Unassigned", s.follow_ups_unassigned, "work"],
      ["Pending callbacks", s.callbacks.pending ?? 0, "work"], ["Customers", s.customers, "customers"]].map(([l, v, to]) =>
      <div className="card" key={l} onClick={() => go(to)}><div className="n">{v}</div><div className="mute">{l}</div></div>)}</div>
    <div className="grid2"><div className="panel"><h2>Verdicts, last 7 days</h2><Bars obj={s.verdicts_7d} /></div>
      <div className="panel"><h2>Open follow-ups</h2><Bars obj={s.follow_ups_open} /><h3>Campaign queue</h3><Bars obj={s.campaign} /></div></div></>}</Wait>;
}

function Customers({ go }) {
  const [all, error] = useApi("/customers?limit=200"), [q, setQ] = useState(""), [pick, setPick] = useState(null);
  const [pols] = useApi(pick ? `/customers/${pick.id}/policies` : "/customers?limit=1"), [calls] = useApi(pick ? `/calls?customer_id=${pick.id}&limit=20` : "/customers?limit=1");
  const rows = (all || []).filter((c) => (c.name + c.phone).toLowerCase().includes(q.toLowerCase()));
  return <Wait data={all} error={error}>
    <div className="row"><input className="grow" placeholder="Search name or phone" value={q} onChange={(e) => setQ(e.target.value)} /></div>
    <div className="panel wrap"><table><thead><tr><th>Name</th><th>Phone</th><th>Consent</th><th>Do not call</th></tr></thead><tbody>
      {rows.map((c) => <tr className="click" key={c.id} onClick={() => setPick(c)}><td>{c.name}</td><td>{c.phone}</td><td>{c.consent ? "yes" : "no"}</td><td>{c.do_not_call ? <Badge v="do_not_call" /> : "no"}</td></tr>)}</tbody></table></div>
    {pick && Array.isArray(pols) && pols[0]?.insurer !== undefined || (pick && Array.isArray(pols) && pols.length === 0) ? <div className="panel"><h2>{pick.name} <span className="mute">{pick.phone}</span></h2>
      {!pick.do_not_call && <button className="d" onClick={act(async () => { if (confirm(`Stop all calls to ${pick.name}?`)) { await api("/customers/" + pick.id, { method: "PATCH", body: { do_not_call: true } }); pick.do_not_call = true; setPick({ ...pick }); } })}>Mark do-not-call</button>}
      <h3>Policies</h3><div className="wrap"><table><tbody>{pols.map((p) => <tr key={p.id}><td>{p.insurer}</td><td>{p.policy_number}</td><td>{words(p.policy_type)}</td><td>{p.expiry_date}</td><td>{p.status}</td></tr>)}</tbody></table></div>
      <h3>Calls</h3><div className="wrap"><table><tbody>{(Array.isArray(calls) ? calls : []).map((k) => <tr className="click" key={k.id} onClick={() => go("call", k.id)}><td>{fmt(k.created_at)}</td><td>{k.status}</td><td><Badge v={k.verdict} /></td><td>{pct(k.confidence)}</td></tr>)}</tbody></table></div></div> : null}
  </Wait>;
}

function Calls({ go }) {
  const [calls, error] = useApi("/calls?limit=200"), [v, setV] = useState(""), [rv, setRv] = useState(false);
  const rows = (calls || []).filter((c) => (!v || c.verdict === v) && (!rv || c.next_action === "manual_review" || c.verdict === "unknown"));
  return <Wait data={calls} error={error}>
    <div className="row"><select value={v} onChange={(e) => setV(e.target.value)}><option value="">All verdicts</option>{VERDICTS.map((x) => <option key={x} value={x}>{words(x)}</option>)}</select>
      <label><input type="checkbox" checked={rv} onChange={(e) => setRv(e.target.checked)} /> needs review only</label></div>
    <div className="panel wrap"><table><thead><tr><th>#</th><th>When</th><th>Customer</th><th>Status</th><th>Verdict</th><th>Confidence</th><th>Why</th></tr></thead><tbody>
      {rows.map((c) => <tr className="click" key={c.id} onClick={() => go("call", c.id)}><td>{c.id}</td><td>{fmt(c.created_at)}</td><td><Name id={c.customer_id} /></td><td>{c.status}</td><td><Badge v={c.verdict} /></td><td>{pct(c.confidence)}</td><td>{c.verdict_reason || "-"}</td></tr>)}</tbody></table></div>
  </Wait>;
}

function CallDetail({ id, go }) {
  const [c, error, reload] = useApi("/calls/" + id), [trail, , reloadTrail] = useApi(`/audit?entity=calls&entity_id=${id}`);
  const [verdict, setVerdict] = useState(""), [note, setNote] = useState("");
  const save = act(async () => {
    if (note.trim().length < 3) throw new Error("Please add a reason");
    if (verdict === "do_not_call" && !confirm("This also stops all future calls to this customer. Continue?")) return;
    await api(`/calls/${id}/review`, { method: "POST", body: { verdict: verdict || c.verdict || "unknown", note } });
  }, () => { setNote(""); reload(); reloadTrail(); });
  return <Wait data={c} error={error}>{c && <><div className="row"><button onClick={() => go("calls")}>&lt; All calls</button></div>
    <div className="grid2"><div className="panel"><h2>Call #{c.id} - <Name id={c.customer_id} /></h2>
      <p><Badge v={c.verdict} /> confidence {pct(c.confidence)}</p><p className="mute">Reason: {c.verdict_reason || "-"}</p>
      <p className="mute">Status {c.status} | intent {c.intent || "-"} | next action {words(c.next_action) || "-"}</p>
      <h3>Human review</h3><div className="row"><select value={verdict || c.verdict || "unknown"} onChange={(e) => setVerdict(e.target.value)}>{VERDICTS.map((x) => <option key={x} value={x}>{words(x)}</option>)}</select>
        <input className="grow" placeholder="Why are you changing it? (required)" value={note} onChange={(e) => setNote(e.target.value)} /><button className="p" onClick={save}>Save</button></div>
      <h3>Audit trail</h3>{(trail || []).length ? trail.map((a) => <div className="audit" key={a.id}>{fmt(a.at)} | {a.actor} | {a.action} | {Object.entries(a.changes).map(([k, x]) => `${k}: ${Array.isArray(x) ? x.join(" -> ") : x}`).join("; ")}</div>) : <span className="mute">No changes recorded</span>}</div>
      <div className="panel"><h2>Transcript</h2>{c.turns.length ? <div className="chat">{c.turns.map((t, i) => <div key={i} className={"msg " + t.speaker}><small>{t.speaker}</small>{t.text}</div>)}</div> : <span className="mute">No conversation recorded</span>}</div></div></>}</Wait>;
}

function Work({ go }) {
  const [kind, setKind] = useState(""), [un, setUn] = useState(false);
  const [fu, e1, loadFu] = useApi(`/follow-ups?status=open&limit=200${kind ? "&kind=" + kind : ""}${un ? "&unassigned=true" : ""}`), [cb, e2, loadCb] = useApi("/callbacks");
  const pending = (cb || []).filter((x) => x.status === "pending");
  return <><div className="panel"><h2>Escalations and follow-ups</h2>
    <div className="row"><select value={kind} onChange={(e) => setKind(e.target.value)}><option value="">All kinds</option>{KINDS.map((k) => <option key={k} value={k}>{words(k)}</option>)}</select>
      <label><input type="checkbox" checked={un} onChange={(e) => setUn(e.target.checked)} /> unassigned only</label></div>
    <Wait data={fu} error={e1}>{fu && (fu.length ? <div className="wrap"><table><thead><tr><th>Opened</th><th>Customer</th><th>Kind</th><th>Reason</th><th>Owner</th><th /></tr></thead><tbody>
      {fu.map((x) => <tr key={x.id}><td>{fmt(x.created_at)}</td><td><Name id={x.customer_id} /></td><td>{words(x.kind)}</td><td>{x.reason}</td><td>{x.assigned_to || "unassigned"}</td><td className="row" style={{ margin: 0 }}>
        <button onClick={act(async () => { const w = prompt("Assign to:", S.who); if (w) await api("/follow-ups/" + x.id, { method: "PATCH", body: { assigned_to: w } }); }, loadFu)}>Assign</button>
        <button onClick={() => go("call", x.call_id)}>Call</button>
        <button className="p" onClick={act(() => api("/follow-ups/" + x.id, { method: "PATCH", body: { status: "closed" } }), loadFu)}>Done</button></td></tr>)}</tbody></table></div> : <span className="mute">Nothing waiting. Well done.</span>)}</Wait></div>
    <div className="panel"><h2>Pending callbacks</h2><Wait data={cb} error={e2}>{pending.length ? <div className="wrap"><table><thead><tr><th>Due</th><th>Customer</th><th>Note</th><th /></tr></thead><tbody>
      {pending.map((x) => <tr key={x.id}><td>{fmt(x.scheduled_at)}</td><td><Name id={x.customer_id} /></td><td>{x.note || "-"}</td>
        <td><button className="d" onClick={act(async () => { if (confirm("Cancel this callback?")) await api(`/callbacks/${x.id}/cancel`, { method: "POST" }); }, loadCb)}>Cancel</button></td></tr>)}</tbody></table></div> : <span className="mute">No callbacks pending</span>}</Wait></div></>;
}

export default function App() {
  const [signedIn, setSignedIn] = useState(!!S.tok), [page, setPage] = useState({ name: "dashboard" });
  const go = (name, id) => setPage({ name, id });
  if (!signedIn) return <Login onIn={() => setSignedIn(true)} />;
  const nav = [["dashboard", "Dashboard"], ["customers", "Customers"], ["calls", "Calls"], ["work", "Work queue"]];
  return <><header><b>Renewal Agent</b><nav>{nav.map(([k, l]) => <button key={k} className={page.name === k || (k === "calls" && page.name === "call") ? "on" : ""} onClick={() => go(k)}>{l}</button>)}</nav>
    <span className="mute">{S.who}</span><button onClick={() => { S.clear(); location.reload(); }}>Sign out</button></header>
    <main key={page.name + (page.id || "")}>{page.name === "dashboard" ? <Dashboard go={go} /> : page.name === "customers" ? <Customers go={go} /> : page.name === "calls" ? <Calls go={go} />
      : page.name === "call" ? <CallDetail id={page.id} go={go} /> : <Work go={go} />}</main></>;
}
