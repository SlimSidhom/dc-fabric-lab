// SPDX-License-Identifier: Apache-2.0
/* DC Fabric Lab - browser client. No build step, no framework. */
"use strict";

// ------------------------------------------------------------------ utils
const $ = (s, el = document) => el.querySelector(s);
const NS = "http://www.w3.org/2000/svg";

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k.startsWith("aria-") && typeof v === "boolean") { el.setAttribute(k, String(v)); continue; }
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "html") el.innerHTML = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const c of kids.flat(Infinity)) if (c !== null && c !== undefined && c !== false) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
}
function s(tag, attrs = {}, ...kids) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== undefined && v !== null) el.setAttribute(k, v);
  for (const c of kids.flat(Infinity)) if (c) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
}
const fmtBps = (b) => b >= 1e9 ? `${(b / 1e9).toFixed(2)} Gb/s` : b >= 1e6 ? `${(b / 1e6).toFixed(0)} Mb/s` : b >= 1e3 ? `${(b / 1e3).toFixed(0)} kb/s` : `${Math.round(b)} b/s`;
const clone = (o) => JSON.parse(JSON.stringify(o));
const esc = (t) => String(t).replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));

const api = {
  async req(method, path, body) {
    const r = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw { status: r.status, detail: data.detail || data };
    return data;
  },
  get: (p) => api.req("GET", p),
  put: (p, b) => api.req("PUT", p, b),
  post: (p, b) => api.req("POST", p, b || {}),
};

// ------------------------------------------------------------------ state
const S = {
  st: null,
  tel: { links: {}, sessions: {}, nodes: {} },
  tab: "fabric",
  sel: null,                 // {type: "node"|"link", id}
  draft: null,
  dirty: false,
  issues: [],
  path: null,                // {links:Set, label}
  jobs: {},
  traffic: { src: "", dst: "", kind: "ping", duration: 10, streams: 4, udp: false, bandwidth: "1G", result: null, jobId: null, busy: false },
  device: { cfgView: "pending", cli: "", out: "" },
  geo: null,
};

// -------------------------------------------------------------- loading
let refreshTimer = null;
async function refresh() {
  S.st = await api.get("/api/state");
  if (!S.dirty) S.draft = clone(S.st.intent);
  S.device.cfg = null;
  for (const j of S.st.jobs) S.jobs[j.id] = j;
  if (!$("#log").childElementCount) S.st.log.forEach(addLog);
  renderHeader();
  renderCanvas();
  renderPanel();
  renderPending();
}
const refreshSoon = () => { clearTimeout(refreshTimer); refreshTimer = setTimeout(refresh, 120); };

function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.type === "telemetry") {
      S.tel = m; paintTelemetry();
      if (S.tab === "device") {
        const typing = $("#panelBody").contains(document.activeElement) && /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName);
        typing ? liveDevice() : renderPanel();
      }
    }
    else if (m.type === "log") addLog(m);
    else if (m.type === "state") refreshSoon();
    else if (m.type === "job") onJob(m.job);
  };
  ws.onclose = () => setTimeout(connect, 1500);
}

function onJob(job) {
  S.jobs[job.id] = job;
  if (job.id === S.traffic.jobId && job.status !== "running") {
    S.traffic.busy = false;
    S.traffic.result = { kind: "iperf", ...(job.result || {}) };
    if (S.tab === "traffic") renderPanel();
  }
  renderHeader();
  renderPending();
}
const running = (kind) => Object.values(S.jobs).some((j) => j.status === "running" && (!kind || j.kind === kind));

// --------------------------------------------------------------- header
function renderHeader() {
  const st = S.st; if (!st) return;
  const sel = $("#topology");
  sel.replaceChildren(...st.topologies.map((f) => h("option", { value: f, selected: f === st.topology.file }, f.replace(".clab.yml", ""))));
  sel.disabled = !["absent", "error"].includes(st.lab.state) || running();
  const lab = $("#labState");
  const busy = running("deploy") ? "Deploying…" : running("destroy") ? "Destroying…" : null;
  const words = { running: "Lab running", absent: "Lab not deployed", partial: "Lab partly running", error: "Docker unavailable" };
  lab.textContent = busy || words[st.lab.state] || st.lab.state;
  lab.className = "lab-state " + (busy ? "busy" : st.lab.state);
  lab.title = st.lab.error || "";
  $("#deployBtn").disabled = !!busy || st.lab.state === "running";
  $("#destroyBtn").disabled = !!busy || st.lab.state === "absent";
  $("#mode").textContent = st.mode === "simulation" ? "Simulation" : "containerlab";
  $("#mode").title = st.mode === "simulation" ? "No containers: a built-in model of the fabric answers instead" : "Driving a real containerlab lab";
}

// ---------------------------------------------------------------- canvas
const ROWS = ["external", "isp", "gateway", "superspine", "spine", "leaf", "host"];
const ROW_LABEL = { external: "Internet", isp: "ISP", gateway: "DC gateways", superspine: "Super-spines", spine: "Spines", leaf: "Leaves", host: "Hosts" };
const SIZE = { device: [132, 42], host: [96, 36], isp: [116, 38], external: [116, 36] };
const sizeOf = (n) => n.role === "host" ? SIZE.host : n.role === "isp" ? SIZE.isp : n.role === "external" ? SIZE.external : SIZE.device;

function computeLayout(topo) {
  const byRole = {};
  for (const n of topo.nodes) (byRole[n.role] ||= []).push(n);
  const rows = ROWS.filter((r) => byRole[r]?.length);
  const pos = {};
  const left = 120, colW = 172, podGap = 70, rowH = 112, top = 56;
  const leaves = byRole.leaf || [];
  let x = left, lastPod = null;
  const pods = {};
  for (const l of leaves) {
    if (lastPod !== null && l.pod !== lastPod) x += podGap;
    pos[l.name] = { x, y: 0 };
    (pods[l.pod ?? 0] ||= []).push(x);
    lastPod = l.pod; x += colW;
  }
  const width = Math.max(x - colW + SIZE.device[0] / 2 + 70, 640);
  const span = (xs) => [Math.min(...xs), Math.max(...xs)];
  const spread = (names, x0, x1) => {
    names.forEach((nm, i) => { pos[nm] = { x: names.length === 1 ? (x0 + x1) / 2 : x0 + (i * (x1 - x0)) / (names.length - 1), y: 0 }; });
  };
  const center = leaves.length ? (span(Object.values(pods).flat())[0] + span(Object.values(pods).flat())[1]) / 2 : width / 2;
  // spines over their pod
  const spines = byRole.spine || [];
  const spinePods = {};
  for (const sp of spines) (spinePods[sp.pod ?? 0] ||= []).push(sp.name);
  for (const [pod, names] of Object.entries(spinePods)) {
    const xs = pods[pod] || Object.values(pods).flat();
    const [a, b] = xs.length ? span(xs) : [center - 100, center + 100];
    spread(names, a, b);
  }
  const centered = (names, gap) => spread(names, center - (gap * (names.length - 1)) / 2, center + (gap * (names.length - 1)) / 2);
  centered((byRole.superspine || []).map((n) => n.name), 300);
  centered((byRole.gateway || []).map((n) => n.name), 260);
  centered((byRole.isp || []).map((n) => n.name), 200);
  centered((byRole.external || []).map((n) => n.name), 200);
  // hosts under their leaf
  const hostsOf = {};
  for (const l of topo.links) if (l.kind === "access") (hostsOf[l.a] ||= []).push(l.b);
  for (const [leaf, hosts] of Object.entries(hostsOf)) {
    const cx = pos[leaf]?.x ?? center;
    hosts.forEach((hn, i) => { pos[hn] = { x: cx + (i - (hosts.length - 1) / 2) * 104, y: 0 }; });
  }
  for (const n of byRole.host || []) if (!pos[n.name]) pos[n.name] = { x: center, y: 0 };
  rows.forEach((r, i) => (byRole[r] || []).forEach((n) => { pos[n.name].y = top + i * rowH; }));
  const height = top + (rows.length - 1) * rowH + 70;
  return { pos, rows, width, height, pods, rowY: Object.fromEntries(rows.map((r, i) => [r, top + i * rowH])) };
}

function anchors(topo, geo) {
  // spread link endpoints along the top/bottom edge of each node, ordered by the far end's x
  const ends = {};
  for (const l of topo.links) {
    const pa = geo.pos[l.a], pb = geo.pos[l.b];
    const aUp = pa.y < pb.y;
    (ends[`${l.a}|${aUp ? "b" : "t"}`] ||= []).push({ l, far: pb.x, me: "a" });
    (ends[`${l.b}|${aUp ? "t" : "b"}`] ||= []).push({ l, far: pa.x, me: "b" });
  }
  const out = {};
  for (const [key, list] of Object.entries(ends)) {
    const [name, side] = key.split("|");
    const node = topo.nodes.find((n) => n.name === name);
    const [w, hgt] = sizeOf(node);
    const p = geo.pos[name];
    list.sort((u, v) => u.far - v.far);
    list.forEach((e, i) => {
      const x = p.x - w / 2 + 14 + ((w - 28) * (i + 0.5)) / list.length;
      const y = side === "b" ? p.y + hgt / 2 : p.y - hgt / 2;
      (out[e.l.id] ||= {})[e.me] = { x, y };
    });
  }
  return out;
}

function renderCanvas() {
  const st = S.st; if (!st) return;
  const topo = st.topology;
  const sig = topo.file + topo.nodes.length;
  if (!S.geo || S.geo.sig !== sig) { S.geo = computeLayout(topo); S.geo.sig = sig; S.geo.anch = anchors(topo, S.geo); }
  const geo = S.geo;
  const svgEl = $("#canvas");
  svgEl.setAttribute("viewBox", `0 0 ${geo.width} ${geo.height}`);
  svgEl.setAttribute("preserveAspectRatio", "xMidYMid meet");
  const g = [];
  // pods
  for (const [pod, xs] of Object.entries(geo.pods)) {
    if (Object.keys(geo.pods).length < 2) break;
    const x0 = Math.min(...xs) - 86, x1 = Math.max(...xs) + 86;
    const y0 = (geo.rowY.spine ?? geo.rowY.leaf) - 40, y1 = (geo.rowY.host ?? geo.rowY.leaf) + 38;
    g.push(s("rect", { class: "pod-zone", x: x0, y: y0, width: x1 - x0, height: y1 - y0, rx: 6 }));
    g.push(s("text", { class: "pod-label", x: x0 + 10, y: y1 - 10 }, `Pod ${pod}`));
  }
  for (const r of geo.rows) g.push(s("text", { class: "tier-label", x: 14, y: geo.rowY[r] + 4 }, ROW_LABEL[r]));
  // links
  for (const l of topo.links) {
    const an = geo.anch[l.id]; if (!an) continue;
    const [p1, p2] = an.a.y < an.b.y ? [an.a, an.b] : [an.b, an.a];
    const my = (p1.y + p2.y) / 2;
    const d = `M${p1.x},${p1.y} C${p1.x},${my} ${p2.x},${my} ${p2.x},${p2.y}`;
    const hit = s("path", { class: "link-hit", d, "data-link": l.id });
    hit.addEventListener("click", (e) => { e.stopPropagation(); select({ type: "link", id: l.id }); });
    const title = s("title", {}, `${l.a} ${l.a_if}  ⟷  ${l.b} ${l.b_if}`);
    hit.append(title);
    g.push(hit, s("path", { class: `link ${l.kind}`, d, id: `L-${l.id}` }),
      s("path", { class: "traffic", d, id: `T-${l.id}`, "stroke-width": 0, "data-down": an.a.y < an.b.y ? "a" : "b" }),
      s("text", { class: "rate", id: `R-${l.id}`, x: (p1.x + p2.x) / 2 + 6, y: my - 4 }, ""));
  }
  // nodes
  for (const n of topo.nodes) {
    const p = geo.pos[n.name]; const [w, hgt] = sizeOf(n);
    const kind = n.role === "host" ? "host" : n.role;
    const grp = s("g", { class: `node ${kind}`, id: `N-${n.name}`, transform: `translate(${p.x - w / 2},${p.y - hgt / 2})`, tabindex: 0, role: "button", "aria-label": `${n.name}, ${n.role}` });
    grp.append(s("rect", { class: "face", width: w, height: hgt, rx: n.role === "host" || n.role === "external" ? 8 : 3 }));
    grp.append(s("circle", { class: "status", cx: 12, cy: hgt / 2, r: 4.5 }));
    grp.append(s("text", { class: "name", x: 24, y: hgt / 2 - 1 }, n.name));
    grp.append(s("text", { class: "sub", x: 24, y: hgt / 2 + 12, id: `S-${n.name}` }, subLabel(n)));
    if (n.rr) grp.append(s("text", { class: "rr-tag", x: w - 22, y: 13 }, "RR"));
    grp.addEventListener("click", (e) => { e.stopPropagation(); select({ type: "node", id: n.name }); });
    grp.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select({ type: "node", id: n.name }); } });
    g.push(grp);
  }
  // port LEDs
  for (const l of topo.links) {
    const an = geo.anch[l.id]; if (!an) continue;
    for (const side of ["a", "b"]) {
      const node = l[side]; const pt = an[side];
      const nodeEl = g.find((x) => x.id === `N-${node}`);
      const p = geo.pos[node]; const [w, hgt] = sizeOf(topo.nodes.find((n) => n.name === node));
      const ly = pt.y > p.y ? hgt - 5 : 1;
      nodeEl.append(s("rect", { class: "port", id: `P-${l.id}-${side}`, x: pt.x - (p.x - w / 2) - 3, y: ly, width: 6, height: 4, rx: 1 }));
    }
  }
  svgEl.replaceChildren(...g);
  svgEl.onclick = () => select(null);
  paintTelemetry();
}

function subLabel(n) {
  const st = S.st;
  if (n.role === "host") {
    const ips = st.attachments.filter((a) => a.host === n.name).map((a) => a.ip);
    return st.intent.fabric.underlay && st.intent.fabric.overlay && ips.length ? ips[0] + (ips.length > 1 ? ` +${ips.length - 1}` : "") : "no address";
  }
  if (n.role === "external") return "203.0.113.10";
  if (n.role === "isp") return `AS ${st.intent.fabric.isp_asn}`;
  if (st.intent.fabric.underlay && n.asn) return `AS ${n.asn}  ${n.loopback}`;
  return (n.type || "").toUpperCase();
}

function linkClass(l) {
  const st = S.st, t = S.tel.links?.[l.id];
  if (st.lab.state !== "running" || !t) return "idle";
  if (t.admin === "disable" || t.oper === "down") return "down";
  if (l.kind === "fabric") {
    if (!t.bgp) return "idle";
    return t.bgp === "established" ? "up" : "warn";
  }
  if (l.kind === "access") return S.tel.nodes?.[l.b] === "ok" ? "up" : "idle";
  if (l.kind === "wan") {
    const gw = st.topology.nodes.find((n) => n.name === l.b)?.role === "gateway" ? l.b : l.a;
    const sess = Object.entries(S.tel.sessions?.[gw] || {}).filter(([ip]) => ip.startsWith("100.64."));
    if (!sess.length) return "idle";
    return sess.some(([, v]) => v === "established") ? "up" : "warn";
  }
  return "up";
}

function paintTelemetry() {
  const st = S.st; if (!st || !S.geo) return;
  for (const l of st.topology.links) {
    const el = document.getElementById(`L-${l.id}`); if (!el) continue;
    const cls = linkClass(l);
    const dim = S.path && !S.path.links.has(l.id);
    el.setAttribute("class", `link ${l.kind} ${cls}${dim ? " dim" : ""}${S.sel?.type === "link" && S.sel.id === l.id ? " selected" : ""}`);
    const t = S.tel.links?.[l.id] || { ab: 0, ba: 0 };
    const tr = document.getElementById(`T-${l.id}`), rate = document.getElementById(`R-${l.id}`);
    const peak = Math.max(t.ab || 0, t.ba || 0);
    if (peak > 1e6 && cls !== "down") {
      const w = 2 + Math.min(5, Math.log10(peak / 1e6 + 1) * 1.8);
      const downIsA = tr.dataset.down === "a";
      const downBps = downIsA ? t.ab : t.ba, upBps = downIsA ? t.ba : t.ab;
      tr.setAttribute("stroke-width", w.toFixed(1));
      tr.setAttribute("class", `traffic ${downBps >= upBps ? "flow-ab" : "flow-ba"}${dim ? " dim" : ""}`);
      rate.textContent = fmtBps(peak);
    } else {
      tr.setAttribute("stroke-width", 0);
      rate.textContent = "";
    }
    for (const side of ["a", "b"]) {
      const p = document.getElementById(`P-${l.id}-${side}`);
      if (p) p.setAttribute("class", `port ${peak > 1e6 && cls !== "down" ? "traffic" : cls === "idle" ? "" : cls}`);
    }
  }
  for (const n of st.topology.nodes) {
    const el = document.getElementById(`N-${n.name}`); if (!el) continue;
    const health = st.lab.state !== "running" ? "absent" : (S.tel.nodes?.[n.name] || "idle");
    const kind = n.role === "host" ? "host" : n.role;
    el.setAttribute("class", `node ${kind} ${health}${S.sel?.type === "node" && S.sel.id === n.name ? " selected" : ""}`);
  }
  const note = $("#pathNote");
  if (S.path) {
    note.hidden = false;
    note.replaceChildren(h("span", {}, S.path.label), h("button", { class: "btn small ghost", onclick: () => { S.path = null; paintTelemetry(); } }, "Clear"));
  } else note.hidden = true;
}

function select(sel) {
  S.sel = sel;
  $("#deviceTab").hidden = !sel;
  if (sel) { S.tab = "device"; S.device.out = ""; S.device.cfgView = "pending"; S.device.cfg = null; }
  else if (S.tab === "device") S.tab = "fabric";
  paintTelemetry();
  renderPanel();
}

// ----------------------------------------------------------------- panel
function renderPanel() {
  if (!S.st) return;
  document.querySelectorAll(".tab").forEach((t) => t.setAttribute("aria-selected", t.dataset.tab === S.tab));
  $("#deviceTab").hidden = !S.sel;
  if (S.sel) $("#deviceTab").textContent = S.sel.type === "link" ? "Link" : S.sel.id;
  const body = $("#panelBody");
  const keep = body.scrollTop;
  const view = { fabric: viewFabric, networks: viewNetworks, traffic: viewTraffic, device: viewDevice }[S.tab]();
  body.replaceChildren(view);
  body.scrollTop = keep;
}

function issuesBox() {
  if (!S.issues.length) return null;
  return h("div", { class: "issues", role: "alert" }, h("strong", {}, "Not saved:"), h("ul", {}, S.issues.map((i) => h("li", {}, i))));
}

let saveTimer = null;
function edit(fn, immediate = false) {
  fn(S.draft);
  S.dirty = true;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(save, immediate ? 0 : 450);
}
async function save() {
  try {
    await api.put("/api/intent", S.draft);
    S.issues = []; S.dirty = false;
    await refresh();
  } catch (e) {
    S.issues = Array.isArray(e.detail) ? e.detail : [String(e.detail?.detail || e.detail || "Could not save")];
    S.dirty = true;
    renderPanel();
  }
}

function toggle(label, desc, checked, onchange) {
  const id = "t" + Math.random().toString(36).slice(2, 8);
  return h("div", { class: "switch-row" },
    h("label", { for: id }, h("strong", {}, label), h("p", {}, desc)),
    h("span", { class: "switch" }, h("input", { type: "checkbox", id, checked, role: "switch", onchange: (e) => onchange(e.target.checked) }), h("span")));
}
function field(label, value, onchange, attrs = {}) {
  return h("label", { class: "field" }, label, h("input", { value, onchange: (e) => onchange(e.target.value), ...attrs }));
}

// ------------------------------------------------------------ 1 fabric
function viewFabric() {
  const st = S.st, f = S.draft.fabric, topo = st.topology;
  const rrs = topo.route_reflectors.join(" and ");
  const num = (k) => (v) => edit((d) => { d.fabric[k] = Number(v); });
  const str = (k) => (v) => edit((d) => { d.fabric[k] = v.trim(); });
  const fabricNodes = topo.nodes.filter((n) => ["superspine", "spine", "leaf", "gateway"].includes(n.role));
  return h("div", {},
    h("h2", {}, "Build the IP fabric"),
    h("p", { class: "lede" }, `Bring the fabric up in two steps. The underlay gives every switch its own AS and runs eBGP over point-to-point /31 links, so each loopback is reachable over every equal-cost path. The EVPN overlay then peers the leaves and gateways with the route reflectors on ${rrs}.`),
    issuesBox(),
    toggle("Underlay: eBGP IP fabric", "Interfaces, loopbacks, one AS per leaf and gateway, one per spine tier, ECMP across all uplinks.", f.underlay,
      (v) => edit((d) => { d.fabric.underlay = v; if (!v) d.fabric.overlay = false; }, true)),
    toggle("Overlay: BGP EVPN", `iBGP AS ${f.overlay_asn} between loopbacks, route reflectors on ${rrs}. Needed before any tenant network can be pushed.`, f.overlay,
      (v) => edit((d) => { d.fabric.overlay = v; if (v) d.fabric.underlay = true; }, true)),
    h("details", { class: "more" },
      h("summary", {}, "Addressing and AS numbers"),
      h("div", { class: "fields" },
        field("Point-to-point pool", f.p2p_pool, str("p2p_pool")),
        field("Loopback pool", f.loopback_pool, str("loopback_pool")),
        field("Super-spine AS", f.asn_superspine, num("asn_superspine"), { type: "number" }),
        field("Spine AS (+ pod number)", f.asn_spine_base, num("asn_spine_base"), { type: "number" }),
        field("Leaf AS (+ leaf index)", f.asn_leaf_base, num("asn_leaf_base"), { type: "number" }),
        field("Gateway AS (+ index)", f.asn_gateway_base, num("asn_gateway_base"), { type: "number" }),
        field("Overlay (EVPN) AS", f.overlay_asn, num("overlay_asn"), { type: "number" }),
        field("ECMP paths", f.ecmp, num("ecmp"), { type: "number", min: 1, max: 64 }),
        field("Fabric link IP MTU", f.underlay_mtu, num("underlay_mtu"), { type: "number", min: 1280, max: 9486 }),
        field("WAN hand-off pool", f.wan_pool, str("wan_pool")),
        field("ISP AS", f.isp_asn, num("isp_asn"), { type: "number" }),
      ),
      h("p", { class: "hint" }, "Changing a pool re-addresses every link on the next apply; sessions flap while it commits.")),
    h("h3", {}, "Addressing plan"),
    h("table", { class: "grid" },
      h("thead", {}, h("tr", {}, h("th", {}, "Node"), h("th", {}, "Role"), h("th", { class: "num" }, "AS"), h("th", { class: "num" }, "Loopback"))),
      h("tbody", {}, fabricNodes.map((n) => h("tr", {},
        h("td", {}, h("a", { href: "#", onclick: (e) => { e.preventDefault(); select({ type: "node", id: n.name }); } }, n.name)),
        h("td", {}, n.role + (n.pod ? ` (pod ${n.pod})` : "") + (n.rr ? ", RR" : "")),
        h("td", { class: "num" }, n.asn), h("td", { class: "num" }, n.loopback))))),
  );
}

// ---------------------------------------------------------- 2 networks
function viewNetworks() {
  const st = S.st, d = S.draft;
  const hosts = st.topology.nodes.filter((n) => n.role === "host");
  const live = st.intent.fabric.underlay && st.intent.fabric.overlay;
  const vrfOpts = (cur) => [h("option", { value: "", selected: !cur }, "none (layer 2 only)"), ...d.vrfs.map((v) => h("option", { value: v.name, selected: v.name === cur }, v.name))];
  const nextVlan = () => { let v = 10; while (d.segments.some((x) => x.vlan === v)) v += 10; return v; };
  const addSeg = () => edit((d) => {
    const vlan = nextVlan();
    d.segments.push({ name: `net${vlan}`, vlan, vni: 10000 + vlan, subnet: `10.10.${vlan % 256}.0/24`, vrf: d.vrfs[0]?.name || null });
  }, true);
  const addVrf = () => edit((d) => {
    let i = d.vrfs.length + 1; const names = ["blue", "red", "green", "orange", "violet"];
    const name = names.find((n) => !d.vrfs.some((v) => v.name === n)) || `vrf${i}`;
    d.vrfs.push({ name, l3_vni: 50000 + i, external: false, wan_vlan: 100 + i - 1 });
  }, true);
  const renameSeg = (old, nu) => edit((d) => {
    d.segments.find((x) => x.name === old).name = nu;
    d.attachments.forEach((a) => { if (a.segment === old) a.segment = nu; });
  });
  const renameVrf = (old, nu) => edit((d) => {
    d.vrfs.find((x) => x.name === old).name = nu;
    d.segments.forEach((x) => { if (x.vrf === old) x.vrf = nu; });
  });
  const gwOf = (net) => { const [a] = net.split("/"); const p = a.split(".").map(Number); p[3] += 1; return p.join("."); };
  const attIp = (host, seg) => st.attachments.find((a) => a.host === host && a.segment === seg)?.ip;

  return h("div", {},
    h("h2", {}, "Tenant networks"),
    h("p", { class: "lede" }, "A network is a VLAN stretched across the fabric with EVPN-VXLAN. Put it in a VRF and every leaf routes it with the same anycast gateway (symmetric IRB). Mark a VRF external and the DC gateways exchange routes for it with the ISP."),
    issuesBox(),
    !live ? h("div", { class: "note" }, "These networks are saved now and pushed once the underlay and EVPN overlay are on (step 1).") : null,
    h("h3", {}, "VRFs"),
    d.vrfs.length ? h("table", { class: "grid" },
      h("thead", {}, h("tr", {}, h("th", {}, "Name"), h("th", {}, "L3 VNI"), h("th", {}, "To ISP"), h("th", {}, "WAN VLAN"), h("th"))),
      h("tbody", {}, d.vrfs.map((v, i) => h("tr", {},
        h("td", { class: "cell" }, h("input", { value: v.name, "aria-label": "VRF name", onchange: (e) => renameVrf(v.name, e.target.value.trim()) })),
        h("td", { class: "cell" }, h("input", { class: "narrow", type: "number", value: v.l3_vni, "aria-label": "L3 VNI", onchange: (e) => edit((d) => { d.vrfs[i].l3_vni = Number(e.target.value); }) })),
        h("td", { class: "cell" }, h("input", { type: "checkbox", checked: v.external, "aria-label": "Connect to ISP", onchange: (e) => edit((d) => { d.vrfs[i].external = e.target.checked; }, true) })),
        h("td", { class: "cell" }, h("input", { class: "narrow", type: "number", value: v.wan_vlan, disabled: !v.external, "aria-label": "WAN VLAN", onchange: (e) => edit((d) => { d.vrfs[i].wan_vlan = Number(e.target.value); }) })),
        h("td", {}, h("button", { class: "icon-btn", title: `Delete VRF ${v.name}`, "aria-label": `Delete VRF ${v.name}`, onclick: () => edit((d) => { d.vrfs.splice(i, 1); d.segments.forEach((x) => { if (x.vrf === v.name) x.vrf = null; }); }, true) }, "✕")),
      )))) : h("p", { class: "hint" }, "No VRF yet: networks stay layer 2 only."),
    h("div", { class: "row-actions" }, h("button", { class: "btn small", onclick: addVrf }, "Add VRF")),

    h("h3", {}, "Networks"),
    d.segments.length ? h("div", { class: "nets" }, d.segments.map((x, i) => h("div", { class: "net" },
      h("label", { class: "field name" }, "Name", h("input", { value: x.name, onchange: (e) => renameSeg(x.name, e.target.value.trim()) })),
      h("label", { class: "field" }, "VRF", h("select", { onchange: (e) => edit((d) => { d.segments[i].vrf = e.target.value || null; }, true) }, vrfOpts(x.vrf))),
      h("button", { class: "icon-btn", title: `Delete ${x.name}`, "aria-label": `Delete network ${x.name}`, onclick: () => edit((d) => { d.segments.splice(i, 1); d.attachments = d.attachments.filter((a) => a.segment !== x.name); }, true) }, "✕"),
      h("label", { class: "field" }, "VLAN", h("input", { type: "number", min: 2, max: 4094, value: x.vlan, onchange: (e) => edit((d) => { d.segments[i].vlan = Number(e.target.value); }) })),
      h("label", { class: "field" }, "VNI", h("input", { type: "number", value: x.vni, onchange: (e) => edit((d) => { d.segments[i].vni = Number(e.target.value); }) })),
      h("label", { class: "field" }, "Subnet", h("input", { value: x.subnet, onchange: (e) => edit((d) => { d.segments[i].subnet = e.target.value.trim(); }) })),
      h("p", { class: "hint gw" }, x.vrf ? `Anycast gateway ${gwOf(x.subnet)} on every leaf with a host in ${x.name}` : "Bridged only: hosts in this network can reach each other, nothing else"),
    ))) : h("p", { class: "hint" }, "No networks yet."),
    h("div", { class: "row-actions" },
      h("button", { class: "btn small", onclick: addSeg }, "Add network"),
      h("button", { class: "btn small", onclick: async () => { await api.post("/api/intent/example"); S.dirty = false; refresh(); } }, "Load example tenant")),

    h("h3", {}, "Attach hosts"),
    d.segments.length ? h("table", { class: "grid matrix" },
      h("thead", {}, h("tr", {}, h("th", {}, "Host"), d.segments.map((x) => h("th", { class: "att" }, x.name, h("br"),
        h("span", { class: `vrf-chip${x.vrf ? "" : " l2"}` }, x.vrf || "L2"))))),
      h("tbody", {}, hosts.map((hn) => h("tr", {},
        h("th", { class: "host" }, hn.name),
        d.segments.map((x) => {
          const on = d.attachments.some((a) => a.host === hn.name && a.segment === x.name);
          const ip = attIp(hn.name, x.name);
          return h("td", { class: "att" },
            h("input", { type: "checkbox", checked: on, "aria-label": `Attach ${hn.name} to ${x.name}`, onchange: (e) => edit((d) => {
              if (e.target.checked) d.attachments.push({ host: hn.name, segment: x.name, ip: null });
              else d.attachments = d.attachments.filter((a) => !(a.host === hn.name && a.segment === x.name));
            }, true) }),
            on && ip ? h("small", {}, ip) : null);
        }))))) : null,
    h("p", { class: "hint" }, "Each host reaches the networks on VLAN-tagged sub-interfaces of eth1; addresses are assigned from the subnet automatically."),
  );
}

// ----------------------------------------------------------- 3 traffic
function viewTraffic() {
  const st = S.st, T = S.traffic;
  const eps = st.endpoints;
  const srcHosts = [...new Set(eps.filter((e) => e.segment).map((e) => e.host))];
  if (!srcHosts.includes(T.src)) T.src = srcHosts[0] || "";
  const dsts = eps.filter((e) => e.host !== T.src || e.segment === null);
  if (!dsts.some((e) => e.id === T.dst)) T.dst = dsts.find((e) => e.host !== T.src)?.id || dsts[0]?.id || "";
  const kinds = [["ping", "Ping"], ["traceroute", "Traceroute"], ["iperf", "iperf3"]];
  const lab = st.lab.state === "running";

  const run = async () => {
    T.busy = true; T.result = null; renderPanel();
    await showPath(false);
    try {
      if (T.kind === "iperf") {
        const job = await api.post("/api/traffic/iperf", { src: T.src, dst: T.dst, duration: T.duration, streams: T.streams, udp: T.udp, bandwidth: T.bandwidth });
        T.jobId = job.id; T.started = Date.now();
      } else {
        T.result = { kind: T.kind, ...(await api.post(`/api/traffic/${T.kind}`, { src: T.src, dst: T.dst, count: 5 })) };
        T.busy = false;
      }
    } catch (e) {
      T.busy = false; T.result = { kind: T.kind, ok: false, error: String(e.detail?.detail || e.detail || e) };
    }
    renderPanel();
  };

  return h("div", {},
    h("h2", {}, "Send traffic"),
    h("p", { class: "lede" }, "Pick two endpoints. Ping and traceroute answer within seconds; iperf3 runs for the time you choose while the links show live throughput and the ECMP paths it takes."),
    !lab ? h("div", { class: "note" }, "Deploy the lab first.") :
      !srcHosts.length ? h("div", { class: "note" }, "No host has an address yet. Turn on the underlay and overlay, attach hosts to a network, then apply.") : null,
    h("div", { class: "fields" },
      h("label", { class: "field" }, "From", h("select", { onchange: (e) => { T.src = e.target.value; renderPanel(); } },
        srcHosts.map((x) => h("option", { value: x, selected: x === T.src }, x)))),
      h("label", { class: "field" }, "To", h("select", { onchange: (e) => { T.dst = e.target.value; } },
        dsts.map((e) => h("option", { value: e.id, selected: e.id === T.dst }, e.label))))),
    h("div", { class: "row-actions" },
      h("div", { class: "seg", role: "group", "aria-label": "Test" }, kinds.map(([k, label]) =>
        h("button", { "aria-pressed": T.kind === k, onclick: () => { T.kind = k; renderPanel(); } }, label)))),
    T.kind === "iperf" ? h("div", { class: "fields", style: "margin-top:12px" },
      h("label", { class: "field" }, "Duration (s)", h("input", { type: "number", min: 2, max: 120, value: T.duration, onchange: (e) => { T.duration = Number(e.target.value); } })),
      h("label", { class: "field" }, "Parallel streams", h("input", { type: "number", min: 1, max: 16, value: T.streams, onchange: (e) => { T.streams = Number(e.target.value); } })),
      h("label", { class: "field" }, "Protocol", h("select", { onchange: (e) => { T.udp = e.target.value === "udp"; renderPanel(); } },
        h("option", { value: "tcp", selected: !T.udp }, "TCP"), h("option", { value: "udp", selected: T.udp }, "UDP"))),
      T.udp ? h("label", { class: "field" }, "Rate per stream", h("input", { value: T.bandwidth, onchange: (e) => { T.bandwidth = e.target.value; } })) : null,
    ) : null,
    h("div", { class: "row-actions" },
      h("button", { class: "btn primary", disabled: !lab || !T.src || !T.dst || T.busy, onclick: run },
        T.busy ? (T.kind === "iperf" ? "iperf3 running…" : "Running…") : { ping: "Run ping", traceroute: "Run traceroute", iperf: "Start iperf3" }[T.kind]),
      h("button", { class: "btn", disabled: !T.src || !T.dst, onclick: () => showPath(true) }, "Show path")),
    trafficResult(),
  );
}

async function showPath(announce) {
  const T = S.traffic;
  if (!T.src || !T.dst) return;
  const r = await api.get(`/api/path?src=${encodeURIComponent(T.src)}&dst=${encodeURIComponent(T.dst)}`);
  if (!r.ok) { if (announce) { S.path = { links: new Set(), label: `No path: ${r.reason}` }; paintTelemetry(); } return; }
  const dst = S.st.endpoints.find((e) => e.id === T.dst);
  S.path = { links: new Set(r.links), label: `${T.src} → ${dst ? dst.ip : T.dst}: ${r.ecmp} equal-cost fabric path${r.ecmp === 1 ? "" : "s"}` };
  paintTelemetry();
}

function trafficResult() {
  const T = S.traffic, r = T.result;
  if (T.busy && T.kind === "iperf") {
    const secs = Math.max(0, T.duration - Math.round((Date.now() - (T.started || Date.now())) / 1000));
    return h("div", { class: "result" }, h("div", { class: "big" }, `${secs} s left`), h("p", { class: "hint" }, "Watch the fabric: yellow runs carry the streams, labelled with live throughput."));
  }
  if (!r) return null;
  const wrap = h("div", { class: "result" });
  if (r.error) {
    wrap.append(h("div", { class: "big fail" }, "Failed"), h("p", {}, r.error));
  } else if (r.kind === "ping") {
    wrap.append(h("div", { class: `big ${r.ok ? "ok" : "fail"}` }, `${r.received}/${r.sent} replies`),
      r.rtt_avg ? h("p", { class: "hint" }, `Average round trip ${r.rtt_avg} ms`) : null);
  } else if (r.kind === "traceroute") {
    wrap.append(h("div", { class: `big ${r.ok ? "ok" : "fail"}` }, r.ok ? `${r.hops.length} hop${r.hops.length === 1 ? "" : "s"}` : "No answer"),
      h("p", { class: "hint" }, "Only overlay hops (gateways, ISP) answer: the spines forward VXLAN without decrementing the tenant TTL."));
  } else if (r.kind === "iperf") {
    wrap.append(h("div", { class: `big ${r.ok ? "ok" : "fail"}` }, r.ok ? fmtBps(r.bps).replace("b/s", "bit/s") : "Failed"));
    if (r.intervals?.length > 1) wrap.append(spark(r.intervals));
    if (r.ok && r.bps < 50e6) wrap.append(h("p", { class: "hint" }, "SR Linux container images without a license forward at most 1,000 packets per second, so a few Mbit/s is the expected ceiling. The test proves the path works end to end, not line-rate capacity."));
    const facts = [];
    if (r.retransmits !== undefined && r.retransmits !== null) facts.push(`${r.retransmits} TCP retransmits`);
    if (r.lost_percent !== undefined && r.lost_percent !== null) facts.push(`${r.lost_percent}% datagrams lost`);
    if (r.paths) facts.push(`${new Set(r.paths.map((p) => p.join())).size} distinct ECMP paths used by ${r.paths.length} streams`);
    if (facts.length) wrap.append(h("p", { class: "hint" }, facts.join(". ") + "."));
  }
  if (r.hint) wrap.append(h("div", { class: "issues", style: "margin-top:10px" }, h("strong", {}, "Why it failed (simulator): "), r.hint));
  if (r.output) wrap.append(h("pre", { class: "out" }, r.output));
  return wrap;
}

function spark(vals) {
  const w = 300, hgt = 48, max = Math.max(...vals) * 1.1 || 1;
  const pts = vals.map((v, i) => [(i * w) / (vals.length - 1), hgt - (v / max) * hgt]);
  const line = pts.map((p, i) => `${i ? "L" : "M"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
  return s("svg", { class: "spark", viewBox: `0 0 ${w} ${hgt}`, preserveAspectRatio: "none", role: "img", "aria-label": "Throughput per second" },
    s("path", { class: "area", d: `${line} L${w},${hgt} L0,${hgt} Z` }), s("path", { d: line }));
}

// -------------------------------------------------------------- device
const QUICK = {
  srl: ["show network-instance default protocols bgp neighbor", "show interface", "show network-instance default route-table", "show system lldp neighbor", "info flat"],
  host: ["ip -br addr", "ip route"],
  isp: ["vtysh -c 'show bgp summary'", "ip -br addr"],
};

function viewDevice() {
  if (!S.sel) return h("div");
  return S.sel.type === "link" ? viewLink() : viewNode();
}

function ipOwners() {
  const map = {};
  for (const n of S.st.topology.nodes) {
    if (n.loopback) map[n.loopback] = n.name;
    for (const i of n.interfaces) if (i.ip) map[i.ip.split("/")[0]] = `${n.name} ${i.if}`;
  }
  return map;
}

function viewNode() {
  const st = S.st, n = st.topology.nodes.find((x) => x.name === S.sel.id);
  if (!n) return h("p", {}, "Node not found in this topology.");
  const health = S.tel.nodes?.[n.name] || (st.lab.state === "running" ? "idle" : "absent");
  const isSrl = n.kind === "nokia_srlinux" || n.kind === "srl";
  const words = { ok: "healthy", warn: "sessions down", idle: "not configured", configured: "configured", absent: "not deployed" };
  const kv = [["Role", n.role + (n.pod ? `, pod ${n.pod}` : "") + (n.rr ? ", route reflector" : "")],
    ["Model", isSrl ? `Nokia SR Linux ${String(n.type || "").toUpperCase()}` : n.image],
    ["Container", n.container || "–"], ["Management IP", n.mgmt_ip || "–"]];
  if (n.asn) kv.push(["AS", n.asn], ["Loopback", n.loopback]);
  if (n.role === "host") {
    const atts = st.attachments.filter((a) => a.host === n.name);
    kv.push(["Leaf port", atts[0] ? `${atts[0].leaf} ${atts[0].leaf_if}` : (n.interfaces[0] ? `${n.interfaces[0].peer} ${n.interfaces[0].peer_if}` : "–")]);
    atts.forEach((a) => kv.push([`${a.segment} (VLAN ${a.vlan})`, `${a.ip}/${a.prefixlen}`]));
  }
  const rates = (lid) => { const t = S.tel.links?.[lid]; return t ? Math.max(t.ab, t.ba) : 0; };
  const sess = S.tel.sessions?.[n.name] || {};
  const owners = ipOwners();
  const quick = isSrl ? QUICK.srl : n.role === "isp" ? QUICK.isp : QUICK.host;

  const runCli = async (cmd) => {
    S.device.cli = cmd; S.device.out = "Running…"; renderPanel();
    const r = await api.get(`/api/nodes/${n.name}/cli?cmd=${encodeURIComponent(cmd)}`);
    S.device.out = r.output; renderPanel();
  };
  const loadCfg = async () => { S.device.cfg = await api.get(`/api/nodes/${n.name}/config`); renderPanel(); };
  if ((!S.device.cfg || S.device.cfgFor !== n.name) && !S.device.loading) {
    S.device.cfgFor = n.name; S.device.loading = true;
    loadCfg().finally(() => { S.device.loading = false; });
  }
  const cfg = S.device.cfg;

  return h("div", {},
    h("h2", {}, n.name, " ", h("span", { class: `state-pill ${health === "ok" ? "up" : health}` }, words[health] || health)),
    h("dl", { class: "kv" }, kv.map(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])),
    h("h3", {}, "Interfaces"),
    h("table", { class: "grid", id: "ifTable" },
      h("thead", {}, h("tr", {}, h("th", {}, "Port"), h("th", {}, "Neighbor"), h("th", {}, "Address"), h("th", {}, "State"), h("th", { class: "num" }, "Rate"))),
      h("tbody", {}, n.interfaces.map((i) => {
        const l = st.topology.links.find((x) => x.id === i.link);
        const cls = l ? linkClass(l) : "idle";
        return h("tr", {},
          h("td", {}, h("a", { href: "#", onclick: (e) => { e.preventDefault(); select({ type: "link", id: i.link }); } }, i.if)),
          h("td", {}, `${i.peer} ${i.peer_if}`), h("td", {}, i.ip || ""),
          h("td", {}, h("span", { class: `state-pill ${cls}` }, { up: "up", warn: "BGP down", down: "down", idle: st.lab.state === "running" ? "no config" : "–" }[cls])),
          h("td", { class: "num", "data-rate": i.link }, rates(i.link) > 1e5 ? fmtBps(rates(i.link)) : ""));
      }))),
    Object.keys(sess).length ? [h("h3", {}, "BGP sessions"),
      h("table", { class: "grid", id: "bgpTable" },
        h("thead", {}, h("tr", {}, h("th", {}, "Peer"), h("th", {}, "Neighbor"), h("th", {}, "State"))),
        h("tbody", {}, Object.entries(sess).map(([ip, v]) => h("tr", {}, h("td", {}, ip),
          h("td", {}, owners[ip] || (ip.startsWith("100.64.") ? "isp" : "")),
          h("td", {}, h("span", { class: `state-pill ${v}` }, v))))))] : null,
    h("h3", {}, "Run a command"),
    h("div", { class: "chips" }, quick.map((c) => h("button", { class: "chip", onclick: () => runCli(c), disabled: st.lab.state !== "running" }, c))),
    h("form", { class: "cmd-row", onsubmit: (e) => { e.preventDefault(); const v = e.target.cmd.value.trim(); if (v) runCli(v); } },
      h("input", { name: "cmd", value: S.device.cli, placeholder: isSrl ? "show network-instance ip-vrf-blue route-table" : "ip route", "aria-label": "Command" }),
      h("button", { class: "btn small", disabled: st.lab.state !== "running" }, "Run")),
    S.device.out ? h("pre", { class: "out" }, S.device.out) : null,
    h("h3", {}, "Configuration"),
    cfg && cfg.type === "srl" ? [
      h("div", { class: "seg", role: "group", "aria-label": "Configuration view" }, [["pending", "Pending change"], ["desired", "Full design"], ["running", "Last pushed"]].map(([k, label]) =>
        h("button", { "aria-pressed": S.device.cfgView === k, onclick: () => { S.device.cfgView = k; renderPanel(); } }, label))),
      cliBlock(cfg[S.device.cfgView], S.device.cfgView === "pending" ? "In sync with the design: nothing to push." : "Nothing yet.")]
      : cfg && cfg.type === "linux" ? h("pre", { class: "out" }, cfg.script)
        : h("p", { class: "hint" }, cfg ? "This node is not configured by the simulator." : "Loading…"),
  );
}

function cliBlock(lines, empty) {
  if (!lines || !lines.length) return h("p", { class: "hint" }, empty);
  return h("pre", { class: "out", html: lines.map((l) => l.startsWith("delete") ? `<span class="del">${esc(l)}</span>` : /^(enter|commit)/.test(l) ? `<span class="meta">${esc(l)}</span>` : esc(l)).join("\n") });
}

function liveDevice() {
  // update rates in place without re-rendering inputs
  document.querySelectorAll("[data-rate]").forEach((td) => {
    const t = S.tel.links?.[td.dataset.rate]; const r = t ? Math.max(t.ab, t.ba) : 0;
    td.textContent = r > 1e5 ? fmtBps(r) : "";
  });
  if (S.sel?.type === "link") {
    const el = $("#linkRates"); if (el) el.replaceWith(linkRates());
  }
}

function linkRates() {
  const l = S.st.topology.links.find((x) => x.id === S.sel.id);
  const t = S.tel.links?.[l.id] || { ab: 0, ba: 0 };
  return h("dl", { class: "kv", id: "linkRates" },
    h("dt", {}, `${l.a} → ${l.b}`), h("dd", {}, fmtBps(t.ab || 0)),
    h("dt", {}, `${l.b} → ${l.a}`), h("dd", {}, fmtBps(t.ba || 0)));
}

function viewLink() {
  const st = S.st, l = st.topology.links.find((x) => x.id === S.sel.id);
  if (!l) return h("p", {}, "Link not found.");
  const t = S.tel.links?.[l.id] || {};
  const cls = linkClass(l);
  const disabled = st.intent.fabric.disabled_links.includes(l.id);
  const end = (name, ifn) => {
    const n = st.topology.nodes.find((x) => x.name === name);
    const i = n.interfaces.find((x) => x.link === l.id);
    return h("div", {}, h("a", { href: "#", onclick: (e) => { e.preventDefault(); select({ type: "node", id: name }); } }, name), ` ${ifn}`, i?.ip ? h("div", { class: "hint" }, i.ip) : null);
  };
  const kindWords = { fabric: "Fabric link (eBGP underlay)", access: "Host access port", wan: "WAN hand-off to the ISP", ext: "Internet segment" };
  const canShut = l.kind !== "ext";
  return h("div", {},
    h("h2", {}, "Link"),
    h("p", { class: "lede" }, kindWords[l.kind]),
    h("div", { class: "fields" }, end(l.a, l.a_if), end(l.b, l.b_if)),
    h("h3", {}, "State"),
    h("dl", { class: "kv" },
      h("dt", {}, "Admin"), h("dd", {}, disabled ? "shut down" : "enabled"),
      h("dt", {}, "Oper"), h("dd", {}, t.oper || "–"),
      l.kind === "fabric" ? [h("dt", {}, "BGP"), h("dd", {}, h("span", { class: `state-pill ${t.bgp || ""}` }, t.bgp || "not configured"))] : null),
    h("h3", {}, "Throughput"), linkRates(),
    canShut ? h("div", { class: "row-actions" },
      h("button", { class: disabled ? "btn primary" : "btn warn", disabled: st.lab.state !== "running",
        onclick: async () => { await api.post("/api/links/admin", { link: l.id, enabled: disabled }); } },
        disabled ? "Bring link up" : "Shut down link")) : null,
    canShut ? h("p", { class: "hint" }, l.kind === "fabric"
      ? "Shutting a fabric link withdraws its eBGP session; traffic moves to the remaining equal-cost paths."
      : "Sets the port admin-state on the SR Linux side.") : null,
    cls === "idle" && st.lab.state === "running" && l.kind === "fabric" ? h("p", { class: "hint" }, "No BGP on this link yet: turn on the underlay in step 1.") : null,
  );
}

// -------------------------------------------------------------- pending
function renderPending() {
  const st = S.st; if (!st) return;
  const el = $("#pending");
  const n = st.pending.length;
  const applying = running("apply");
  el.className = "pending" + (n && st.lab.state === "running" ? " has" : "");
  if (st.lab.state !== "running") {
    el.replaceChildren(h("p", {}, n ? `The design is ready for ${n} devices. Deploy the lab to push it.` : "Deploy the lab to start."));
    return;
  }
  if (applying) { el.replaceChildren(h("p", {}, "Applying changes…")); return; }
  if (!n) { el.replaceChildren(h("p", {}, "The lab matches the design.")); return; }
  el.replaceChildren(
    h("p", {}, `${n} device${n === 1 ? "" : "s"} differ${n === 1 ? "s" : ""} from the design.`),
    h("button", { class: "btn small ghost", onclick: openReview }, "Review"),
    h("button", { class: "btn small primary", onclick: () => api.post("/api/apply") }, "Apply changes"));
}

async function openReview() {
  const dlg = $("#review");
  const fill = async () => {
    const full = $("#fullPush").checked;
    const plan = await api.get(`/api/plan?full=${full}`);
    const pend = Object.entries(plan.nodes).filter(([, v]) => v.pending);
    $("#reviewSummary").textContent = pend.length ? `${pend.length} devices will be updated in one commit each.` : "Nothing to push.";
    $("#reviewBody").replaceChildren(
      ...plan.warnings.map((w) => h("div", { class: "note" }, w)),
      ...pend.map(([name, v]) => {
        const lines = v.type === "srl" ? ["enter candidate private", ...v.deletes, ...v.resets, ...v.sets, "commit now"] : v.script.split("\n");
        const summary = v.type === "srl" ? `${v.sets.length} set, ${v.deletes.length + v.resets.length} delete` : "shell script (docker exec)";
        return h("details", {}, h("summary", {}, h("b", {}, name), h("span", {}, summary)), cliBlock(lines, ""));
      }));
  };
  $("#fullPush").onchange = fill;
  await fill();
  dlg.showModal();
}

// ------------------------------------------------------------------ log
function addLog(m) {
  const box = $("#log");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  const t = new Date((m.ts || Date.now() / 1000) * 1000).toLocaleTimeString([], { hour12: false });
  box.append(h("div", { class: m.level }, h("span", { class: "t" }, t + " "), h("span", { class: "s" }, (m.src || "app").padEnd(13) + " "), m.msg));
  while (box.childElementCount > 600) box.firstChild.remove();
  if (atEnd) box.scrollTop = box.scrollHeight;
}

// ----------------------------------------------------------------- wire
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => {
  S.tab = t.dataset.tab;
  if (S.tab !== "device") { /* keep selection, just switch view */ }
  renderPanel();
}));
$("#deployBtn").onclick = () => api.post("/api/lab/deploy");
$("#destroyBtn").onclick = () => { if (confirm("Destroy the lab? All containers and their state are removed.")) api.post("/api/lab/destroy"); };
$("#topology").onchange = async (e) => {
  try { await api.post("/api/topology", { file: e.target.value }); S.geo = null; select(null); S.dirty = false; await refresh(); }
  catch (err) { alert(err.detail?.detail || err.detail); }
};
$("#consoleToggle").onclick = (e) => { const b = e.currentTarget; b.setAttribute("aria-expanded", b.getAttribute("aria-expanded") !== "true"); };
$("#review").addEventListener("close", () => { if ($("#review").returnValue === "apply") api.post(`/api/apply?full=${$("#fullPush").checked}`); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && S.sel && !$("#review").open) select(null); });
setInterval(() => { if (S.traffic.busy && S.traffic.kind === "iperf" && S.tab === "traffic") renderPanel(); }, 1000);

refresh().then(connect);
