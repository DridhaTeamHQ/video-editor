/* CUTROOM frontend — animations + studio wiring */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

/* ------------------------------------------------ timecode tickers ----- */
const FPS = 30;
const bootTime = performance.now();
function tcString(ms) {
  const totalF = Math.floor((ms / 1000) * FPS);
  const f = totalF % FPS;
  const s = Math.floor(totalF / FPS) % 60;
  const m = Math.floor(totalF / FPS / 60) % 60;
  const h = Math.floor(totalF / FPS / 3600);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(h)}:${p(m)}:${p(s)}:${p(f)}`;
}
function tickTc() {
  const t = tcString(performance.now() - bootTime);
  const a = $("#tc"); if (a) a.textContent = t;
  const b = $("#studioTc"); if (b) b.textContent = t;
  requestAnimationFrame(tickTc);
}
requestAnimationFrame(tickTc);

/* playhead timecode follows the scrub animation */
const playheadTc = $("#playheadTc");
if (playheadTc) {
  setInterval(() => {
    playheadTc.textContent = tcString((performance.now() * 4) % 600000);
  }, 80);
}

/* ----------------------------------------------------- hero extras ----- */
/* voice waveform bars */
const waveLane = $("#waveLane");
if (waveLane) {
  for (let i = 0; i < 120; i++) {
    const bar = document.createElement("i");
    const h = 18 + Math.round(58 * Math.abs(Math.sin(i * 0.55) * Math.cos(i * 0.13)));
    bar.style.height = h + "%";
    bar.style.animationDelay = (i * 0.045) % 1.6 + "s";
    waveLane.appendChild(bar);
  }
}
/* caption tick marks */
const ccLane = $("#ccLane");
if (ccLane) {
  for (let i = 0; i < 64; i++) {
    const t = document.createElement("i");
    t.style.left = 1 + i * 1.55 + Math.random() * 0.5 + "%";
    ccLane.appendChild(t);
  }
}
/* marquee */
const marquee = $("#marqueeInner");
if (marquee) {
  const items = ["CUTS ON BREATHS", "B-ROLL ON BEATS", "WORD-POP CAPTIONS",
    "AUTO COLOR MATCH", "MUSIC DUCKING", "−14 LUFS", "EDL EXPORT", "SELF-REVIEW LOOP"];
  marquee.innerHTML = Array(4).fill(
    items.map((x) => `<span>${x}</span><b>✂</b>`).join("")).join("");
}

/* ---------------------------------------------------- scroll reveal ---- */
const io = new IntersectionObserver((entries) => {
  for (const e of entries) if (e.isIntersecting) {
    e.target.classList.add("in");
    io.unobserve(e.target);
  }
}, { threshold: 0.12 });
$$(".reveal").forEach((el) => io.observe(el));

/* stat counters */
const statIo = new IntersectionObserver((entries) => {
  for (const e of entries) {
    if (!e.isIntersecting) continue;
    statIo.unobserve(e.target);
    const el = e.target;
    const target = parseFloat(el.dataset.count);
    const prefix = el.dataset.prefix || "";
    const suffix = el.dataset.suffix || "";
    const dec = (el.dataset.count.split(".")[1] || "").length;
    const t0 = performance.now();
    (function step(now) {
      const k = Math.min(1, (now - t0) / 1200);
      const v = (target * (1 - Math.pow(1 - k, 3))).toFixed(dec);
      el.textContent = prefix + v + suffix;
      if (k < 1) requestAnimationFrame(step);
    })(t0);
  }
}, { threshold: 0.5 });
$$(".stat-num").forEach((el) => statIo.observe(el));

/* ----------------------------------------------------- view switch ----- */
const landing = $("#landing");
const studio = $("#studio");
function showStudio() {
  landing.classList.add("hidden");
  studio.classList.remove("hidden");
  $$("#studio .reveal").forEach((el) => el.classList.add("in"));
  window.scrollTo({ top: 0 });
  populateProjects();
  ensureProject();
}
function showHome() {
  studio.classList.add("hidden");
  landing.classList.remove("hidden");
  window.scrollTo({ top: 0 });
}
$("#openStudio").addEventListener("click", showStudio);
$("#openStudio2").addEventListener("click", showStudio);
$$("[data-nav='home']").forEach((el) =>
  el.addEventListener("click", (ev) => {
    if (el.tagName === "BUTTON") { ev.preventDefault(); showHome(); }
  }));

/* -------------------------------------------------------- API layer ---- */
const api = {
  async create(name) {
    const fd = new FormData(); fd.append("name", name);
    return (await fetch("/api/projects", { method: "POST", body: fd })).json();
  },
  async get(pid) { return (await fetch(`/api/projects/${pid}`)).json(); },
  async upload(pid, role, file, prompt = "") {
    const fd = new FormData();
    fd.append("role", role); fd.append("prompt", prompt); fd.append("file", file);
    return (await fetch(`/api/projects/${pid}/clips`, { method: "POST", body: fd })).json();
  },
  async del(pid, filename) {
    return (await fetch(`/api/projects/${pid}/clips/${filename}`, { method: "DELETE" })).json();
  },
  async script(pid, script) {
    return (await fetch(`/api/projects/${pid}/script`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ script }) })).json();
  },
  async prompt(pid, filename, prompt) {
    return (await fetch(`/api/projects/${pid}/prompt`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename, prompt }) })).json();
  },
  async run(pid) {
    return (await fetch(`/api/projects/${pid}/run`, { method: "POST" })).json();
  },
  async status() { return (await fetch("/api/status")).json(); },
  async setKey(key) {
    return (await fetch("/api/key", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }) })).json();
  },
};

/* ------------------------------------------------------ studio state --- */
let project = null;
let polling = null;

async function ensureProject() {
  if (project) return project;
  project = await api.create($("#projName").value || "UNTITLED_EDIT_01");
  populateProjects();
  return project;
}

/* ---- open existing projects ---- */
async function populateProjects() {
  try {
    const list = await (await fetch("/api/projects")).json();
    const sel = $("#projPicker");
    const cur = project?.id || "";
    sel.innerHTML = `<option value="">OPEN PROJECT…</option>` + list.map(p =>
      `<option value="${p.id}" ${p.id === cur ? "selected" : ""}>
        ${p.name} · ${p.clips.length} clips${p.output ? " · ✓" : ""}</option>`).join("");
  } catch { /* server down — retried on next open */ }
}

function loadProject(p) {
  project = p;
  $("#projName").value = p.name;
  $("#script").value = p.script || "";
  renderClips();
  $$("#aspectOpts .aspect-btn").forEach(b =>
    b.classList.toggle("on", b.dataset.aspect === (p.aspect || "auto")));
  paintStages();
  const anyRunning = p.stages.some(s => s.status === "running");
  const v = $("#outVideo");
  if (p.output) {
    showOutput();
  } else {
    v.classList.add("hidden"); v.removeAttribute("src"); v.dataset.loaded = "";
    $("#previewEmpty").classList.remove("hidden");
    $("#previewActions").classList.add("hidden");
  }
  if (anyRunning) {
    $("#consoleState").textContent = "RUNNING";
    $("#consoleState").style.color = "var(--accent)";
    startPolling();
  } else {
    $("#consoleState").textContent = "IDLE";
    $("#consoleState").style.color = "";
    unlockRunBtn();
  }
}

$("#projPicker").addEventListener("change", async () => {
  const id = $("#projPicker").value;
  if (!id) return;
  try {
    loadProject(await api.get(id));
  } catch { flashConsole("could not load project — is the server up?"); }
});

/* dropzones */
function wireDrop(dropEl, listEl) {
  const role = dropEl.dataset.role;
  const input = document.createElement("input");
  input.type = "file"; input.multiple = role === "aroll" || role === "broll";
  input.accept = role === "music" ? "audio/*" : "video/*";
  dropEl.addEventListener("click", () => input.click());
  input.addEventListener("change", () => handleFiles(input.files, role, listEl));
  ["dragover", "dragenter"].forEach((ev) =>
    dropEl.addEventListener(ev, (e) => { e.preventDefault(); dropEl.classList.add("over"); }));
  ["dragleave", "drop"].forEach((ev) =>
    dropEl.addEventListener(ev, (e) => { e.preventDefault(); dropEl.classList.remove("over"); }));
  dropEl.addEventListener("drop", (e) => handleFiles(e.dataTransfer.files, role, listEl));
}

async function handleFiles(files, role, listEl) {
  await ensureProject();
  for (const file of files) {
    const card = clipCard(file.name + "  · uploading…", "", role, true);
    listEl.appendChild(card);
    try {
      project = await api.upload(project.id, role, file);
      renderClips();
    } catch {
      flashConsole(`upload of ${file.name} failed — check the server and retry`);
    }
    card.remove();
  }
}

function clipCard(name, prompt, role, uploading = false) {
  const div = document.createElement("div");
  div.className = "clip";
  div.innerHTML = `
    <div class="clip-row">
      <span class="clip-name">${name}</span>
      ${uploading ? "" : `<button class="clip-del" title="remove">✕</button>`}
    </div>
    ${role === "music" || role === "styleref" || uploading ? "" :
      `<textarea class="clip-prompt" placeholder="Generation prompt for this clip (shot notes for the editor)…">${prompt}</textarea>`}
  `;
  return div;
}

function renderClips() {
  if (!project) return;
  const lists = { aroll: $("#listAroll"), broll: $("#listBroll"),
                  music: $("#listMusic"), styleref: $("#listStyle") };
  Object.values(lists).forEach((el) => (el.innerHTML = ""));
  for (const clip of project.clips) {
    const card = clipCard(clip.filename, clip.prompt || "", clip.role);
    const del = $(".clip-del", card);
    if (del) del.addEventListener("click", async () => {
      project = await api.del(project.id, clip.filename);
      renderClips();
    });
    const ta = $(".clip-prompt", card);
    if (ta) {
      let t;
      ta.addEventListener("input", () => {
        clearTimeout(t);
        t = setTimeout(() => api.prompt(project.id, clip.filename, ta.value), 600);
      });
    }
    lists[clip.role].appendChild(card);
  }
}

wireDrop($("#dropAroll"), $("#listAroll"));
wireDrop($("#dropBroll"), $("#listBroll"));
wireDrop($("#dropMusic"), $("#listMusic"));
wireDrop($("#dropStyle"), $("#listStyle"));

/* aspect ratio selector */
$$("#aspectOpts .aspect-btn").forEach((btn) =>
  btn.addEventListener("click", async () => {
    $$("#aspectOpts .aspect-btn").forEach((b) => b.classList.remove("on"));
    btn.classList.add("on");
    await ensureProject();
    await fetch(`/api/projects/${project.id}/settings`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ aspect: btn.dataset.aspect }) });
  }));

/* script autosave */
let scriptTimer;
$("#script").addEventListener("input", async () => {
  clearTimeout(scriptTimer);
  scriptTimer = setTimeout(async () => {
    try {
      await ensureProject();
      await api.script(project.id, $("#script").value);
    } catch { flashConsole("script not saved — server unreachable"); }
  }, 700);
});

/* ------------------------------------------------------ run + poll ----- */
$("#runBtn").addEventListener("click", async () => {
  const btn = $("#runBtn");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.style.opacity = "0.45";
  btn.firstChild.textContent = "CUTTING… ";
  try {
    await ensureProject();
    await api.script(project.id, $("#script").value);
    const res = await api.run(project.id);
    if (res.detail && !String(res.detail).includes("already")) {
      flashConsole(res.detail);
      unlockRunBtn();
      return;
    }
    $("#consoleState").textContent = "RUNNING";
    $("#consoleState").style.color = "var(--accent)";
    startPolling();
  } catch {
    flashConsole("server unreachable — make sure CUTROOM is running on :8765");
    unlockRunBtn();
  }
});

function unlockRunBtn() {
  const btn = $("#runBtn");
  btn.disabled = false;
  btn.style.opacity = "";
  btn.firstChild.textContent = "CUT IT ";
}

function flashConsole(msg) {
  const note = $("#consoleNote");
  note.textContent = msg;
  note.style.color = "var(--accent)";
  setTimeout(() => (note.style.color = ""), 2500);
}

function startPolling() {
  clearInterval(polling);
  polling = setInterval(async () => {
    try {
      project = await api.get(project.id);
    } catch {
      $("#consoleState").textContent = "RECONNECTING…";
      return; // server briefly unreachable — keep polling
    }
    $("#consoleState").textContent = "RUNNING";
    paintStages();
    const done = project.stages.every((s) =>
      ["done", "skipped", "error"].includes(s.status));
    const anyError = project.stages.some((s) => s.status === "error") || project.error;
    if (project.output) showOutput();
    if (done || anyError) {
      clearInterval(polling);
      $("#consoleState").textContent = anyError ? "ERROR" : "COMPLETE";
      $("#consoleState").style.color = anyError ? "#d3382c" : "var(--ok)";
      if (anyError) flashConsole(project.error || "render error — check console");
      unlockRunBtn();
    }
  }, 1500);
}

function paintStages() {
  for (const s of project.stages) {
    const el = $(`.rail-stage[data-stage='${s.name}']`);
    if (!el) continue;
    el.className = "rail-stage " + s.status;
    $("[data-detail]", el).textContent = s.detail || "";
  }
}

function showOutput() {
  const video = $("#outVideo");
  const url = `/api/projects/${project.id}/output?t=${Date.now()}`;
  if (video.dataset.loaded !== project.output) {
    video.src = url;
    video.dataset.loaded = project.output;
    video.classList.remove("hidden");
    $("#previewEmpty").classList.add("hidden");
    $("#previewActions").classList.remove("hidden");
    $("#downloadBtn").href = url;
    $("#editorBtn").href = `/editor.html?p=${project.id}`;
    $("#outMeta").textContent = "final.mp4 · −14 LUFS";
  }
}

/* EDL viewer */
$("#edlBtn").addEventListener("click", () => {
  $("#edlPre").textContent = JSON.stringify(project?.edl ?? {}, null, 2);
  $("#edlModal").classList.remove("hidden");
});
$("#edlClose").addEventListener("click", () => $("#edlModal").classList.add("hidden"));

/* ------------------------------------------------------- key modal ----- */
const keyModal = $("#keyModal");
$("#keyChip").addEventListener("click", () => keyModal.classList.remove("hidden"));
$("#keyCancel").addEventListener("click", () => keyModal.classList.add("hidden"));
$("#keySave").addEventListener("click", async () => {
  const key = $("#keyInput").value.trim();
  if (!key) return;
  await api.setKey(key);
  keyModal.classList.add("hidden");
  refreshStatus();
});
keyModal.addEventListener("click", (e) => {
  if (e.target === keyModal) keyModal.classList.add("hidden");
});

async function refreshStatus() {
  try {
    const s = await api.status();
    $("#keyDot").classList.toggle("on", s.has_key);
    $("#keyLabel").textContent = s.has_key ? "BRAIN ONLINE" : "NO BRAIN KEY";
    $("#consoleNote").textContent = s.has_key
      ? "Brain online — Gemini will watch every clip and plan the edit."
      : "Brain key not set — the editor will run a deterministic fallback edit. Add your Gemini key for the full brain.";
  } catch { /* server not up yet */ }
}
refreshStatus();
