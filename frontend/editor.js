/* CUTROOM EDITOR — multi-track timeline + live canvas compositor */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const PID = new URLSearchParams(location.search).get("p");

/* ------------------------------------------------------------- state ---- */
let project = null;
let edl = null;                  // working copy (the document)
let undoStack = [], redoStack = [];
let sel = null;                  // {type:'segment'|'broll'|'text'|'sfx'|'music', i}
let pps = 42;                    // pixels per second
let T = 0, playing = false;
let trackVis = { broll: true, text: true, cc: true, music: true, sfx: true };
let saveTimer = null, renderPoll = null;
let captionGroups = [];
let SFX_NAMES = ["whoosh", "impact", "riser", "pop"];
fetch("/api/sfx").then(r => r.json())
  .then(d => { if (d.names?.length) SFX_NAMES = d.names; }).catch(() => {});

const GRADE_FILTERS = {
  none: "none",
  clean: "contrast(1.05) saturate(1.08)",
  vibrant: "contrast(1.09) saturate(1.26) brightness(1.01)",
  cinematic: "contrast(1.10) saturate(1.10)",
  moody: "contrast(1.12) saturate(0.86) brightness(0.98)",
};

const CAPTION_FONTS = {
  "Anton": "Anton-Regular.ttf",
  "Archivo Black": "ArchivoBlack-Regular.ttf",
  "Bangers": "Bangers-Regular.ttf",
  "Bebas Neue": "BebasNeue-Regular.ttf",
  "Luckiest Guy": "LuckiestGuy-Regular.ttf",
};
for (const [fam, file] of Object.entries(CAPTION_FONTS)) {
  new FontFace(fam, `url(/assets/fonts/${file})`).load()
    .then(f => document.fonts.add(f)).catch(() => {});
}
function capFont() {
  const f = edl && edl.caption_style && edl.caption_style.font;
  return `"${CAPTION_FONTS[f] ? f : "Anton"}", sans-serif`;
}

/* ------------------------------------------------------------ helpers --- */
const segDur = s => s.out_s - s.in_s;
const totalDur = () => edl.segments.reduce((a, s) => a + segDur(s), 0);
function segStarts() {
  const out = []; let t = 0;
  for (const s of edl.segments) { out.push(t); t += segDur(s); }
  return out;
}
function clipMeta(name) { return project.clips.find(c => c.filename === name); }
function tc(t) {
  const f = Math.floor((t % 1) * 30);
  const s = Math.floor(t) % 60, m = Math.floor(t / 60) % 60, h = Math.floor(t / 3600);
  const p = n => String(n).padStart(2, "0");
  return `${p(h)}:${p(m)}:${p(s)}:${p(f)}`;
}
function buildCaptionGroups() {
  captionGroups = [];
  const max = edl.caption_style.max_words_per_line || 3;
  let g = [];
  for (const w of edl.words) {
    if (g.length && (w.start - g[g.length - 1].end > 0.8 || g.length >= max)) {
      captionGroups.push(g); g = [];
    }
    g.push(w);
  }
  if (g.length) captionGroups.push(g);
}

/* ------------------------------------------------------------ undo/save - */
function snapshot() {
  undoStack.push(JSON.stringify(edl));
  if (undoStack.length > 60) undoStack.shift();
  redoStack = [];
}
function undo() {
  if (!undoStack.length) return;
  redoStack.push(JSON.stringify(edl));
  edl = JSON.parse(undoStack.pop());
  afterEdit(false);
}
function redo() {
  if (!redoStack.length) return;
  undoStack.push(JSON.stringify(edl));
  edl = JSON.parse(redoStack.pop());
  afterEdit(false);
}
function scheduleSave() {
  $("#saveDot").textContent = "SAVING…";
  $("#saveDot").classList.add("busy");
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    try {
      const res = await fetch(`/api/projects/${PID}/edl`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(edl) });
      const data = await res.json();
      if (data.words && data.words.length) {
        // server re-synced caption timings to the edited cut
        edl.words = data.words;
        buildCaptionGroups();
        paintTimeline();
        markSelection();
        wake();
      }
      $("#saveDot").textContent = "SAVED";
    } catch { $("#saveDot").textContent = "OFFLINE"; }
    $("#saveDot").classList.remove("busy");
  }, 700);
}
function afterEdit(save = true) {
  buildCaptionGroups();
  paintTimeline(); paintLayers(); paintInspector();
  markSelection();
  wake();
  if (save) scheduleSave();
}

/* ============================================================ COMPOSITOR */
const canvas = $("#monitor");
const ctx = canvas.getContext("2d");
const pool = $("#mediaPool");
const videos = {};   // filename -> <video>
let musicEl = null;

function getVideo(name) {
  if (!videos[name]) {
    const v = document.createElement("video");
    v.src = `/api/projects/${PID}/media/${name}`;
    // metadata-only: buffering 13 full videos at once froze the whole page.
    // The active clip is promoted to full preload on demand in syncMedia.
    v.preload = "metadata"; v.muted = true; v.playsInline = true;
    pool.appendChild(v);
    videos[name] = v;
  }
  return videos[name];
}
function promote(v) { if (v.preload !== "auto") v.preload = "auto"; }

function activeSegment() {
  const starts = segStarts();
  for (let i = edl.segments.length - 1; i >= 0; i--)
    if (T >= starts[i]) return { i, start: starts[i] };
  return { i: 0, start: 0 };
}

function drawCover(v, zoom) {
  const cw = canvas.width, ch = canvas.height;
  if (!v.videoWidth) return;
  let s = Math.max(cw / v.videoWidth, ch / v.videoHeight) * (zoom || 1);
  const w = v.videoWidth * s, h = v.videoHeight * s;
  ctx.drawImage(v, (cw - w) / 2, (ch - h) / 2, w, h);
}

function syncMedia(force = false) {
  const { i, start } = activeSegment();
  const seg = edl.segments[i];
  if (!seg) return;
  const v = getVideo(seg.clip);
  promote(v);
  const next = edl.segments[i + 1];
  if (next) promote(getVideo(next.clip));   // pre-buffer the next cut only
  const want = seg.in_s + (T - start);
  for (const [name, el] of Object.entries(videos)) {
    if (name !== seg.clip && !el.paused) el.pause();
    el.muted = name !== seg.clip || !playing;
  }
  if (force || Math.abs(v.currentTime - want) > 0.12) v.currentTime = want;
  if (playing && v.paused) v.play().catch(() => {});
  if (!playing && !v.paused) v.pause();
  // b-roll videos that are visible need seeking too
  if (trackVis.broll) for (const b of edl.broll) {
    if (!b.enabled) continue;
    if (T >= b.at && T < b.at + b.duration) {
      const bv = getVideo(b.clip);
      const bw = b.in_s + (T - b.at);
      if (force || Math.abs(bv.currentTime - bw) > 0.12) bv.currentTime = bw;
      if (playing && bv.paused) bv.play().catch(() => {});
      if (!playing && !bv.paused) bv.pause();
    }
  }
  // music
  if (edl.music && edl.music.enabled && trackVis.music) {
    if (!musicEl) {
      musicEl = document.createElement("audio");
      musicEl.src = edl.music.file.startsWith("library:")
        ? `/assets/music/${edl.music.file.slice(8)}`
        : `/api/projects/${PID}/media/${edl.music.file}`;
      musicEl.loop = true; pool.appendChild(musicEl);
    }
    musicEl.volume = Math.min(1, Math.pow(10, (edl.music.gain_db ?? -6) / 20));
    const mAt = edl.music.at || 0;
    if (T < mAt) {
      if (!musicEl.paused) musicEl.pause();
    } else {
      const mWant = (edl.music.in_s || 0) + (T - mAt);
      if (force || Math.abs(musicEl.currentTime - (mWant % (musicEl.duration || 1e9))) > 0.4)
        { try { musicEl.currentTime = mWant; } catch {} }
      if (playing && musicEl.paused) musicEl.play().catch(() => {});
      if (!playing && !musicEl.paused) musicEl.pause();
    }
  } else if (musicEl && !musicEl.paused) musicEl.pause();
}

function composite() {
  const cw = canvas.width, ch = canvas.height;
  ctx.clearRect(0, 0, cw, ch);
  ctx.fillStyle = "#000"; ctx.fillRect(0, 0, cw, ch);
  const grade = GRADE_FILTERS[edl.grade] || "none";

  // V1 a-roll
  const { i, start } = activeSegment();
  const seg = edl.segments[i];
  if (seg) {
    const v = getVideo(seg.clip);
    let zoom = 1;
    if (seg.zoom === "punch") zoom = 1.12;
    if (seg.zoom === "slow") zoom = 1 + 0.07 * ((T - start) / Math.max(0.5, segDur(seg)));
    ctx.filter = grade;
    drawCover(v, zoom);
    ctx.filter = "none";
  }

  // V2 b-roll
  if (trackVis.broll) for (const b of edl.broll) {
    if (!b.enabled || T < b.at || T >= b.at + b.duration) continue;
    const bv = getVideo(b.clip);
    if (!bv.videoWidth) continue;
    ctx.filter = grade;
    const xf = layerRect(b);
    if (xf.full) drawCover(bv, 1);
    else ctx.drawImage(bv, xf.x, xf.y, xf.w, xf.h);
    ctx.filter = "none";
    if (sel && sel.type === "broll" && edl.broll[sel.i] === b && !xf.full) {
      ctx.strokeStyle = "#ff4d00"; ctx.setLineDash([8, 6]); ctx.lineWidth = 3;
      ctx.strokeRect(xf.x, xf.y, xf.w, xf.h); ctx.setLineDash([]);
    }
  }

  // scrim
  if (edl.scrim && edl.words.length && trackVis.cc) {
    const g = ctx.createLinearGradient(0, ch * 0.68, 0, ch);
    g.addColorStop(0, "rgba(0,0,0,0)"); g.addColorStop(1, "rgba(0,0,0,0.63)");
    ctx.fillStyle = g; ctx.fillRect(0, ch * 0.68, cw, ch * 0.32);
  }

  // captions
  if (trackVis.cc && edl.words.length) drawCaptions(cw, ch);

  // slam texts
  if (trackVis.text) for (const t of edl.texts) {
    if (!t.enabled || T < t.at || T >= t.at + t.duration) continue;
    drawSlam(t, cw, ch);
  }

  // title
  if (edl.title && T < 3.2) drawTitle(cw, ch);
}

function layerRect(b) {
  const cw = canvas.width, ch = canvas.height;
  const hasX = b.scale != null || b.x != null;
  if (!hasX && b.mode === "fullscreen") return { full: true };
  const bv = getVideo(b.clip);
  const scale = b.scale ?? 0.42;
  const x = b.x ?? 0.757, y = b.y ?? 0.18;
  const w = cw * scale;
  const ar = bv.videoWidth ? bv.videoHeight / bv.videoWidth : 9 / 16;
  const h = w * ar;
  return { full: scale >= 0.999 && hasX === false, x: cw * x - w / 2, y: ch * y - h / 2, w, h };
}

function captionsHiddenAt(t) {
  for (const r of edl.caption_mute || [])
    if (t >= r.start - 0.05 && t <= r.end + 0.05) return true;
  for (const x of edl.texts)
    if (x.enabled && t >= x.at - 0.1 && t <= x.at + x.duration + 0.1) return true;
  return false;
}

function drawCaptions(cw, ch) {
  if (captionsHiddenAt(T)) return;  // selective captions — same rule as render
  const st = edl.caption_style;
  const fsBase = (st.size || 70) * (Math.min(cw, ch) / 1080);
  const g = captionGroups.find(g => T >= g[0].start && T <= g[g.length - 1].end + 0.25);
  if (!g) return;
  const emph = new Set((edl.emphasis_words || []).map(w => w.toLowerCase().replace(/[^a-z0-9]/g, "")));
  const mode = st.mode || "pop";
  ctx.textAlign = "center"; ctx.textBaseline = "middle";
  ctx.lineJoin = "round";
  if (mode === "impact") {
    const w = g.find(w => T >= w.start && T < w.end) || g[g.length - 1];
    const k = Math.min(1, (T - w.start) / 0.08);
    const fs = fsBase * 1.55 * (1.35 - 0.35 * k);
    ctx.font = `${fs}px ${capFont()}`;
    const word = st.uppercase ? w.word.toUpperCase() : w.word;
    ctx.strokeStyle = "#000"; ctx.lineWidth = fs * 0.14;
    ctx.strokeText(word, cw / 2, ch * 0.46);
    ctx.fillStyle = emph.has(norm(w.word)) ? "#" + st.highlight_color : "#" + st.base_color;
    ctx.fillText(word, cw / 2, ch * 0.46);
    return;
  }
  // pop / karaoke line
  const y = ch - (st.margin_v || 200) * (ch / 1080);
  const fs = fsBase;
  ctx.font = `${fs}px ${capFont()}`;
  const words = g.map(w => st.uppercase ? w.word.toUpperCase() : w.word);
  const widths = words.map(w => ctx.measureText(w).width);
  const gap = fs * 0.28;
  const totalW = widths.reduce((a, b) => a + b, 0) + gap * (words.length - 1);
  let x = cw / 2 - totalW / 2;
  g.forEach((w, j) => {
    const active = T >= w.start && T < w.end;
    const k = active ? Math.min(1, (T - w.start) / 0.09) : 1;
    const scale = active && mode === "pop" ? 1.32 - 0.32 * k : 1;
    ctx.save();
    ctx.translate(x + widths[j] / 2, y);
    ctx.scale(scale, scale);
    ctx.font = `${fs}px ${capFont()}`;
    ctx.strokeStyle = "#000"; ctx.lineWidth = fs * 0.13;
    ctx.strokeText(words[j], 0, 0);
    ctx.fillStyle = active ? "#" + st.highlight_color
      : emph.has(norm(w.word)) ? "#" + st.emphasis_color : "#" + st.base_color;
    ctx.fillText(words[j], 0, 0);
    ctx.restore();
    x += widths[j] + gap;
  });
}
const norm = w => w.toLowerCase().replace(/[^a-z0-9]/g, "");

function drawSlam(t, cw, ch) {
  const k = Math.min(1, (T - t.at) / 0.11);
  const fadeOut = Math.min(1, (t.at + t.duration - T) / 0.16);
  const scale = 2.4 - 1.4 * k;
  const fs = (edl.caption_style.size || 70) * 1.35 * (t.size || 1) * (Math.min(cw, ch) / 1080);
  ctx.save();
  ctx.globalAlpha = Math.min(k * 2.5, 1, fadeOut);
  ctx.translate(cw * (t.x ?? 0.5), ch * (t.y ?? 0.36));
  ctx.scale(scale, scale);
  ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.lineJoin = "round";
  ctx.font = `${fs}px ${capFont()}`;
  const txt = t.text.toUpperCase();
  ctx.strokeStyle = "#000"; ctx.lineWidth = fs * 0.16;
  ctx.strokeText(txt, 0, 0);
  ctx.fillStyle = "#" + edl.caption_style.highlight_color;
  ctx.fillText(txt, 0, 0);
  ctx.restore();
  if (sel && sel.type === "text" && edl.texts[sel.i] === t) {
    const w = ctx.measureText(txt).width * scale;
    ctx.strokeStyle = "#ff4d00"; ctx.setLineDash([8, 6]); ctx.lineWidth = 2;
    ctx.strokeRect(cw * t.x - w / 2 - 10, ch * t.y - fs * scale / 2 - 8, w + 20, fs * scale + 16);
    ctx.setLineDash([]);
  }
}

function drawTitle(cw, ch) {
  const a = T < 0.35 ? T / 0.35 : T > 2.6 ? Math.max(0, (3.2 - T) / 0.6) : 1;
  const fs = Math.min(cw, ch) * 0.062;
  ctx.save();
  ctx.globalAlpha = a;
  ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.lineJoin = "round";
  ctx.font = `${fs}px ${capFont()}`;
  ctx.strokeStyle = "#000"; ctx.lineWidth = fs * 0.12;
  ctx.strokeText(edl.title.toUpperCase(), cw / 2, ch * 0.16);
  ctx.fillStyle = "#fff";
  ctx.fillText(edl.title.toUpperCase(), cw / 2, ch * 0.16);
  ctx.restore();
}

/* playback clock — composite only while playing or shortly after a change,
   so an idle editor costs ~zero CPU */
let lastTick = 0, dirtyUntil = 0;
function wake(ms = 700) { dirtyUntil = performance.now() + ms; }
function tick(now) {
  if (playing) {
    T += (now - lastTick) / 1000;
    if (T >= totalDur()) { T = 0; setPlaying(false); }
    positionPlayhead();
    $("#edTc").textContent = tc(T);
  }
  lastTick = now;
  if (playing || now < dirtyUntil) {
    syncMedia();
    composite();
  }
  requestAnimationFrame(tick);
}
function setPlaying(p) {
  playing = p;
  $("#playBtn").textContent = p ? "❚❚" : "▶";
  syncMedia(true);
  wake();
}
function seek(t) {
  T = Math.max(0, Math.min(t, totalDur() - 0.01));
  $("#edTc").textContent = tc(T);
  positionPlayhead();
  syncMedia(true);
  wake();
}

/* ========================================================== TIMELINE UI */
const LABELW = 92;
const xOf = t => LABELW + t * pps;
const tOf = x => (x - LABELW) / pps;

function paintTimeline() {
  const dur = Math.max(totalDur(), 10);
  const width = LABELW + dur * pps + 200;
  $("#tlInner").style.width = width + "px";

  // ruler
  const ruler = $("#ruler");
  ruler.innerHTML = "";
  const step = pps > 70 ? 1 : pps > 28 ? 5 : 10;
  for (let s = 0; s <= dur + 5; s += 1) {
    if (s % step !== 0 && pps < 22) continue;
    const tickEl = document.createElement("div");
    tickEl.className = "tick" + (s % step === 0 ? " major" : "");
    tickEl.style.left = xOf(s) + "px";
    if (s % step === 0) tickEl.innerHTML = `<span>${s}s</span>`;
    ruler.appendChild(tickEl);
  }

  const tracks = $("#tracks");
  tracks.innerHTML = "";
  const starts = segStarts();

  const addTrack = (label, slim = false) => {
    const tr = document.createElement("div");
    tr.className = "tl-track";
    tr.innerHTML = `<div class="tl-track-label">${label}</div>
                    <div class="tl-lane${slim ? " lane-slim" : ""}"></div>`;
    tracks.appendChild(tr);
    return $(".tl-lane", tr);
  };

  // CC track — click any block to edit the global caption style
  const ccLane = addTrack("T2 · CC", true);
  if (trackVis.cc) captionGroups.forEach((g, gi) => {
    const el = block("c-cc", g[0].start, g[g.length - 1].end - g[0].start,
      g.map(w => w.word).join(" ").slice(0, 18));
    el.style.cursor = "pointer";
    el.addEventListener("pointerdown", (e) => { e.stopPropagation(); select("cc", gi); });
    ccLane.appendChild(el);
  });

  // TEXT track
  const txLane = addTrack("T1 · TEXT");
  edl.texts.forEach((t, i) => {
    const el = block("c-text" + (t.enabled ? "" : " disabled"), t.at, t.duration, t.text.slice(0, 16));
    wireClip(el, "text", i, { move: true, trim: true });
    txLane.appendChild(el);
  });

  // BROLL track
  const brLane = addTrack("V2 · BROLL");
  edl.broll.forEach((b, i) => {
    const el = block("c-broll" + (b.enabled ? "" : " disabled"), b.at, b.duration, b.clip);
    el.style.backgroundImage = `url(/api/projects/${PID}/thumb/${b.clip}?t=${b.in_s.toFixed(1)})`;
    wireClip(el, "broll", i, { move: true, trim: true });
    brLane.appendChild(el);
  });

  // AROLL track
  const arLane = addTrack("V1 · A-ROLL");
  edl.segments.forEach((s, i) => {
    const el = block("c-aroll", starts[i], segDur(s), `${s.clip} ${s.zoom !== "none" ? "⊕" : ""}`);
    el.style.backgroundImage = `url(/api/projects/${PID}/thumb/${s.clip}?t=${s.in_s.toFixed(1)})`;
    wireClip(el, "segment", i, { move: false, trim: true });
    arLane.appendChild(el);
  });

  // VOICE mirror
  const voLane = addTrack("A1 · VOICE", true);
  edl.segments.forEach((s, i) => {
    voLane.appendChild(block("c-voice", starts[i], segDur(s), ""));
  });

  // MUSIC
  const muLane = addTrack("A2 · MUSIC", true);
  if (edl.music) {
    const el = block("c-music" + (edl.music.enabled ? "" : " disabled"), 0, totalDur(),
      `${edl.music.file} · ${edl.music.gain_db}dB`);
    wireClip(el, "music", 0, { move: false, trim: false });
    muLane.appendChild(el);
  }

  tlHeight = 0; // re-measure playhead height after rebuild

  // SFX
  const sxLane = addTrack("A3 · SFX", true);
  edl.sfx.forEach((s, i) => {
    const el = document.createElement("div");
    el.className = "tl-clip c-sfx" + (s.enabled ? "" : " disabled");
    el.style.left = (xOf(s.at) - 8) + "px";
    el.style.width = "16px";
    el.title = s.name;
    el.innerHTML = "<i></i>";
    wireClip(el, "sfx", i, { move: true, trim: false });
    sxLane.appendChild(el);
  });

  positionPlayhead();
}

function block(cls, at, dur, label) {
  const el = document.createElement("div");
  el.className = "tl-clip " + cls;
  el.style.left = xOf(at) + "px";
  el.style.width = Math.max(10, dur * pps) + "px";
  el.textContent = label;
  return el;
}

let tlHeight = 0;
function positionPlayhead() {
  $("#tlPlayhead").style.left = xOf(T) + "px";
  if (!tlHeight) tlHeight = $("#tlInner").offsetHeight;  // measured once,
  $("#tlPlayhead").style.height = tlHeight + "px";        // reset on repaint
}

/* ---- clip interactions: select / move / trim --------------------------- */
function wireClip(el, type, i, caps) {
  if (caps.trim) {
    el.insertAdjacentHTML("beforeend",
      `<div class="trim trim-l"></div><div class="trim trim-r"></div>`);
  }
  el.addEventListener("pointerdown", (e) => {
    e.preventDefault(); e.stopPropagation();
    select(type, i);
    const trimL = e.target.classList.contains("trim-l");
    const trimR = e.target.classList.contains("trim-r");
    if (!caps.move && !trimL && !trimR) return;
    const startX = e.clientX;
    const orig = JSON.stringify(item(type, i));
    let moved = false;
    const onMove = (ev) => {
      const dt = (ev.clientX - startX) / pps;
      if (Math.abs(ev.clientX - startX) > 3) moved = true;
      applyDrag(type, i, JSON.parse(orig), dt, trimL, trimR);
      paintDragged(el, type, i);
    };
    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      if (moved) { undoStack.push(orig === "{}" ? orig : JSON.stringify(applyDragUndo(type, i, orig))); commitDrag(); }
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  });
}

// keep a clean pre-drag snapshot for undo
let preDrag = null;
function applyDragUndo() { return null; }
function item(type, i) {
  if (type === "segment") return edl.segments[i];
  if (type === "broll") return edl.broll[i];
  if (type === "text") return edl.texts[i];
  if (type === "sfx") return edl.sfx[i];
  if (type === "music") return edl.music;
  if (type === "cc") return edl.caption_style;
  return {};
}
function applyDrag(type, i, orig, dt, trimL, trimR) {
  const it = item(type, i);
  if (!preDrag) preDrag = JSON.stringify(edl);
  if (type === "segment") {
    const meta = clipMeta(it.clip);
    const maxD = meta ? meta.duration : 9999;
    if (trimL) it.in_s = Math.max(0, Math.min(orig.in_s + dt, it.out_s - 0.2));
    else if (trimR) it.out_s = Math.min(maxD, Math.max(orig.out_s + dt, it.in_s + 0.2));
  } else if (type === "broll" || type === "text") {
    const dur = totalDur();
    if (trimL) {
      const end = orig.at + orig.duration;
      it.at = Math.max(0, Math.min(orig.at + dt, end - 0.3));
      it.duration = end - it.at;
    } else if (trimR) {
      it.duration = Math.max(0.3, orig.duration + dt);
    } else {
      it.at = Math.max(0, Math.min(orig.at + dt, dur - 0.2));
    }
  } else if (type === "sfx") {
    it.at = Math.max(0, orig.at + dt);
  }
}
function paintDragged(el, type, i) {
  // ONLY move the dragged element — full timeline repaint happens on commit.
  // (Repainting everything per mousemove was the main source of lag.)
  const it = item(type, i);
  if (type === "segment") {
    el.style.left = xOf(segStarts()[i]) + "px";
    el.style.width = Math.max(10, segDur(it) * pps) + "px";
  } else if (type === "sfx") {
    el.style.left = (xOf(it.at) - 8) + "px";
  } else {
    el.style.left = xOf(it.at) + "px";
    el.style.width = Math.max(10, it.duration * pps) + "px";
  }
  wake(120);
}
function commitDrag() {
  if (preDrag) { undoStack.push(preDrag); redoStack = []; preDrag = null; }
  afterEdit();
}

/* selection */
function select(type, i) {
  sel = { type, i };
  $$(".tl-clip.sel").forEach(el => el.classList.remove("sel"));
  paintInspector();
  markSelection();
  wake();
}
function markSelection() {
  // repaint approach: paintTimeline rebuilds; cheaply mark by index walk
  if (!sel) return;
  const laneIdx = { cc: 0, text: 1, broll: 2, segment: 3, voice: 4, music: 5, sfx: 6 };
  const lanes = $$(".tl-lane");
  const lane = lanes[laneIdx[sel.type]];
  if (lane && lane.children[sel.i]) lane.children[sel.i].classList.add("sel");
}

/* ========================================================== INSPECTOR */
function paintInspector() {
  const box = $("#inspector");
  if (!sel) { box.innerHTML = `<p class="insp-empty mono">SELECT A CLIP<br>ON THE TIMELINE</p>`; return; }
  const it = item(sel.type, sel.i);
  if (!it) { sel = null; paintInspector(); return; }
  let html = "";
  const num = (label, key, step = 0.1, min = 0, max = 9999) =>
    `<div class="insp-group"><span class="insp-label">${label}</span>
     <input type="number" data-k="${key}" value="${(it[key] ?? 0).toFixed(2)}" step="${step}" min="${min}" max="${max}"></div>`;

  if (sel.type === "segment") {
    const meta = clipMeta(it.clip);
    html = `<div class="insp-title">A-ROLL CUT</div>
      <div class="insp-group"><span class="insp-label">SOURCE</span>
        <span class="insp-val">${it.clip} · ${meta ? meta.duration.toFixed(1) : "?"}s</span></div>
      <div class="insp-row">${num("IN (s)", "in_s")}${num("OUT (s)", "out_s")}</div>
      <div class="insp-group"><span class="insp-label">ZOOM</span>
        <select data-k="zoom"><option ${it.zoom==="none"?"selected":""}>none</option>
        <option ${it.zoom==="punch"?"selected":""}>punch</option>
        <option ${it.zoom==="slow"?"selected":""}>slow</option></select></div>
      <div class="insp-group"><span class="insp-label">TRANSITION (IN)</span>
        <select data-k="transition">${["cut","crossfade","fade","slideleft","slideright","wipeleft","circleopen"]
          .map(x=>`<option ${it.transition===x?"selected":""}>${x}</option>`).join("")}</select></div>
      <div class="insp-row">
        <button class="insp-btn" data-act="segleft">◀ MOVE</button>
        <button class="insp-btn" data-act="segright">MOVE ▶</button></div>
      <button class="insp-btn" data-act="split">✂ SPLIT AT PLAYHEAD</button>
      <button class="insp-btn danger" data-act="del">DELETE CUT</button>`;
  } else if (sel.type === "broll") {
    html = `<div class="insp-title">B-ROLL LAYER</div>
      <div class="insp-group"><span class="insp-label">SOURCE</span>
        <span class="insp-val">${it.clip}</span></div>
      <div class="insp-row">${num("AT (s)", "at")}${num("DURATION", "duration")}</div>
      ${num("SOURCE IN (s)", "in_s")}
      <div class="insp-group"><span class="insp-label">MODE</span>
        <select data-k="mode"><option ${it.mode==="fullscreen"?"selected":""}>fullscreen</option>
        <option ${it.mode==="pip"?"selected":""}>pip</option></select></div>
      <div class="insp-group"><span class="insp-label">SIZE ${it.scale!=null?Math.round(it.scale*100)+"%":"(preset)"} — drag in monitor to move</span>
        <input type="range" data-k="scale" min="0.15" max="1" step="0.01" value="${it.scale ?? 0.42}"></div>
      <div class="insp-group"><span class="insp-label">ENABLED</span>
        <select data-k="enabled"><option value="true" ${it.enabled?"selected":""}>yes</option>
        <option value="false" ${!it.enabled?"selected":""}>no (hidden)</option></select></div>
      <button class="insp-btn danger" data-act="del">DELETE LAYER</button>`;
  } else if (sel.type === "text") {
    html = `<div class="insp-title">TEXT SLAM</div>
      <div class="insp-group"><span class="insp-label">TEXT</span>
        <input type="text" data-k="text" value="${it.text.replace(/"/g,"&quot;")}"></div>
      <div class="insp-row">${num("AT (s)", "at")}${num("DURATION", "duration")}</div>
      <div class="insp-row">${num("X (0-1)", "x", 0.01, 0, 1)}${num("Y (0-1)", "y", 0.01, 0, 1)}</div>
      ${num("SIZE ×", "size", 0.05, 0.3, 3)}
      <div class="insp-group"><span class="insp-label">ENABLED</span>
        <select data-k="enabled"><option value="true" ${it.enabled?"selected":""}>yes</option>
        <option value="false" ${!it.enabled?"selected":""}>no</option></select></div>
      <button class="insp-btn danger" data-act="del">DELETE TEXT</button>`;
  } else if (sel.type === "sfx") {
    html = `<div class="insp-title">SOUND FX</div>
      <div class="insp-group"><span class="insp-label">TYPE</span>
        <select data-k="name">${SFX_NAMES
          .map(x=>`<option ${it.name===x?"selected":""}>${x}</option>`).join("")}</select></div>
      ${num("AT (s)", "at")}
      ${num("GAIN (dB)", "gain_db", 1, -40, 6)}
      <button class="insp-btn danger" data-act="del">DELETE SFX</button>`;
  } else if (sel.type === "cc") {
    const cs = edl.caption_style;
    html = `<div class="insp-title">CAPTION STYLE</div>
      <div class="insp-group"><span class="insp-label">FONT</span>
        <select data-k="font">${Object.keys(CAPTION_FONTS)
          .map(x=>`<option ${cs.font===x?"selected":""}>${x}</option>`).join("")}</select></div>
      <div class="insp-group"><span class="insp-label">MODE</span>
        <select data-k="mode">${["pop","impact","karaoke"]
          .map(x=>`<option ${cs.mode===x?"selected":""}>${x}</option>`).join("")}</select></div>
      <div class="insp-row">${num("SIZE", "size", 2, 30, 160)}${num("WORDS/LINE", "max_words_per_line", 1, 1, 6)}</div>
      ${num("BOTTOM MARGIN", "margin_v", 10, 60, 800)}
      <div class="insp-group"><span class="insp-label">UPPERCASE</span>
        <select data-k="uppercase"><option value="true" ${cs.uppercase?"selected":""}>yes</option>
        <option value="false" ${!cs.uppercase?"selected":""}>no</option></select></div>
      <div class="insp-row">
        <div class="insp-group"><span class="insp-label">ACTIVE</span>
          <input type="text" data-k="highlight_color" value="${cs.highlight_color}"></div>
        <div class="insp-group"><span class="insp-label">EMPHASIS</span>
          <input type="text" data-k="emphasis_color" value="${cs.emphasis_color}"></div>
      </div>
      <div class="insp-group"><span class="insp-label">SCRIM (BOTTOM GRADIENT)</span>
        <select data-k="__scrim"><option value="true" ${edl.scrim?"selected":""}>on</option>
        <option value="false" ${!edl.scrim?"selected":""}>off</option></select></div>
      <span class="insp-val">applies to all captions</span>`;
  } else if (sel.type === "music") {
    html = `<div class="insp-title">MUSIC BED</div>
      <div class="insp-group"><span class="insp-label">FILE</span>
        <span class="insp-val">${it.file}</span></div>
      <div class="insp-row">${num("ENTERS AT (s)", "at")}${num("TRACK OFFSET (s)", "in_s")}</div>
      <div class="insp-row">${num("FADE IN (s)", "fade_in", 0.1, 0, 5)}${num("FADE OUT (s)", "fade_out", 0.1, 0.2, 6)}</div>
      ${num("GAIN (dB)", "gain_db", 1, -40, 6)}
      ${num("DUCK UNDER VOICE (dB)", "duck_db", 1, -30, 0)}
      <div class="insp-group"><span class="insp-label">ENABLED</span>
        <select data-k="enabled"><option value="true" ${it.enabled?"selected":""}>yes</option>
        <option value="false" ${!it.enabled?"selected":""}>muted</option></select></div>
      <button class="insp-btn danger" data-act="del">REMOVE MUSIC</button>`;
  }
  box.innerHTML = html;

  $$("[data-k]", box).forEach(inp => {
    inp.addEventListener("change", () => {
      snapshot();
      const it2 = item(sel.type, sel.i);
      const k = inp.dataset.k;
      let v = inp.value;
      if (k === "enabled" || k === "uppercase") v = v === "true";
      else if (k === "__scrim") { edl.scrim = v === "true"; afterEdit(); return; }
      else if (inp.type === "number" || inp.type === "range") v = parseFloat(v);
      it2[k] = v;
      if (k === "scale" && it2.x == null) { it2.x = 0.5; it2.y = 0.5; }
      afterEdit();
    });
  });
  $$("[data-act]", box).forEach(btn => btn.addEventListener("click", () => {
    const act = btn.dataset.act;
    snapshot();
    if (act === "del") {
      if (sel.type === "segment") edl.segments.splice(sel.i, 1);
      if (sel.type === "broll") edl.broll.splice(sel.i, 1);
      if (sel.type === "text") edl.texts.splice(sel.i, 1);
      if (sel.type === "sfx") edl.sfx.splice(sel.i, 1);
      if (sel.type === "music") edl.music = null;
      sel = null;
    } else if (act === "segleft" && sel.i > 0) {
      [edl.segments[sel.i - 1], edl.segments[sel.i]] = [edl.segments[sel.i], edl.segments[sel.i - 1]];
      sel.i--;
    } else if (act === "segright" && sel.i < edl.segments.length - 1) {
      [edl.segments[sel.i + 1], edl.segments[sel.i]] = [edl.segments[sel.i], edl.segments[sel.i + 1]];
      sel.i++;
    } else if (act === "split") {
      const starts = segStarts();
      const s = edl.segments[sel.i];
      const local = T - starts[sel.i];
      if (local > 0.2 && local < segDur(s) - 0.2) {
        const right = JSON.parse(JSON.stringify(s));
        right.in_s = s.in_s + local; right.id = s.id + "b"; right.transition = "cut";
        s.out_s = s.in_s + local;
        edl.segments.splice(sel.i + 1, 0, right);
      }
    }
    afterEdit();
  }));
}

/* ========================================================== LAYER PANEL */
function paintLayers() {
  const defs = [
    ["cc", "T2 · CAPTIONS", captionGroups.length],
    ["text", "T1 · TEXT", edl.texts.length + (edl.title ? 1 : 0)],
    ["broll", "V2 · B-ROLL", edl.broll.length],
    ["aroll", "V1 · A-ROLL", edl.segments.length],
    ["music", "A2 · MUSIC", edl.music ? 1 : 0],
    ["sfx", "A3 · SFX", edl.sfx.length],
  ];
  $("#layerList").innerHTML = defs.map(([k, name, n]) => `
    <div class="layer-row">
      <button class="layer-eye ${trackVis[k] === false ? "off" : ""}" data-tv="${k}"
        ${k === "aroll" ? "disabled" : ""}>${k === "aroll" ? "●" : "👁"}</button>
      <span class="layer-name">${name}</span><span class="layer-count">${n}</span>
    </div>`).join("");
  $$("[data-tv]", $("#layerList")).forEach(b => b.addEventListener("click", () => {
    const k = b.dataset.tv;
    trackVis[k] = trackVis[k] === false;
    paintLayers(); paintTimeline();
  }));
  $$("#gradeRow button").forEach(b => {
    b.classList.toggle("on", b.dataset.g === edl.grade);
    b.onclick = () => { snapshot(); edl.grade = b.dataset.g; afterEdit(); };
  });
}

/* ========================================================== MONITOR DRAG */
canvas.addEventListener("pointerdown", (e) => {
  const r = canvas.getBoundingClientRect();
  const mx = (e.clientX - r.left) / r.width * canvas.width;
  const my = (e.clientY - r.top) / r.height * canvas.height;
  // hit-test text slams then pips
  for (let i = edl.texts.length - 1; i >= 0; i--) {
    const t = edl.texts[i];
    if (!t.enabled || T < t.at || T >= t.at + t.duration) continue;
    if (Math.abs(mx - canvas.width * t.x) < canvas.width * 0.3 &&
        Math.abs(my - canvas.height * t.y) < canvas.height * 0.08) {
      return dragOnMonitor(e, r, "text", i);
    }
  }
  for (let i = edl.broll.length - 1; i >= 0; i--) {
    const b = edl.broll[i];
    if (!b.enabled || T < b.at || T >= b.at + b.duration) continue;
    const xf = layerRect(b);
    if (xf.full) continue;
    if (mx >= xf.x && mx <= xf.x + xf.w && my >= xf.y && my <= xf.y + xf.h) {
      return dragOnMonitor(e, r, "broll", i);
    }
  }
});
function dragOnMonitor(e, r, type, i) {
  select(type, i);
  const it = item(type, i);
  if (type === "broll" && it.x == null) { it.x = 0.757; it.y = 0.18; it.scale = it.scale ?? 0.42; }
  const ox = it.x, oy = it.y, sx = e.clientX, sy = e.clientY;
  if (!preDrag) preDrag = JSON.stringify(edl);
  const onMove = (ev) => {
    it.x = Math.max(0, Math.min(1, ox + (ev.clientX - sx) / r.width));
    it.y = Math.max(0, Math.min(1, oy + (ev.clientY - sy) / r.height));
    wake(120);
  };
  const onUp = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    commitDrag();
  };
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

/* ========================================================== TRANSPORT */
$("#playBtn").addEventListener("click", () => setPlaying(!playing));
$("#undoBtn").addEventListener("click", undo);
$("#redoBtn").addEventListener("click", redo);
$("#zoomIn").addEventListener("click", () => { pps = Math.min(200, pps * 1.4); paintTimeline(); });
$("#zoomOut").addEventListener("click", () => { pps = Math.max(8, pps / 1.4); paintTimeline(); });
$("#ruler").addEventListener("pointerdown", (e) => {
  const move = ev => seek(tOf(ev.clientX - $("#tlScroll").getBoundingClientRect().left + $("#tlScroll").scrollLeft));
  move(e);
  const up = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); };
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", up);
});
document.addEventListener("keydown", (e) => {
  if (e.target.matches("input,textarea,select")) return;
  if (e.code === "Space") { e.preventDefault(); setPlaying(!playing); }
  if (e.key === "Delete" || e.key === "Backspace") {
    const btn = $("[data-act='del']"); if (btn) btn.click();
  }
  if (e.ctrlKey && e.key === "z") { e.preventDefault(); undo(); }
  if (e.ctrlKey && (e.key === "y" || (e.shiftKey && e.key === "Z"))) { e.preventDefault(); redo(); }
  if (e.key === "ArrowLeft") seek(T - (e.shiftKey ? 1 : 1 / 30));
  if (e.key === "ArrowRight") seek(T + (e.shiftKey ? 1 : 1 / 30));
});

/* ========================================================== RENDER */
$("#renderBtn").addEventListener("click", async () => {
  const btn = $("#renderBtn");
  btn.disabled = true;
  $("#renderState").textContent = "…";
  await fetch(`/api/projects/${PID}/edl`, { method: "PUT",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(edl) });
  const res = await fetch(`/api/projects/${PID}/render`, { method: "POST" });
  if (!res.ok) { $("#renderState").textContent = "BUSY"; btn.disabled = false; return; }
  clearInterval(renderPoll);
  renderPoll = setInterval(async () => {
    try {
      const p = await (await fetch(`/api/projects/${PID}`)).json();
      const st = p.stages.find(s => s.name === "render");
      $("#renderState").textContent = st.status === "running" ? "RENDERING" : st.status.toUpperCase();
      if (st.status === "done") {
        clearInterval(renderPoll); btn.disabled = false;
        $("#renderState").textContent = "✓";
        const link = $("#outLink");
        link.href = `/api/projects/${PID}/output?t=${Date.now()}`;
        link.classList.remove("hidden");
      } else if (st.status === "error") {
        clearInterval(renderPoll); btn.disabled = false;
        $("#renderState").textContent = "ERROR";
      }
    } catch {}
  }, 1500);
});

/* ========================================================== BOOT */
(async function boot() {
  if (!PID) { document.body.innerHTML = "<p style='padding:40px'>no project id — open from the studio</p>"; return; }
  project = await (await fetch(`/api/projects/${PID}`)).json();
  if (!project.edl) {
    document.body.innerHTML = `<p style="padding:40px;font-family:monospace">
      This project has no edit plan yet — run CUT IT in the studio first.
      <a href="/" style="color:#ff4d00">← back</a></p>`;
    return;
  }
  edl = project.edl;
  $("#edProjName").textContent = project.name;
  // preview at half resolution — 4x less pixel work, render stays full-res
  const pscale = Math.min(1, 960 / Math.max(edl.width, edl.height));
  canvas.width = Math.round(edl.width * pscale);
  canvas.height = Math.round(edl.height * pscale);
  const box = $("#monitorBox");
  if (edl.width > edl.height) box.style.width = "min(100%, 900px)";
  else box.style.height = "100%";
  buildCaptionGroups();
  paintTimeline(); paintLayers(); paintInspector();
  seek(0);
  wake(1500);
  requestAnimationFrame(tick);
})();
