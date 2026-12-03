#!/usr/bin/env python3
"""Live traffic map for the XDP program flows.c: topology with moving dots per protocol.
Start start_topo.py first (it writes topology.json). Run with sudo:  sudo python3 server.py"""
import argparse, json, os, shutil, socket, struct, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
MAP_NAME = "flow_stats"
PROTOS = ["other", "icmp", "tcp", "udp", "arp"]  # index = class used by flows.c


def find_bpftool():
    for cand in (shutil.which("bpftool"), "/usr/sbin/bpftool", "/usr/local/sbin/bpftool", "/usr/bin/bpftool"):
        if cand and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError("bpftool not found: install it (sudo dnf install bpftool)")


def bpftool(*args):
    out = subprocess.run([find_bpftool(), "-j", *args], capture_output=True, text=True, check=True).stdout
    return json.loads(out) if out.strip() else []


def hexbytes(v):
    return bytes(int(x, 16) for x in v)


def parse_entry(e):
    """One map entry -> (ifindex, proto, dst, packets, bytes), summed over CPUs (BTF or raw output)."""
    f = e.get("formatted", e)
    k = f["key"]
    if isinstance(k, list):
        ifindex, proto, dst = struct.unpack("<III", hexbytes(k)[:12])
    else:
        ifindex, proto, dst = k["ifindex"], k["proto"], k["dst"]
    pk = nb = 0
    for cpu in f.get("values", []):
        v = cpu["value"]
        p, b = struct.unpack("<QQ", hexbytes(v)[:16]) if isinstance(v, list) else (v["packets"], v["bytes"])
        pk += p
        nb += b
    return ifindex, proto, dst, pk, nb


def ifindex_of(name):
    try:
        return socket.if_nametoindex(name)
    except OSError:
        return None


def host_byte(mac):
    p = [int(x, 16) for x in mac.split(":")]
    return p[5] if len(p) == 6 and not any(p[:5]) else None


class Sampler(threading.Thread):
    def __init__(self, topo_path, interval):
        super().__init__(daemon=True)
        self.topo_path, self.interval = topo_path, interval
        self.prev, self.rates, self.result = {}, {}, {"error": "starting..."}
        self.lock = threading.Lock()

    def load_topology(self):
        try:
            with open(self.topo_path) as f:
                return json.load(f)
        except FileNotFoundError:
            raise RuntimeError("topology.json not found: start start_topo.py first")

    def sample(self):
        topo = self.load_topology()
        types = {n["name"]: n["type"] for n in topo["nodes"]}
        hb = {n["name"]: host_byte(n["mac"]) for n in topo["nodes"] if n["type"] == "host"}
        idx_of, sw_of = {}, {}
        for l in topo["links"]:
            for node, ifn in ((l["a"], l["a_if"]), (l["b"], l["b_if"])):
                if types[node] == "switch":
                    i = ifindex_of(ifn)
                    if i:
                        idx_of[ifn], sw_of[i] = i, node
        rx, dstc = {}, {}                      # cumulative counters from the map
        for mid in [m["id"] for m in bpftool("map", "show") if m.get("name") == MAP_NAME]:
            for e in bpftool("map", "dump", "id", str(mid)):
                i, p, d, pk, nb = parse_entry(e)
                c = rx.setdefault(i, {}).setdefault(p, [0, 0])
                c[0] += pk
                c[1] += nb
                if d and i in sw_of:           # frames entering a switch, addressed to host d
                    c = dstc.setdefault((sw_of[i], d), {}).setdefault(p, [0, 0])
                    c[0] += pk
                    c[1] += nb
        t = time.time()
        lanes, totals = [], {n: [0.0, 0.0] for n in PROTOS}
        for li, l in enumerate(topo["links"]):
            pair = []
            for dr in (0, 1):
                src, dst, dif = (l["a"], l["b"], l["b_if"]) if dr == 0 else (l["b"], l["a"], l["a_if"])
                if types[dst] == "switch":     # traffic entering the switch port at the receiving end
                    cum = rx.get(idx_of.get(dif), {})
                else:                          # switch -> host: frames entering the switch addressed to that host
                    cum = dstc.get((src, hb.get(dst)), {}) if hb.get(dst) else {}
                rates = {}
                for pn, name in enumerate(PROTOS):
                    pk, nb = cum.get(pn, [0, 0])
                    key, pv = (li, dr, pn), self.prev.get((li, dr, pn))
                    raw_p = raw_b = 0.0
                    if pv and t > pv[0]:
                        raw_p = max(0.0, (pk - pv[1]) / (t - pv[0]))
                        raw_b = max(0.0, (nb - pv[2]) * 8 / 1e6 / (t - pv[0]))
                    old = self.rates.get(key, (0.0, 0.0))
                    sp, sb = 0.6 * raw_p + 0.4 * old[0], 0.6 * raw_b + 0.4 * old[1]
                    sp, sb = (sp if sp > 0.05 else 0.0), (sb if sb > 0.0005 else 0.0)
                    self.prev[key], self.rates[key] = (t, pk, nb), (sp, sb)
                    rates[name] = [round(sp, 2), round(sb, 4)]
                    if types[src] == "host":   # count each frame once: where it enters the network
                        totals[name][0] += sp
                        totals[name][1] += sb
                pair.append(rates)
            lanes.append(pair)
        res = {"time": t, "protos": PROTOS, "topology": topo, "lanes": lanes,
               "totals": {k: [round(v[0], 2), round(v[1], 4)] for k, v in totals.items()}}
        with self.lock:
            self.result = res

    def run(self):
        while True:
            try:
                self.sample()
            except Exception as e:             # bpftool missing, no permission, no topology, ...
                with self.lock:
                    self.result = {"error": str(e)}
            time.sleep(self.interval)

    def state(self):
        with self.lock:
            return self.result


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live traffic map</title>
<style>
:root{--bg:#f4f6fa;--surface:#fff;--text:#1b2433;--muted:#6b7686;--line:#e4e8ef;--lane:#c5ccd8;--ok:#16a34a;--bad:#dc2626;--accent:#2563eb;--sw:#e8eefb;--swl:#9db3e6;--ho:#fff4e0;--hol:#e8c27a;--shadow:0 1px 2px rgba(16,24,40,.06),0 4px 14px rgba(16,24,40,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#0f1520;--surface:#182130;--text:#e8edf5;--muted:#93a0b4;--line:#263247;--lane:#3a475e;--ok:#4ade80;--bad:#f87171;--accent:#60a5fa;--sw:#1d2a46;--swl:#41609f;--ho:#3a2f19;--hol:#8a6a2c;--shadow:0 1px 2px rgba(0,0,0,.4)}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:1.5rem}
header{display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap;margin-bottom:1.25rem}
h1{display:flex;align-items:center;gap:.6rem;font-size:1.4rem;margin:0}
h1 svg{width:28px;height:28px;color:var(--accent)}
.live{display:flex;align-items:center;gap:.5rem;color:var(--muted);font-size:.85rem}
.dot{width:10px;height:10px;border-radius:50%;background:var(--ok);animation:pulse 2s infinite}
.live.off .dot{background:var(--bad);animation:none}
@keyframes pulse{0%{box-shadow:0 0 0 0 rgba(22,163,74,.5)}70%{box-shadow:0 0 0 8px rgba(22,163,74,0)}100%{box-shadow:0 0 0 0 rgba(22,163,74,0)}}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:.9rem;margin-bottom:1.25rem}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:.8rem 1rem;box-shadow:var(--shadow);cursor:pointer;user-select:none}
.tile.off{opacity:.4}
.tile .k{display:flex;align-items:center;gap:.5rem;color:var(--muted);font-size:.8rem}
.tile .k i{width:10px;height:10px;border-radius:50%}
.tile .v{font-size:1.3rem;font-weight:700;margin-top:.15rem;font-variant-numeric:tabular-nums}
.tile .s{color:var(--muted);font-size:.8rem}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:16px;padding:.5rem;box-shadow:var(--shadow)}
canvas{width:100%;display:block}
.note{color:var(--muted);font-size:.8rem;margin:.6rem .5rem .3rem}
</style></head><body><div class="wrap">
<header><h1><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="M12 7.5v4M12 11.5L6 17M12 11.5L18 17"/></svg>Live traffic map</h1>
<div class="live" id="live"><span class="dot"></span><span id="livetxt">Live</span></div></header>
<div class="tiles" id="tiles"></div>
<div class="panel"><canvas id="cv"></canvas>
<p class="note">Dots move in the direction of the traffic, one lane per direction. More dots = more packets per second. Click a protocol above to hide or show it. Hover over a lane for the numbers.</p></div>
</div>
<script>
const PROTOS = ['icmp', 'tcp', 'udp', 'arp', 'other'];
const LABEL = {icmp: 'ICMP (ping)', tcp: 'TCP', udp: 'UDP', arp: 'ARP', other: 'Other'};
const COL = {icmp: '#2563eb', tcp: '#16a34a', udp: '#f59e0b', arp: '#8b5cf6', other: '#9ca3af'};
const $ = id => document.getElementById(id);
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const num = n => n.toLocaleString('en-US', {maximumFractionDigits: 1});
let topo = null, topoKey = '', state = null, pos = {}, lanes = [], hidden = new Set(), parts = [], acc = {}, cur = {}, lastTs = 0, mouse = null, dpr = 1;

function setLive(ok, msg) { $('live').className = 'live' + (ok ? '' : ' off'); $('livetxt').textContent = ok ? 'Live' : (msg || 'No connection'); }

function buildLayout() {
  const adj = {}; topo.nodes.forEach(n => adj[n.name] = []);
  topo.links.forEach((l, i) => { adj[l.a].push([l.b, i]); adj[l.b].push([l.a, i]); });
  const sw = topo.nodes.filter(n => n.type == 'switch');
  const root = (topo.nodes.find(n => n.name == 's1') || sw[0] || topo.nodes[0]).name;
  const depth = {[root]: 0}, children = {}, q = [root];
  while (q.length) {
    const u = q.shift(); children[u] = [];
    for (const [v] of adj[u]) if (!(v in depth)) { depth[v] = depth[u] + 1; children[u].push(v); q.push(v); }
  }
  let leaf = 0; const x = {};
  (function place(u) {
    const c = children[u];
    if (!c.length) x[u] = leaf++; else { c.forEach(place); x[u] = (x[c[0]] + x[c[c.length - 1]]) / 2; }
  })(root);
  const maxD = Math.max(1, ...Object.values(depth)); pos = {};
  for (const n of topo.nodes) if (n.name in x) pos[n.name] = {x: (x[n.name] + 0.5) / leaf, y: depth[n.name] / maxD};
  lanes = []; cur = {}; acc = {};
  topo.links.forEach((l, i) => {
    lanes.push({link: i, dir: 0, src: l.a, dst: l.b, ifn: l.b_if}, {link: i, dir: 1, src: l.b, dst: l.a, ifn: l.a_if});
  });
  lanes.forEach((L, k) => { cur[k] = {}; acc[k] = {}; PROTOS.forEach(p => { cur[k][p] = 0; acc[k][p] = 0; }); });
}

function target(k, p) {
  const L = lanes[k], r = state && state.lanes[L.link] && state.lanes[L.link][L.dir];
  return (r && r[p] && r[p][0]) || 0;
}
function mbit(k, p) {
  const L = lanes[k], r = state && state.lanes[L.link] && state.lanes[L.link][L.dir];
  return (r && r[p] && r[p][1]) || 0;
}

async function poll() {
  try {
    const r = await fetch('/state'); const d = await r.json();
    if (d.error) throw new Error(d.error);
    const key = JSON.stringify(d.topology);
    if (key !== topoKey) { topoKey = key; topo = d.topology; buildLayout(); }
    state = d; setLive(true); tiles();
  } catch (e) { setLive(false, 'Error: ' + e.message); }
}

function tiles() {
  const box = $('tiles');
  if (!box.children.length) {
    for (const p of PROTOS) {
      const t = document.createElement('div'); t.className = 'tile'; t.dataset.p = p;
      t.innerHTML = '<div class="k"><i style="background:' + COL[p] + '"></i>' + LABEL[p] + '</div><div class="v">0</div><div class="s">0 Mbit/s</div>';
      t.onclick = () => { if (hidden.has(p)) hidden.delete(p); else hidden.add(p); t.className = 'tile' + (hidden.has(p) ? ' off' : ''); };
      box.appendChild(t);
    }
  }
  for (const t of box.children) {
    const v = (state.totals && state.totals[t.dataset.p]) || [0, 0];
    t.children[1].textContent = num(v[0]) + ' pkt/s'; t.children[2].textContent = num(v[1]) + ' Mbit/s sent by hosts';
  }
}

const dotsPerSec = pps => pps < 0.2 ? 0 : Math.min(25, 1.5 + 4 * Math.log10(1 + pps));

function geom(W, H) {
  const px = 50, py = 50, m = 30, off = 7;
  const P = n => ({x: px + pos[n].x * (W - 2 * px), y: py + pos[n].y * (H - 2 * py)});
  lanes.forEach(L => {
    if (!(L.src in pos) || !(L.dst in pos)) { L.ok = false; return; }
    const a = P(L.src), b = P(L.dst), dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
    const ux = dx / len, uy = dy / len, nx = -uy * off, ny = ux * off;
    L.x1 = a.x + ux * m + nx; L.y1 = a.y + uy * m + ny; L.x2 = b.x - ux * m + nx; L.y2 = b.y - uy * m + ny;
    L.dx = L.x2 - L.x1; L.dy = L.y2 - L.y1; L.len = Math.max(1, Math.hypot(L.dx, L.dy)); L.ok = true;
  });
  return P;
}

function step(dt) {
  lanes.forEach((L, k) => {
    if (!L.ok) return;
    for (const p of PROTOS) {
      cur[k][p] += (target(k, p) - cur[k][p]) * Math.min(1, dt * 3);
      if (hidden.has(p)) continue;
      acc[k][p] += dotsPerSec(cur[k][p]) * dt;
      while (acc[k][p] >= 1) { acc[k][p] -= 1; if (parts.length < 700) parts.push({l: k, p, s: 0}); }
    }
  });
  const speed = 130;
  for (const q of parts) q.s += speed * dt;
  parts = parts.filter(q => q.s <= lanes[q.l].len && !hidden.has(q.p));
}

function arrow(g, L, color) {
  const ux = L.dx / L.len, uy = L.dy / L.len;
  g.fillStyle = color; g.beginPath(); g.moveTo(L.x2, L.y2);
  g.lineTo(L.x2 - ux * 10 - uy * 5, L.y2 - uy * 10 + ux * 5); g.lineTo(L.x2 - ux * 10 + uy * 5, L.y2 - uy * 10 - ux * 5); g.closePath(); g.fill();
}

function draw(W, H, P) {
  const cv = $('cv'), g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const C = {lane: css('--lane'), text: css('--text'), muted: css('--muted'), surface: css('--surface'), line: css('--line'), sw: css('--sw'), swl: css('--swl'), ho: css('--ho'), hol: css('--hol')};
  g.lineCap = 'round';
  lanes.forEach(L => { if (!L.ok) return; g.strokeStyle = C.lane; g.lineWidth = 3; g.beginPath(); g.moveTo(L.x1, L.y1); g.lineTo(L.x2, L.y2); g.stroke(); arrow(g, L, C.lane); });
  for (const q of parts) {
    const L = lanes[q.l], t = q.s / L.len; g.fillStyle = COL[q.p];
    g.beginPath(); g.arc(L.x1 + L.dx * t, L.y1 + L.dy * t, 3.8, 0, 6.2832); g.fill();
  }
  g.textAlign = 'center'; g.textBaseline = 'middle';
  for (const n of topo.nodes) {
    if (!(n.name in pos)) continue;
    const p = P(n.name), isSw = n.type == 'switch', w = isSw ? 54 : 46, h = isSw ? 34 : 30;
    g.fillStyle = isSw ? C.sw : C.ho; g.strokeStyle = isSw ? C.swl : C.hol; g.lineWidth = 1.5;
    g.beginPath(); g.roundRect ? g.roundRect(p.x - w / 2, p.y - h / 2, w, h, 8) : g.rect(p.x - w / 2, p.y - h / 2, w, h); g.fill(); g.stroke();
    g.fillStyle = C.text; g.font = '600 13px system-ui,sans-serif'; g.fillText(n.name, p.x, p.y);
    if (!isSw && n.ip) { g.fillStyle = C.muted; g.font = '10px system-ui,sans-serif'; g.fillText(n.ip, p.x, p.y + h / 2 + 9); }
  }
  let idle = true; lanes.forEach((L, k) => PROTOS.forEach(p => { if (cur[k][p] > 0.05) idle = false; }));
  if (idle) { g.fillStyle = C.muted; g.font = '13px system-ui,sans-serif'; g.fillText('No traffic yet: try  h1 ping h8  or  pingall  in the Mininet terminal', W / 2, H - 14); }
  if (mouse) tooltip(g, W, C);
}

function tooltip(g, W, C) {
  let best = -1, bd = 12;
  lanes.forEach((L, k) => {
    if (!L.ok) return;
    const t = Math.max(0, Math.min(1, ((mouse.x - L.x1) * L.dx + (mouse.y - L.y1) * L.dy) / (L.len * L.len)));
    const d = Math.hypot(mouse.x - (L.x1 + L.dx * t), mouse.y - (L.y1 + L.dy * t));
    if (d < bd) { bd = d; best = k; }
  });
  if (best < 0) return;
  const L = lanes[best];
  const lines = [L.src + ' -> ' + L.dst].concat(PROTOS.filter(p => target(best, p) > 0).map(p => LABEL[p] + '  ' + num(target(best, p)) + ' pkt/s  ' + num(mbit(best, p)) + ' Mbit/s'));
  if (lines.length == 1) lines.push('no traffic');
  g.font = '12px system-ui,sans-serif'; const bw = Math.max(...lines.map(s => g.measureText(s).width)) + 18, bh = lines.length * 18 + 8;
  let bx = mouse.x + 14; if (bx + bw > W - 4) bx = mouse.x - 14 - bw; const by = Math.max(4, mouse.y - bh - 8);
  g.fillStyle = C.surface; g.strokeStyle = C.line; g.beginPath(); g.rect(bx, by, bw, bh); g.fill(); g.stroke();
  g.textAlign = 'left'; g.textBaseline = 'middle';
  lines.forEach((s, i) => { g.fillStyle = i ? C.text : C.muted; g.fillText(s, bx + 9, by + 4 + i * 18 + 9); });
}

function frame(ts) {
  requestAnimationFrame(frame);
  const dt = Math.min(0.05, (ts - lastTs) / 1000 || 0.016); lastTs = ts;
  if (!topo || !state) return;
  const cv = $('cv'); dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = Math.round(Math.max(380, Math.min(640, W * 0.6)));
  if (!W) return;
  if (cv.height != H * dpr || cv.width != W * dpr) { cv.style.height = H + 'px'; cv.width = W * dpr; cv.height = H * dpr; }
  const P = geom(W, H); step(dt); draw(W, H, P);
}

$('cv').onmousemove = e => { const r = $('cv').getBoundingClientRect(); mouse = {x: e.clientX - r.left, y: e.clientY - r.top}; };
$('cv').onmouseleave = () => { mouse = null; };
poll(); setInterval(poll, 500); requestAnimationFrame(frame);
</script></body></html>"""
SAMPLER = None


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, body, ctype="application/json"):
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # browser closed the connection (reload, closed tab)

    def do_GET(self):
        if self.path == "/state":
            res = SAMPLER.state()
            self.reply(500 if "error" in res else 200, json.dumps(res).encode())
        elif self.path in ("/", "/index.html"):
            self.reply(200, PAGE.encode(), "text/html; charset=utf-8")
        else:
            self.reply(404, b"not found", "text/plain")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--interval", type=float, default=0.5, help="seconds between samples (raise it to save CPU)")
    ap.add_argument("--topology", default=os.path.join(HERE, "topology.json"))
    a = ap.parse_args()
    SAMPLER = Sampler(a.topology, a.interval)
    SAMPLER.start()
    print("Open http://%s:%d" % (a.bind, a.port))
    ThreadingHTTPServer((a.bind, a.port), Handler).serve_forever()
