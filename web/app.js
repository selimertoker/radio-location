/* radio-location GUI
   World coordinates: metres, x right, y up (north). Bearings: 0 = north, clockwise. */
"use strict";

const PALETTE = ["#ff7a59", "#4ecdc4", "#c792ea", "#ffd166", "#7bd389", "#f78fb3", "#6ec1ff"];
const S = {
  layout: null, live: null, mode: "", status: "",
  client: Math.random().toString(36).slice(2),
  view: { scale: 60, ox: 0, oy: 0 },           // px per metre, screen pos of world origin
  hover: null, selected: null, drag: null, pan: null, dirty: true, lastLayoutSend: 0,
};
const $ = (id) => document.getElementById(id);
const canvas = $("canvas"), ctx = canvas.getContext("2d");

// ---------------------------------------------------------------- helpers
const toScreen = (x, y) => [S.view.ox + x * S.view.scale, S.view.oy - y * S.view.scale];
const toWorld = (sx, sy) => [(sx - S.view.ox) / S.view.scale, (S.view.oy - sy) / S.view.scale];
const bearing = (dx, dy) => ((Math.atan2(dx, dy) * 180 / Math.PI) + 360) % 360;
const compass = (b) => ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(((b % 360) + 360) % 360 / 45) % 8];
const fmt = (v, d = 1) => (v === undefined || v === null || Number.isNaN(v)) ? "–" : Number(v).toFixed(d);
const signed = (v, d = 1) => (v >= 0 ? "+" : "") + fmt(v, d);
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const objects = () => S.layout ? S.layout.objects : [];
const txColor = (o) => {
  const txs = objects().filter((q) => q.type === "transmitter");
  return PALETTE[Math.max(0, txs.indexOf(o)) % PALETTE.length];
};
function requestDraw() { S.dirty = true; }

// ---------------------------------------------------------------- server I/O
async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const data = await r.json();
  if (!r.ok || data.ok === false) throw new Error(data.error || r.statusText);
  return data;
}
let saveTimer = null;
function saveLayout(now = false) {
  clearTimeout(saveTimer);
  const send = () => api("/api/layout", { layout: S.layout, client: S.client })
    .catch((e) => console.error("save failed", e));
  if (now) send(); else saveTimer = setTimeout(send, 350);
}

function connect() {
  const es = new EventSource("/events");
  es.addEventListener("state", (ev) => {
    S.live = JSON.parse(ev.data);
    updateLive();
    requestDraw();
  });
  es.addEventListener("layout", (ev) => {
    const d = JSON.parse(ev.data);
    if (d.origin === S.client) return;
    if (S.drag) return;                                   // ours wins while dragging
    S.layout = d.layout;
    renderPanel();
    requestDraw();
  });
  es.onerror = () => setStatus("bad", "disconnected – is locator.py running?");
}

// ---------------------------------------------------------------- view
function resize() {
  const r = canvas.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(r.width * dpr);
  canvas.height = Math.round(r.height * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  requestDraw();
}
function fitView() {
  if (!S.layout) return;
  const r = canvas.getBoundingClientRect(), { width: w, height: h } = S.layout.room;
  const m = 50;
  S.view.scale = Math.max(5, Math.min((r.width - 2 * m) / w, (r.height - 2 * m) / h));
  S.view.ox = (r.width - w * S.view.scale) / 2;
  S.view.oy = (r.height + h * S.view.scale) / 2;
  requestDraw();
}

// ---------------------------------------------------------------- drawing
function draw() {
  const r = canvas.getBoundingClientRect(), W = r.width, H = r.height;
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = "#13161b";
  ctx.fillRect(0, 0, W, H);
  if (!S.layout) return;
  drawGrid(W, H);
  drawAlternatives();
  drawTraces();
  drawHoverLines();
  for (const o of objects()) if (o.type === "marker") drawMarker(o);
  for (const o of objects()) if (o.type === "transmitter") drawTransmitter(o);
  for (const o of objects()) if (o.type === "laptop") drawLaptop(o);
  drawDemoTruth();
  drawYou();
  drawNorth(W);
  drawScaleBar();
}

function drawGrid(W, H) {
  const { width: rw, height: rh } = S.layout.room, sc = S.view.scale;
  const [x0, y1] = toWorld(0, 0), [x1, y0] = toWorld(W, H);
  const minor = sc >= 70 ? 0.25 : sc >= 35 ? 0.5 : 1, major = sc >= 18 ? 1 : 5;
  const [rx0, ry0] = toScreen(0, rh), [rx1, ry1] = toScreen(rw, 0);
  ctx.fillStyle = "#1b1f26";
  ctx.fillRect(rx0, ry0, rx1 - rx0, ry1 - ry0);
  const line = (step, color) => {
    ctx.strokeStyle = color;
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let x = Math.ceil(x0 / step) * step; x <= x1; x += step) {
      const [sx] = toScreen(x, 0);
      ctx.moveTo(Math.round(sx) + .5, 0); ctx.lineTo(Math.round(sx) + .5, H);
    }
    for (let y = Math.ceil(y0 / step) * step; y <= y1; y += step) {
      const [, sy] = toScreen(0, y);
      ctx.moveTo(0, Math.round(sy) + .5); ctx.lineTo(W, Math.round(sy) + .5);
    }
    ctx.stroke();
  };
  line(minor, "#1e232b");
  line(major, "#29303b");
  ctx.strokeStyle = "#5c6776";
  ctx.lineWidth = 2;
  ctx.strokeRect(rx0, ry0, rx1 - rx0, ry1 - ry0);
  ctx.fillStyle = "#6b7684";
  ctx.font = "11px system-ui";
  ctx.textAlign = "center"; ctx.textBaseline = "top";
  for (let x = 0; x <= rw + 1e-9; x += major) { const [sx, sy] = toScreen(x, 0); ctx.fillText(`${+x.toFixed(2)} m`, sx, sy + 5); }
  ctx.textAlign = "right"; ctx.textBaseline = "middle";
  for (let y = major; y <= rh + 1e-9; y += major) { const [sx, sy] = toScreen(0, y); ctx.fillText(`${+y.toFixed(2)}`, sx - 6, sy); }
}

function drawNorth(W) {
  const x = W - 34, y = 40;
  ctx.save();
  ctx.translate(x, y);
  ctx.fillStyle = "#ef5b5b";
  ctx.beginPath(); ctx.moveTo(0, -20); ctx.lineTo(7, 4); ctx.lineTo(0, -1); ctx.lineTo(-7, 4); ctx.closePath(); ctx.fill();
  ctx.fillStyle = "#dde3ea"; ctx.font = "bold 12px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "top";
  ctx.fillText("N", 0, 7);
  ctx.restore();
}

function drawScaleBar() {
  const sc = S.view.scale, len = [0.25, 0.5, 1, 2, 5, 10].find((l) => l * sc >= 60) || 10;
  const x = 14, y = 26;
  ctx.strokeStyle = "#8a94a3"; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + len * sc, y);
  ctx.moveTo(x, y - 4); ctx.lineTo(x, y + 4); ctx.moveTo(x + len * sc, y - 4); ctx.lineTo(x + len * sc, y + 4); ctx.stroke();
  ctx.fillStyle = "#8a94a3"; ctx.font = "11px system-ui"; ctx.textAlign = "left"; ctx.textBaseline = "bottom";
  ctx.fillText(`${len} m`, x, y - 5);
}

function label(text, sx, sy, color = "#dde3ea", sub = null) {
  ctx.font = "12px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "top";
  const w = ctx.measureText(text).width;
  ctx.fillStyle = "rgba(19,22,27,.75)";
  ctx.fillRect(sx - w / 2 - 3, sy - 1, w + 6, sub ? 30 : 16);
  ctx.fillStyle = color; ctx.fillText(text, sx, sy);
  if (sub) { ctx.font = "11px system-ui"; ctx.fillStyle = "#8a94a3"; ctx.fillText(sub, sx, sy + 14); }
}

function ring(o, sx, sy, r) {
  if (S.selected === o.id || (S.hover && S.hover.id === o.id)) {
    ctx.strokeStyle = S.selected === o.id ? "#4ea1ff" : "rgba(78,161,255,.5)";
    ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(sx, sy, r + 5, 0, 2 * Math.PI); ctx.stroke();
  }
}

function drawMarker(o) {
  const [sx, sy] = toScreen(o.x, o.y);
  ring(o, sx, sy, 8);
  ctx.fillStyle = "#9aa5b4"; ctx.strokeStyle = "#13161b"; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.rect(sx - 6, sy - 6, 12, 12); ctx.fill(); ctx.stroke();
  label(o.name, sx, sy + 11, "#c3cbd6");
}

function liveRow(o) { return S.live && S.live.targets ? S.live.targets.find((t) => t.id === o.id) : null; }

function drawTransmitter(o) {
  const [sx, sy] = toScreen(o.x, o.y), c = txColor(o), row = liveRow(o), on = row && row.present;
  ring(o, sx, sy, 11);
  ctx.globalAlpha = on ? 1 : 0.45;
  ctx.fillStyle = c; ctx.strokeStyle = "#13161b"; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.arc(sx, sy, 10, 0, 2 * Math.PI); ctx.fill(); ctx.stroke();
  ctx.strokeStyle = "#13161b"; ctx.lineWidth = 1.8;                        // antenna glyph
  ctx.beginPath(); ctx.moveTo(sx, sy + 5); ctx.lineTo(sx, sy - 5);
  ctx.moveTo(sx - 4, sy - 5); ctx.lineTo(sx, sy - 1); ctx.lineTo(sx + 4, sy - 5); ctx.stroke();
  ctx.globalAlpha = 1;
  const sub = `${fmt(o.freq_mhz, 3)} MHz` + (on ? ` · ${fmt(row.level_db, 0)} dB` : " · not seen");
  label(o.name, sx, sy + 13, c, sub);
}

function drawLaptop(o) {
  const [sx, sy] = toScreen(o.x, o.y);
  ring(o, sx, sy, 12);
  ctx.fillStyle = "#e8edf3"; ctx.strokeStyle = "#13161b"; ctx.lineWidth = 2;
  ctx.beginPath(); ctx.roundRect(sx - 11, sy - 8, 22, 14, 2); ctx.fill(); ctx.stroke();
  ctx.fillStyle = "#4ea1ff"; ctx.fillRect(sx - 8, sy - 5, 16, 8);
  ctx.fillStyle = "#e8edf3"; ctx.fillRect(sx - 14, sy + 6, 28, 3);
  ctx.strokeStyle = "#ef5b5b"; ctx.lineWidth = 2;                         // "face north here"
  ctx.beginPath(); ctx.moveTo(sx, sy - 12); ctx.lineTo(sx, sy - 22);
  ctx.moveTo(sx - 4, sy - 18); ctx.lineTo(sx, sy - 22); ctx.lineTo(sx + 4, sy - 18); ctx.stroke();
  label(o.name, sx, sy + 13, "#e8edf3", "calibration spot");
}

function drawTraces() {
  if (!S.live || !S.live.traces) return;
  const span = S.layout.settings.trace_seconds;
  for (const t of [...S.live.traces].sort((a, b) => b.age - a.age)) {
    const a = Math.max(0, 1 - t.age / span), [sx, sy] = toScreen(t.x, t.y);
    ctx.globalAlpha = 0.08 + 0.55 * a * a;
    ctx.fillStyle = "#4ea1ff";
    ctx.beginPath(); ctx.arc(sx, sy, 3, 0, 2 * Math.PI); ctx.fill();
    const hr = t.heading * Math.PI / 180;
    ctx.strokeStyle = "#4ea1ff"; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(sx + 11 * Math.sin(hr), sy - 11 * Math.cos(hr)); ctx.stroke();
  }
  ctx.globalAlpha = 1;
}

function drawAlternatives() {
  // Other poses that fit the phases as well as the chosen one: faint grey
  // dots that fade like the traces, rings + heading for the latest estimate.
  if (!S.live || !S.live.traces || !S.live.traces.length) return;
  const span = Math.max(1, S.layout.settings.average_seconds * 2);
  ctx.save();
  ctx.fillStyle = "#9aa5b4"; ctx.strokeStyle = "#9aa5b4";
  for (const t of S.live.traces) {
    if (t.age > span || !t.alts) continue;
    const a = 1 - t.age / span;
    for (const p of t.alts) {
      const [sx, sy] = toScreen(p.x, p.y);
      ctx.globalAlpha = 0.05 + 0.25 * a * a;
      ctx.beginPath(); ctx.arc(sx, sy, 2.5, 0, 2 * Math.PI); ctx.fill();
    }
  }
  const latest = S.live.traces.reduce((m, t) => (t.age < m.age ? t : m), S.live.traces[0]);
  ctx.globalAlpha = 0.45; ctx.lineWidth = 1.5; ctx.setLineDash([4, 3]);
  for (const p of latest.alts || []) {
    const [sx, sy] = toScreen(p.x, p.y), hr = p.heading * Math.PI / 180;
    ctx.beginPath(); ctx.arc(sx, sy, 13, 0, 2 * Math.PI); ctx.stroke();
    ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(sx + 20 * Math.sin(hr), sy - 20 * Math.cos(hr)); ctx.stroke();
  }
  ctx.setLineDash([]);
  ctx.globalAlpha = 0.6; ctx.font = "10px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "top";
  for (const p of latest.alts || []) {
    const [sx, sy] = toScreen(p.x, p.y);
    ctx.fillText("also fits", sx, sy + 15);
  }
  ctx.restore();
}

function drawYou() {
  const a = S.live && S.live.average;
  if (!a) return;
  const [sx, sy] = toScreen(a.x, a.y), R = 26, hr = a.heading * Math.PI / 180;
  ctx.save();
  ctx.fillStyle = "rgba(78,161,255,.13)";
  ctx.beginPath(); ctx.arc(sx, sy, R, 0, 2 * Math.PI); ctx.fill();
  ctx.strokeStyle = "#4ea1ff"; ctx.lineWidth = 2.5;
  ctx.beginPath(); ctx.arc(sx, sy, R, 0, 2 * Math.PI); ctx.stroke();
  // compass card: ticks every 30 deg, letters at N/E/S/W (north = up on the map)
  for (let d = 0; d < 360; d += 30) {
    const r = d * Math.PI / 180, l = d % 90 === 0 ? 7 : 4;
    ctx.strokeStyle = "#4ea1ff"; ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(sx + (R - l) * Math.sin(r), sy - (R - l) * Math.cos(r));
    ctx.lineTo(sx + R * Math.sin(r), sy - R * Math.cos(r)); ctx.stroke();
  }
  ctx.font = "bold 10px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
  [["N", 0, "#ef5b5b"], ["E", 90, "#9fc9ff"], ["S", 180, "#9fc9ff"], ["W", 270, "#9fc9ff"]].forEach(([t, d, c]) => {
    const r = d * Math.PI / 180; ctx.fillStyle = c;
    ctx.fillText(t, sx + (R + 9) * Math.sin(r), sy - (R + 9) * Math.cos(r));
  });
  // heading needle
  ctx.fillStyle = "#ffffff"; ctx.strokeStyle = "#13161b"; ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(sx + (R + 16) * Math.sin(hr), sy - (R + 16) * Math.cos(hr));
  ctx.lineTo(sx + 6 * Math.sin(hr + Math.PI / 2), sy - 6 * Math.cos(hr + Math.PI / 2));
  ctx.lineTo(sx - 8 * Math.sin(hr), sy + 8 * Math.cos(hr));
  ctx.lineTo(sx + 6 * Math.sin(hr - Math.PI / 2), sy - 6 * Math.cos(hr - Math.PI / 2));
  ctx.closePath(); ctx.fill(); ctx.stroke();
  ctx.fillStyle = "#4ea1ff"; ctx.beginPath(); ctx.arc(sx, sy, 3.5, 0, 2 * Math.PI); ctx.fill();
  ctx.restore();
  label(`you · ${fmt(a.heading, 0)}° ${compass(a.heading)}`, sx, sy + R + 18, "#9fc9ff");
}

function drawDemoTruth() {
  const d = S.live && S.live.demo && S.live.demo.truth;
  if (!d) return;
  const [sx, sy] = toScreen(d.x, d.y);
  ctx.setLineDash([3, 3]); ctx.strokeStyle = "#7bd389"; ctx.lineWidth = 1.5;
  ctx.beginPath(); ctx.arc(sx, sy, 14, 0, 2 * Math.PI); ctx.stroke(); ctx.setLineDash([]);
  const hr = d.heading * Math.PI / 180;
  ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(sx + 20 * Math.sin(hr), sy - 20 * Math.cos(hr)); ctx.stroke();
  ctx.fillStyle = "#7bd389"; ctx.font = "10px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "bottom";
  ctx.fillText("true (demo)", sx, sy - 16);
}

function hoverPoint() {
  if (S.drag) return objects().find((o) => o.id === S.drag.id) || null;
  if (!S.hover) return null;
  if (S.hover.id === "__you") { const a = S.live && S.live.average; return a ? { id: "__you", name: "you (estimated)", x: a.x, y: a.y } : null; }
  return objects().find((o) => o.id === S.hover.id) || null;
}

function drawHoverLines() {
  const h = hoverPoint();
  if (!h) return;
  ctx.save();
  ctx.setLineDash([5, 5]); ctx.lineWidth = 1; ctx.strokeStyle = "rgba(221,227,234,.35)";
  for (const o of objects()) {
    if (o.id === h.id) continue;
    const [ax, ay] = toScreen(h.x, h.y), [bx, by] = toScreen(o.x, o.y);
    ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke();
    const d = Math.hypot(o.x - h.x, o.y - h.y);
    ctx.font = "11px system-ui"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    const t = `${fmt(d, 2)} m`, w = ctx.measureText(t).width, mx = (ax + bx) / 2, my = (ay + by) / 2;
    ctx.fillStyle = "rgba(19,22,27,.8)"; ctx.fillRect(mx - w / 2 - 3, my - 8, w + 6, 16);
    ctx.fillStyle = "#c3cbd6"; ctx.fillText(t, mx, my);
  }
  ctx.restore();
}

function frame() {
  if (S.dirty) { S.dirty = false; draw(); }
  requestAnimationFrame(frame);
}

// ---------------------------------------------------------------- tooltip
function showTooltip(mx, my) {
  const tip = $("tooltip"), h = hoverPoint();
  if (!h) { tip.classList.add("hidden"); return; }
  const rows = [];
  const others = objects().filter((o) => o.id !== h.id);
  if (h.id !== "__you" && S.live && S.live.average) {
    const a = S.live.average; others.push({ id: "__you", name: "you (estimated)", x: a.x, y: a.y });
  }
  for (const o of others) {
    const dx = o.x - h.x, dy = o.y - h.y;
    rows.push(`<tr><td>${esc(o.name)}</td><td class="num">${fmt(Math.hypot(dx, dy), 2)} m</td>` +
      `<td class="num">${fmt(bearing(dx, dy), 0)}° ${compass(bearing(dx, dy))}</td></tr>`);
  }
  let extra = "";
  const o = objects().find((q) => q.id === h.id);
  if (o && o.type === "transmitter") {
    const row = liveRow(o);
    extra = `<div class="small">${fmt(o.freq_mhz, 3)} MHz · ` +
      (row && row.present ? `Δφ ${signed(row.dphi_deg)}° ± ${fmt(row.std_deg)} · ${fmt(row.level_db, 0)} dB` : "not seen") + "</div>";
  }
  tip.innerHTML = `<h3>${esc(h.name)}</h3><div class="small">x ${fmt(h.x, 2)} m · y ${fmt(h.y, 2)} m</div>${extra}` +
    (rows.length ? `<table>${rows.join("")}</table><div class="small">distance · bearing from ${esc(h.name)}</div>` : "") +
    (S.drag ? `<div class="small">snaps to 5 cm · hold Alt for free placement</div>` : "");
  tip.classList.remove("hidden");
  const r = $("map").getBoundingClientRect(), tw = tip.offsetWidth, th = tip.offsetHeight;
  tip.style.left = `${Math.min(mx + 16, r.width - tw - 6)}px`;
  tip.style.top = `${Math.min(my + 16, r.height - th - 6)}px`;
}

// ---------------------------------------------------------------- interaction
function hitTest(sx, sy) {
  const order = ["laptop", "transmitter", "marker"];
  for (const type of order) {
    for (const o of [...objects()].reverse()) {
      if (o.type !== type) continue;
      const [ox, oy] = toScreen(o.x, o.y);
      if (Math.hypot(ox - sx, oy - sy) <= 14) return { id: o.id };
    }
  }
  const a = S.live && S.live.average;
  if (a) { const [ox, oy] = toScreen(a.x, a.y); if (Math.hypot(ox - sx, oy - sy) <= 26) return { id: "__you" }; }
  return null;
}
const evPos = (e) => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };

canvas.addEventListener("mousedown", (e) => {
  const [sx, sy] = evPos(e), hit = hitTest(sx, sy);
  if (hit && hit.id !== "__you" && e.button === 0) {
    const o = objects().find((q) => q.id === hit.id), [wx, wy] = toWorld(sx, sy);
    S.drag = { id: o.id, dx: o.x - wx, dy: o.y - wy, moved: false };
    S.selected = o.id;
    canvas.style.cursor = "grabbing";
  } else {
    S.pan = { sx, sy, ox: S.view.ox, oy: S.view.oy };
    S.selected = null;
    canvas.style.cursor = "move";
  }
  renderPanelSelection();
  requestDraw();
});
window.addEventListener("mousemove", (e) => {
  const [sx, sy] = evPos(e);
  if (S.drag) {
    const o = objects().find((q) => q.id === S.drag.id), [wx, wy] = toWorld(sx, sy);
    const snap = e.altKey ? 0.001 : 0.05;
    o.x = Math.round((wx + S.drag.dx) / snap) * snap;
    o.y = Math.round((wy + S.drag.dy) / snap) * snap;
    S.drag.moved = true;
    showTooltip(sx, sy);
    requestDraw();
    return;
  }
  if (S.pan) {
    S.view.ox = S.pan.ox + sx - S.pan.sx; S.view.oy = S.pan.oy + sy - S.pan.sy;
    requestDraw();
    return;
  }
  if (e.target !== canvas) return;
  const hit = hitTest(sx, sy);
  if ((hit && hit.id) !== (S.hover && S.hover.id)) { S.hover = hit; requestDraw(); }
  canvas.style.cursor = hit ? (hit.id === "__you" ? "help" : "grab") : "default";
  showTooltip(sx, sy);
});
window.addEventListener("mouseup", () => {
  if (S.drag && S.drag.moved) { saveLayout(true); renderPanel(); }
  S.drag = null; S.pan = null;
  canvas.style.cursor = "default";
  $("tooltip").classList.add("hidden");
});
canvas.addEventListener("mouseleave", () => { if (!S.drag) { S.hover = null; $("tooltip").classList.add("hidden"); requestDraw(); } });
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const [sx, sy] = evPos(e), [wx, wy] = toWorld(sx, sy);
  S.view.scale = Math.min(800, Math.max(5, S.view.scale * Math.exp(-e.deltaY * 0.0015)));
  S.view.ox = sx - wx * S.view.scale; S.view.oy = sy + wy * S.view.scale;
  requestDraw();
}, { passive: false });
canvas.addEventListener("dblclick", (e) => {
  const [sx, sy] = evPos(e), hit = hitTest(sx, sy);
  if (hit && hit.id !== "__you") startRename(hit.id);
});
window.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT") return;
  if ((e.key === "Delete" || e.key === "Backspace") && S.selected) deleteObject(S.selected);
  if (e.key === "f" || e.key === "F") fitView();
});

function startRename(id) {
  const o = objects().find((q) => q.id === id), inp = $("rename");
  const [sx, sy] = toScreen(o.x, o.y);
  inp.value = o.name;
  inp.style.left = `${sx - 85}px`; inp.style.top = `${sy + 12}px`;
  inp.classList.remove("hidden");
  inp.focus(); inp.select();
  const done = (commit) => {
    inp.onkeydown = inp.onblur = null;
    inp.classList.add("hidden");
    if (commit && inp.value.trim()) { o.name = inp.value.trim(); saveLayout(true); renderPanel(); requestDraw(); }
  };
  inp.onkeydown = (e) => { if (e.key === "Enter") done(true); if (e.key === "Escape") done(false); };
  inp.onblur = () => done(true);
}

function deleteObject(id) {
  const o = objects().find((q) => q.id === id);
  if (!o || o.type === "laptop") return;
  if (!confirm(`Delete "${o.name}"?`)) return;
  S.layout.objects = objects().filter((q) => q.id !== id);
  S.selected = null; S.hover = null;
  saveLayout(true); renderPanel(); requestDraw();
}

function addObject(type) {
  const r = canvas.getBoundingClientRect(), [cx, cy] = toWorld(r.width / 2, r.height / 2);
  const n = objects().filter((o) => o.type === type).length + 1;
  const o = { id: `${type}-${Date.now().toString(36)}`, type, name: `${type} ${n}`,
    x: +cx.toFixed(2), y: +cy.toFixed(2) };
  if (type === "transmitter") {
    const used = new Set(objects().filter((q) => q.type === "transmitter").map((q) => q.freq_mhz.toFixed(3)));
    const plan = [869.730, 869.780, 869.920, 869.970];
    o.freq_mhz = plan.find((f) => !used.has(f.toFixed(3))) || 869.700;
  }
  S.layout.objects.push(o);
  S.selected = o.id;
  saveLayout(true); renderPanel(); requestDraw();
}

// ---------------------------------------------------------------- panel
function setStatus(cls, text) {
  const el = $("status");
  el.className = `status ${cls}`;
  $("status-text").textContent = text;
}

function input(type, value, onchange, attrs = {}) {
  const el = document.createElement("input");
  el.type = type; el.value = value;
  Object.assign(el, attrs);
  el.addEventListener(type === "checkbox" ? "change" : "input", () => onchange(el));
  if (type === "checkbox") el.checked = !!value;
  return el;
}

function renderPanel() {
  if (!S.layout) return;
  // transmitters
  const list = $("tx-list");
  list.innerHTML = "";
  for (const o of objects().filter((q) => q.type === "transmitter")) {
    const box = document.createElement("div");
    box.className = "tx"; box.id = `tx-${o.id}`;
    const head = document.createElement("div"); head.className = "head";
    const sw = document.createElement("span"); sw.className = "sw"; sw.style.background = txColor(o);
    const name = input("text", o.name, (el) => { o.name = el.value; saveLayout(); requestDraw(); }, { className: "name" });
    const freq = input("number", o.freq_mhz, (el) => { const v = parseFloat(el.value); if (v > 0) { o.freq_mhz = v; saveLayout(); requestDraw(); } },
      { className: "freq", step: "0.001", title: "nominal frequency, MHz" });
    const del = document.createElement("button"); del.className = "small"; del.textContent = "✕"; del.title = "delete";
    del.onclick = () => deleteObject(o.id);
    head.append(sw, name, freq, document.createTextNode("MHz"), del);
    const vals = document.createElement("div"); vals.className = "vals"; vals.id = `vals-${o.id}`;
    box.append(head, vals);
    box.addEventListener("mouseenter", () => { S.hover = { id: o.id }; requestDraw(); });
    box.addEventListener("mouseleave", () => { S.hover = null; requestDraw(); });
    list.append(box);
  }
  // markers + me
  const ml = $("marker-list");
  ml.innerHTML = "";
  for (const o of objects().filter((q) => q.type !== "transmitter")) {
    const row = document.createElement("div"); row.className = "row";
    const name = input("text", o.name, (el) => { o.name = el.value; saveLayout(); requestDraw(); }, { className: "name" });
    const pos = document.createElement("span"); pos.className = "small";
    pos.textContent = `${o.type === "laptop" ? "me · " : ""}${fmt(o.x, 2)}, ${fmt(o.y, 2)} m`;
    row.append(name, pos);
    if (o.type !== "laptop") {
      const del = document.createElement("button"); del.className = "small"; del.textContent = "✕";
      del.onclick = () => deleteObject(o.id); row.append(del);
    }
    row.addEventListener("mouseenter", () => { S.hover = { id: o.id }; requestDraw(); });
    row.addEventListener("mouseleave", () => { S.hover = null; requestDraw(); });
    ml.append(row);
  }
  renderSettings();
  renderCalibration();
  renderPanelSelection();
  updateLive();
}

function renderPanelSelection() {
  document.querySelectorAll(".tx").forEach((el) => {
    el.style.borderColor = el.id === `tx-${S.selected}` ? "var(--accent)" : "";
  });
}

function renderSettings() {
  const st = S.layout.settings, room = S.layout.room, box = $("settings");
  box.innerHTML = "";
  const add = (text, el) => { const l = document.createElement("label"); l.textContent = text; box.append(l, el); };
  const num = (obj, key, opts = {}) => input("number", obj[key], (el) => {
    const v = parseFloat(el.value);
    if (!Number.isNaN(v) && (opts.min === undefined || v >= opts.min)) { obj[key] = v; saveLayout(); requestDraw(); }
  }, { step: opts.step || "0.1", min: opts.min ?? "" });
  add("Room width (m)", num(room, "width", { min: 0.5 }));
  add("Room height (m)", num(room, "height", { min: 0.5 }));
  add("Antenna spacing (cm)", num(st, "antenna_spacing_cm", { min: 1, step: "0.5" }));
  add("Sync frequency (MHz)", num(st, "sync_mhz", { step: "0.001" }));
  add("Average phases over (s)", num(st, "average_seconds", { min: 0.3, step: "0.5" }));
  add("Trace length (s)", num(st, "trace_seconds", { min: 1, step: "1" }));
  add("Power weight σ (dB, 0 = off)", num(st, "level_sigma_db", { min: 0, step: "1" }));
  add("Phase trust σ (°)", num(st, "phase_sigma_deg", { min: 3, step: "5" }));
  add("Heading locked", input("checkbox", st.heading_locked, (el) => { st.heading_locked = el.checked; saveLayout(); }));
  add("Locked heading (°)", num(st, "locked_heading_deg", { step: "5" }));
}

function renderCalibration() {
  const c = S.layout.calibration, el = $("cal");
  if (!c || !c.valid) {
    el.innerHTML = `<span class="badge warn">not calibrated</span> Positions use default values until you calibrate.`;
    return;
  }
  const names = Object.fromEntries(objects().map((o) => [o.id, o.name]));
  const res = Object.entries(c.residuals_deg || {}).map(([k, v]) => `${esc(names[k] || k)} ${signed(v)}°`).join(", ");
  el.innerHTML = `<span class="badge">calibrated ${esc(c.time || "")}</span><br>` +
    `Phase offset ${signed(c.phase_offset_deg)}° · antenna mount ${signed(c.mount_deg)}° · ` +
    `dongle 0 antenna on the ${c.a_left ? "left" : "right"}<br>Fit residuals: ${res || "–"}`;
}

function confBadge(c) {
  if (c === undefined || c === null) return "–";
  const cls = c >= 0.6 ? "" : c >= 0.25 ? "warn" : "bad";
  return `<span class="badge ${cls}" title="How steady the phase is and how well it agrees with the position">${fmt(100 * c, 0)}%</span>`;
}

function updateLive() {
  const L = S.live;
  if (!L || !S.layout) return;
  // status
  const mode = { live: "live", files: "replaying files", demo: "demo", simulate: "IQ simulation" }[L.mode] || L.mode;
  if (!L.sync_ok) setStatus("warn", `${mode} · ${L.status || "no sync"}`);
  else setStatus(L.clipping ? "warn" : "ok", `${mode} · sync ${fmt(L.sync.freq / 1e6, 4)} MHz ${fmt(L.sync.level_db, 0)} dB` +
    (L.clipping ? " · CLIPPING – lower the gain" : ""));
  $("demo-walk").classList.toggle("hidden", L.mode !== "demo");
  if (L.demo) $("chk-walk").checked = L.demo.walking;

  // pose
  const a = L.average, e = L.estimate, pose = $("pose"), note = $("pose-note");
  if (a) {
    pose.innerHTML =
      `<span class="k">heading</span><span class="big">${fmt(a.heading, 0)}° ${compass(a.heading)}</span>` +
      `<span class="k">position</span><span class="big">${fmt(a.x, 2)}, ${fmt(a.y, 2)} m</span>` +
      `<span class="k">instant</span><span>${e ? `${fmt(e.x, 2)}, ${fmt(e.y, 2)} m · ${fmt(e.heading, 0)}° · fit ${fmt(a.rms_deg)}° rms` : "–"}</span>` +
      `<span class="k">confidence</span><span>${confBadge(a.confidence)} phases averaged over ${fmt(S.layout.settings.average_seconds, 1)} s</span>`;
  } else {
    pose.innerHTML = `<span class="k">position</span><span>waiting for ≥ 2 transmitters…</span>`;
  }
  const notes = [];
  if (!L.calibrated) notes.push("Not calibrated yet – the position will be off until you calibrate.");
  if (a && a.alternatives > 1)
    notes.push(`${a.alternatives} different positions fit the phases (the others are drawn faintly as "also fits"); showing the one closest to your previous position. ` +
      `If it is wrong, drag <b>me</b> to roughly where you are to restart from there.`);
  if (a && L.calibrated && a.rms_deg > 35)
    notes.push(`The phases do not match any position well (${fmt(a.rms_deg, 0)}° rms) – probably reflections or a misplaced transmitter. Do not trust this position.`);
  if (S.layout.settings.heading_locked) notes.push(`Heading locked to ${fmt(S.layout.settings.locked_heading_deg, 0)}° – solving for position only.`);
  note.innerHTML = notes.join("<br>");
  note.className = `note ${notes.length ? "warn" : ""}`;

  // transmitters
  for (const t of L.targets || []) {
    const el = $(`vals-${t.id}`), box = $(`tx-${t.id}`);
    if (!el) continue;
    box.classList.toggle("off", !t.present);
    if (!t.present) { el.innerHTML = `<div><span>status</span>not seen${t.of ? ` (${t.seen}/${t.of})` : ""}</div><div><span>slot</span>sync${signed(t.slot_khz, 0)} kHz</div>`; continue; }
    const rel = t.rel_clipped ? "out of range" : `${signed(t.rel_front, 0)}° / ${signed(t.rel_back, 0)}°`;
    el.innerHTML =
      `<div><span>phase Δφ</span>${signed(t.dphi_deg)}° ± ${fmt(t.std_deg)}</div>` +
      `<div><span>angle (front / back)</span>${rel}</div>` +
      `<div><span>power</span>${fmt(t.level_db, 1)} dB</div>` +
      `<div><span>frequency</span>${fmt(t.freq / 1e6, 4)} MHz</div>` +
      `<div><span>slot</span>sync${signed(t.slot_khz, 0)} kHz</div>` +
      `<div><span>fit residual</span>${t.residual_deg === undefined ? "–" : signed(t.residual_deg) + "°"}</div>` +
      `<div><span>confidence</span>${confBadge(t.confidence)}</div>` +
      (t.ghost ? `<div><span>warning</span><span class="badge bad">intermod?</span></div>` : "");
  }
  const s = L.sync;
  $("sync").innerHTML = s ? `Sync ${fmt(s.freq / 1e6, 4)} MHz · ${fmt(s.level_db, 0)} dB · dongle offset ${signed(s.lo_offset_hz, 0)} Hz · ` +
    `timing ${signed(s.delay_samples, 2)} samples` : "Sync not found.";
}

// ---------------------------------------------------------------- buttons
$("btn-marker").onclick = () => addObject("marker");
$("btn-tx").onclick = () => addObject("transmitter");
$("btn-fit").onclick = fitView;
$("btn-clear").onclick = () => api("/api/clear", {}).catch((e) => alert(e.message));
$("chk-walk").onchange = (e) => api("/api/demo", { walking: e.target.checked }).catch((err) => alert(err.message));
$("btn-cal").onclick = async () => {
  const me = objects().find((o) => o.type === "laptop");
  if (!confirm(`Calibrate now?\n\nYou should be standing at "${me.name}" (${fmt(me.x, 2)}, ${fmt(me.y, 2)} m) ` +
    `facing north (up on the map), and have stood still for at least 6 seconds.`)) return;
  try {
    const r = await api("/api/calibrate", {});
    const c = r.calibration;
    const res = Object.entries(c.residuals_deg).map(([k, v]) => `  ${c.names[k] || k}: ${signed(v)}°`).join("\n");
    alert(`Calibrated from ${c.n_tx} transmitters (${c.n_reports} reports).\n\nPhase offset ${signed(c.phase_offset_deg)}°\n` +
      `Antenna mount ${signed(c.mount_deg)}°\nDongle 0 antenna on the ${c.a_left ? "left" : "right"}\n\nFit residuals:\n${res}`);
  } catch (e) { alert(`Calibration failed: ${e.message}`); }
};

// ---------------------------------------------------------------- start
new ResizeObserver(resize).observe(canvas);
(async function init() {
  try {
    const st = await api("/api/state");
    S.layout = st.layout; S.live = st.live; S.mode = st.mode; S.status = st.status;
    resize(); fitView(); renderPanel();
  } catch (e) { setStatus("bad", `cannot reach server: ${e.message}`); }
  connect();
  requestAnimationFrame(frame);
})();
