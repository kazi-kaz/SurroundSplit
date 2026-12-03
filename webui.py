"""The phone remote page served by SurroundSplit (one self-contained HTML file)."""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#14161a">
<title>SurroundSplit Remote</title>
<style>
  :root { --bg:#14161a; --card:#1e2127; --line:#2c3038; --text:#e9ebef; --dim:#9aa1ad; --acc:#4dabf7; --bad:#ff6b6b; }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.35 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
         padding:12px 12px calc(24px + env(safe-area-inset-bottom)); max-width:560px; margin:auto; }
  h1 { font-size:18px; margin:4px 0 2px; display:flex; align-items:center; gap:8px; }
  .dot { width:9px; height:9px; border-radius:50%; background:var(--bad); display:inline-block; }
  .dot.on { background:#51cf66; }
  .sub { color:var(--dim); font-size:13px; min-height:18px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:12px; margin:10px 0; }
  .row { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
  .row + .row { margin-top:10px; }
  .grow { flex:1; min-width:0; }
  button, select { font:inherit; color:var(--text); background:#2a2e36; border:1px solid var(--line); border-radius:10px;
                   padding:9px 12px; min-height:40px; }
  button:active { transform:scale(.97); }
  button.primary { background:var(--acc); color:#0b1520; border-color:var(--acc); font-weight:600; }
  button.on { background:#3b4250; border-color:var(--acc); color:var(--acc); }
  button.warn.on { border-color:#ffa94d; color:#ffa94d; }
  button.small { padding:6px 10px; min-height:36px; min-width:44px; }
  .big { width:100%; font-size:17px; min-height:48px; }
  input[type=range] { width:100%; height:32px; accent-color:var(--acc); }
  .label { width:62px; color:var(--dim); font-size:13px; }
  .val { min-width:58px; text-align:right; font-variant-numeric:tabular-nums; }
  .badge { width:30px; height:30px; border-radius:50%; display:grid; place-items:center; font-weight:700; color:#fff; flex:none; }
  .name { font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .status { color:var(--dim); font-size:12px; margin-top:2px; min-height:16px; }
  .toggle { display:flex; align-items:center; gap:6px; color:var(--dim); font-size:14px; }
  .toggle input { width:20px; height:20px; accent-color:var(--acc); }
  svg { width:100%; height:auto; touch-action:none; display:block; }
  .msg { white-space:pre-wrap; font-size:13px; }
  .hidden { display:none !important; }
  .off { opacity:.45; }
  .progress { height:6px; background:#2a2e36; border-radius:3px; overflow:hidden; margin-top:8px; }
  .progress > div { height:100%; background:var(--acc); width:0; transition:width .2s; }
</style>
</head>
<body>
<h1><span id="conn" class="dot"></span> SurroundSplit</h1>
<div id="info" class="sub">Connecting...</div>

<div id="auth" class="card hidden">
  <div class="row">Enter the key shown in SurroundSplit on your PC (Phone remote button).</div>
  <div class="row"><input id="key" class="grow" style="font:inherit;padding:10px;border-radius:10px;border:1px solid var(--line);background:#111;color:var(--text)" autocomplete="off">
  <button class="primary" onclick="setKey()">OK</button></div>
</div>

<div id="main" class="hidden">
  <div class="card">
    <button id="startBtn" class="big primary" onclick="api(S.running ? 'stop' : 'start')">Start</button>
    <div id="volRow" class="row hidden">
      <span class="label">Volume</span>
      <input id="srcVol" class="grow" type="range" min="0" max="100" step="1">
      <span id="srcVolVal" class="val"></span>
      <button id="srcMute" class="small warn" onclick="api('source_mute',{on:!S.source_muted})">Mute</button>
    </div>
    <div class="row">
      <button class="grow" onclick="api('clicks')">Sync clicks</button>
      <button class="grow" onclick="autoSync()">Auto-sync (PC mic)</button>
    </div>
    <div id="calBox" class="hidden"><div class="progress"><div id="calBar"></div></div></div>
    <div id="msg" class="msg status"></div>
  </div>

  <div class="card">
    <svg id="map" viewBox="0 0 300 300"></svg>
    <div class="status" style="text-align:center">Drag a speaker to move it. Screen is at the top.<br>
    While playing: glow = what each speaker plays, white dot = where the sound is,
    grey glows = which channels are coming in.</div>
  </div>

  <div id="speakers"></div>

  <div class="card">
    <div class="row"><span class="grow">Rear from stereo</span>
      <select id="rear" onchange="api('global',{key:'rear_mode',value:this.value})">
        <option value="ambience">ambience</option><option value="mono">mono</option><option value="off">off</option>
      </select></div>
    <div class="row"><label class="toggle grow"><input type="checkbox" id="center_fill" onchange="api('global',{key:'center_fill',value:this.checked})"> Centre speaker plays stereo too</label></div>
    <div class="row"><label class="toggle grow"><input type="checkbox" id="auto_upmix" onchange="api('global',{key:'auto_upmix',value:this.checked})"> Auto-upmix stereo content on 7.1</label></div>
    <div class="row"><label class="toggle grow"><input type="checkbox" id="follow_volume" onchange="api('global',{key:'follow_volume',value:this.checked})"> Windows volume controls all speakers</label></div>
    <div class="row"><label class="toggle grow"><input type="checkbox" id="match_volumes" onchange="api('global',{key:'match_volumes',value:this.checked})"> Auto-sync also matches volumes</label></div>
  </div>
</div>

<script>
const qs = new URLSearchParams(location.search);
let KEY = qs.get('k') || localStorage.getItem('ssKey') || '';
if (qs.get('k')) { localStorage.setItem('ssKey', KEY); history.replaceState(null, '', location.pathname); }
let S = null, shape = '', editing = {}, dragging = null;
const $ = id => document.getElementById(id);

function setKey() { KEY = $('key').value.trim(); localStorage.setItem('ssKey', KEY); poll(); }
function hold(key, ms = 1500) { editing[key] = Date.now() + ms; }
function held(key) { return (editing[key] || 0) > Date.now(); }

async function api(cmd, args = {}) {
  try {
    await fetch('/api/cmd', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Key': KEY },
                              body: JSON.stringify(Object.assign({ cmd }, args)) });
  } catch (e) {}
  setTimeout(poll, 150);
}
function throttle(fn, ms) {
  let last = 0, timer = null, pending = null;
  return (...a) => {
    pending = a; const now = Date.now();
    if (now - last >= ms) { last = now; fn(...a); }
    else if (!timer) timer = setTimeout(() => { timer = null; last = Date.now(); fn(...pending); }, ms - (now - last));
  };
}
const setThrottled = throttle((i, field, value) => api('set', { i, field, value }), 120);
const volThrottled = throttle(v => api('source_volume', { pct: v }), 120);

async function poll() {
  try {
    const r = await fetch('/api/state', { headers: { 'X-Key': KEY } });
    if (r.status === 403) { $('auth').classList.remove('hidden'); $('main').classList.add('hidden');
                            $('conn').className = 'dot'; $('info').textContent = 'Key needed'; return; }
    S = await r.json();
    $('auth').classList.add('hidden'); $('main').classList.remove('hidden'); $('conn').className = 'dot on';
    render();
  } catch (e) { $('conn').className = 'dot'; $('info').textContent = 'Not connected to the PC'; }
}
setInterval(() => { if (!dragging) poll(); }, 700);
poll();

function autoSync() {
  if (confirm('Put the PC microphone where you sit and keep quiet for about 20 seconds. Start auto-sync?')) api('autosync');
}

function render() {
  $('info').textContent = S.info;
  const sb = $('startBtn'); sb.textContent = S.running ? 'Stop' : 'Start'; sb.className = 'big ' + (S.running ? '' : 'primary');
  sb.disabled = S.calibrating;
  // source (Windows) volume
  const hasVol = S.source_volume !== null && S.source_volume !== undefined;
  $('volRow').classList.toggle('hidden', !hasVol);
  if (hasVol) {
    if (!held('srcVol')) $('srcVol').value = S.source_volume;
    $('srcVolVal').textContent = (held('srcVol') ? $('srcVol').value : S.source_volume) + '%';
    $('srcMute').classList.toggle('on', !!S.source_muted);
  }
  $('calBox').classList.toggle('hidden', !S.calibrating);
  $('calBar').style.width = (S.cal_progress * 100).toFixed(0) + '%';
  $('msg').textContent = S.message || '';
  for (const k of ['auto_upmix', 'center_fill', 'follow_volume', 'match_volumes']) $(k).checked = !!S[k];
  $('rear').value = S.rear_mode;
  // speaker cards: rebuild when the set of speakers changes, otherwise update in place
  const newShape = S.speakers.map(s => s.name + '|' + s.pair).join(',');
  if (newShape !== shape) { buildCards(); shape = newShape; }
  S.speakers.forEach(updateCard);
  drawMap();
}

function buildCards() {
  const box = $('speakers'); box.innerHTML = '';
  S.speakers.forEach((s, i) => {
    const c = document.createElement('div'); c.className = 'card'; c.id = 'spk' + i;
    c.innerHTML = `
      <div class="row">
        <div class="badge" style="background:${s.color}">${i + 1}</div>
        <div class="grow"><div class="name"></div><div class="status"></div></div>
        <button class="small warn" data-act="mute">M</button>
        <button class="small" data-act="solo">S</button>
        <button class="small" data-act="test">Test</button>
      </div>
      <div class="row"><span class="label">Volume</span><input type="range" min="0" max="150" step="1" data-field="volume" class="grow"><span class="val" data-val="volume"></span></div>
      <div class="row"><span class="label">Delay</span><input type="range" min="0" max="1000" step="1" data-field="delay" class="grow"><span class="val" data-val="delay"></span></div>
      <div class="row" style="justify-content:flex-end">
        <button class="small" data-nudge="-5">-5</button><button class="small" data-nudge="-1">-1</button>
        <button class="small" data-nudge="1">+1</button><button class="small" data-nudge="5">+5</button>
        <span class="status">ms</span>
      </div>
      <div class="row">
        <label class="toggle"><input type="checkbox" data-flag="pair"> Stereo pair</label>
        <label class="toggle"><input type="checkbox" data-flag="sub"> Has subwoofer</label>
        <span class="status grow" style="text-align:right" data-val="angle"></span>
      </div>`;
    c.querySelector('[data-act=mute]').onclick = () => api('set', { i, field: 'mute', value: !S.speakers[i].mute });
    c.querySelector('[data-act=solo]').onclick = () => api('set', { i, field: 'solo', value: !S.speakers[i].solo });
    c.querySelector('[data-act=test]').onclick = () => api('test', { i });
    c.querySelectorAll('input[type=range]').forEach(r => {
      const f = r.dataset.field;
      r.oninput = () => { hold(i + f); c.querySelector(`[data-val=${f}]`).textContent = r.value + (f === 'volume' ? '%' : ' ms');
                          setThrottled(i, f, Number(r.value)); };
      r.onchange = () => { hold(i + f); api('set', { i, field: f, value: Number(r.value) }); };
    });
    c.querySelectorAll('[data-nudge]').forEach(b => b.onclick = () => {
      const v = Math.max(0, Math.min(1000, S.speakers[i].delay + Number(b.dataset.nudge)));
      S.speakers[i].delay = v; hold(i + 'delay', 600); updateCard(S.speakers[i], i);
      c.querySelector('[data-field=delay]').value = v; api('set', { i, field: 'delay', value: v });
    });
    c.querySelectorAll('[data-flag]').forEach(cb => cb.onchange = () => api('set', { i, field: cb.dataset.flag, value: cb.checked }));
    box.appendChild(c);
  });
}

function updateCard(s, i) {
  const c = $('spk' + i); if (!c) return;
  c.classList.toggle('off', !s.used);
  c.querySelector('.name').textContent = s.used ? s.device : 'unassigned (pick a device on the PC)';
  c.querySelector('.status').textContent = s.status || '';
  c.querySelector('[data-act=mute]').classList.toggle('on', s.mute);
  c.querySelector('[data-act=solo]').classList.toggle('on', s.solo);
  for (const f of ['volume', 'delay']) {
    if (!held(i + f)) { c.querySelector(`[data-field=${f}]`).value = s[f];
                        c.querySelector(`[data-val=${f}]`).textContent = s[f] + (f === 'volume' ? '%' : ' ms'); }
  }
  c.querySelector('[data-flag=pair]').checked = s.pair;
  c.querySelector('[data-flag=sub]').checked = s.sub;
  c.querySelector('[data-val=angle]').textContent = s.pair ? `L ${s.angle}°  R ${s.angle2}°` : `${s.angle}°`;
}

// ---------- room map ----------
const C = 150, R = 105;
const xy = (a, r = R) => [C + r * Math.sin(a * Math.PI / 180), C - r * Math.cos(a * Math.PI / 180)];
function drawMap() {
  if (!S) return;
  const svg = $('map');
  let h = `<rect x="105" y="6" width="90" height="7" rx="2" fill="#555"/>
           <circle cx="${C}" cy="${C}" r="${R}" fill="none" stroke="#3a3f49" stroke-width="2" stroke-dasharray="5 4"/>`;
  for (const [lbl, a] of S.guides) { const [x, y] = xy(a, R - 20);
    h += `<text x="${x}" y="${y + 4}" fill="#5c6370" font-size="10" text-anchor="middle">${lbl}</text>`; }
  h += `<g id="meters">${meterHTML}</g>`;
  h += `<circle cx="${C}" cy="${C}" r="12" fill="#2a2e36" stroke="#5c6370"/><path d="M${C - 5} ${C - 10} L${C + 5} ${C - 10} L${C} ${C - 19}Z" fill="#5c6370"/>`;
  S.speakers.forEach((s, i) => {
    const spots = s.pair ? [[0, s.angle], [1, s.angle2]] : [[0, s.angle]];
    if (spots.length === 2) { const [a, b] = spots.map(p => xy(p[1]));
      h += `<line x1="${a[0]}" y1="${a[1]}" x2="${b[0]}" y2="${b[1]}" stroke="${s.color}" stroke-width="2" stroke-dasharray="4 4"/>`; }
    for (const [j, a] of spots) { const [x, y] = xy(a);
      const tag = (i + 1) + (spots.length === 2 ? 'LR'[j] : '');
      h += `<g data-i="${i}" data-j="${j}" style="cursor:grab" opacity="${s.used ? 1 : .5}">
              <circle cx="${x}" cy="${y}" r="17" fill="${s.used ? s.color : '#1e2127'}" stroke="${s.solo ? '#fff' : s.color}" stroke-width="${s.solo ? 3 : 2}"/>
              <text x="${x}" y="${y + 5}" fill="#fff" font-size="13" font-weight="700" text-anchor="middle" pointer-events="none">${tag}</text>
              ${s.mute ? `<line x1="${x - 12}" y1="${y + 12}" x2="${x + 12}" y2="${y - 12}" stroke="#ff6b6b" stroke-width="3"/>` : ''}
            </g>`; }
  });
  svg.innerHTML = h;
}
// ---------- live visualiser ----------
let meterHTML = '';
function drawMeters(LV) {
  let h = '';
  (LV.in || []).forEach((lvl, n) => {                // source channels on their labels
    const a = (LV.in_angles || [])[n];
    if (lvl > 0.02 && a !== null && a !== undefined) { const [x, y] = xy(a, R - 20);
      h += `<circle cx="${x}" cy="${y}" r="${4 + 10 * lvl}" fill="#adb5bd" opacity="${0.15 + 0.45 * lvl}"/>`; }
    if (a === null && lvl > 0.02)                    // LFE: a bar under the listener
      h += `<rect x="${C - 20}" y="${C + 22}" width="${40 * lvl}" height="4" rx="2" fill="#adb5bd" opacity=".8"/>`;
  });
  let vx = 0, vy = 0, tot = 0, loudest = 0;
  (LV.spk || []).forEach((e, k) => {
    if (!e || !S || !S.speakers[k]) return;
    const color = S.speakers[k].color;
    e.angles.forEach((a, j) => {
      const d = e.disp[j], p = e.lin[j] * e.lin[j];
      loudest = Math.max(loudest, d);
      if (d > 0.02) { const [x, y] = xy(a);
        h += `<circle cx="${x}" cy="${y}" r="${19 + 16 * d}" fill="${color}" opacity="${0.12 + 0.4 * d}"/>`; }
      vx += p * Math.sin(a * Math.PI / 180); vy += p * Math.cos(a * Math.PI / 180); tot += p;
    });
  });
  if (tot > 0 && loudest > 0.05) {          // only when a speaker is visibly glowing
    const mag = Math.min(1, Math.hypot(vx, vy) / tot), ang = Math.atan2(vx, vy) * 180 / Math.PI;
    const [x, y] = xy(ang, R * 0.8 * mag);
    h += `<line x1="${C}" y1="${C}" x2="${x}" y2="${y}" stroke="#ffffff" stroke-opacity=".35" stroke-width="2"/>
          <circle cx="${x}" cy="${y}" r="7" fill="#fff"/>`;
  }
  meterHTML = h;
  const g = $('meters'); if (g) g.innerHTML = h;
}
async function levelLoop() {
  if (!document.hidden && S && S.running && KEY) {
    try {
      const r = await fetch('/api/levels', { headers: { 'X-Key': KEY } });
      if (r.ok) drawMeters(await r.json());
    } catch (e) {}
  } else if (meterHTML) { meterHTML = ''; const g = $('meters'); if (g) g.innerHTML = ''; }
  setTimeout(levelLoop, 70);
}
levelLoop();

const angleThrottled = throttle((i, j, a) => api('set', { i, field: j ? 'angle2' : 'angle', value: a }), 120);
function svgAngle(ev) {
  const svg = $('map'), r = svg.getBoundingClientRect();
  const x = (ev.clientX - r.left) * 300 / r.width - C, y = C - (ev.clientY - r.top) * 300 / r.height;
  let a = Math.round(Math.atan2(x, y) * 180 / Math.PI / 5) * 5; if (a <= -180) a += 360; return a;
}
$('map').addEventListener('pointerdown', ev => {
  const g = ev.target.closest('g[data-i]'); if (!g) return;
  dragging = { i: +g.dataset.i, j: +g.dataset.j }; $('map').setPointerCapture(ev.pointerId); ev.preventDefault();
});
$('map').addEventListener('pointermove', ev => {
  if (!dragging) return; const a = svgAngle(ev), s = S.speakers[dragging.i];
  if (dragging.j) s.angle2 = a; else s.angle = a;
  drawMap(); updateCard(s, dragging.i); angleThrottled(dragging.i, dragging.j, a);
});
const endDrag = ev => { if (!dragging) return; const s = S.speakers[dragging.i];
  api('set', { i: dragging.i, field: dragging.j ? 'angle2' : 'angle', value: dragging.j ? s.angle2 : s.angle }); dragging = null; };
$('map').addEventListener('pointerup', endDrag);
$('map').addEventListener('pointercancel', endDrag);

$('srcVol').oninput = e => { hold('srcVol'); $('srcVolVal').textContent = e.target.value + '%'; volThrottled(Number(e.target.value)); };
$('srcVol').onchange = e => { hold('srcVol'); api('source_volume', { pct: Number(e.target.value) }); };
</script>
</body>
</html>
"""
