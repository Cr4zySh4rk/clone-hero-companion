/* Auto-chart: make Clone Hero charts from an audio file, a song link, a song search or a song in the library.
   It adds its own nav button and page (loaded after app.js). */
(() => {
"use strict";
const { api, toast, ask, esc, fmtLen, dn, show, pollJobs, openSong, addPage } = window.CHC;
const tr = (k, v) => I18N.t(k, v);
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const DIFFS = ["easy", "medium", "hard", "expert"];
const PARTS = ["guitar", "bass", "drums", "rhythm"];
const EXTS = ".mp3,.ogg,.opus,.wav,.flac,.m4a";

const ac = { src: "file", file: null, track: null, song: null, info: null, songs: [], cells: {}, output: "copy", busy: false,
  results: [], picks: new Set(), states: new Map(), searched: false };
let seen = null, lastJobs = [];

/* ------------------------------------------------------------ markup */
const nav = document.createElement("button");
nav.dataset.view = "autochart";
nav.innerHTML = `<span class="lbl" data-i18n="nav.autochart"></span>`;
$('#nav button[data-view="spotify"]').after(nav);

const check = (group, value, label, on) =>
  `<label class="ac-check"><input type="checkbox" data-${group}="${value}"${on ? " checked" : ""}> <span data-i18n="${label}"></span></label>`;
const field = (id, label) => `<label class="ac-field"><span data-i18n="${label}"></span><input type="text" id="${id}" autocomplete="off"></label>`;
const view = document.createElement("section");
view.className = "view";
view.id = "view-autochart";
view.innerHTML = `
  <header class="bar">
    <h2 data-i18n="ac.title"></h2>
    <div class="seg" id="acSrc">
      <button data-src="file" class="on" data-i18n="ac.src.file"></button>
      <button data-src="link" data-i18n="ac.src.link"></button>
      <button data-src="search" data-i18n="ac.src.search"></button>
      <button data-src="library" data-i18n="ac.src.library"></button>
    </div>
  </header>
  <div class="ac-body">
    <p class="hint" data-i18n="ac.intro"></p>
    <section class="ac-card" data-panel="file">
      <div class="ac-drop" id="acDrop">
        <span data-i18n="ac.drop"></span>
        <button id="acPick" data-i18n="ac.choose"></button>
        <input type="file" id="acFileIn" accept="${EXTS}" hidden>
        <b id="acFileName"></b>
      </div>
    </section>
    <section class="ac-card" data-panel="link" hidden>
      <div class="ac-row">
        <input type="url" id="acUrl" data-i18n-placeholder="ac.link_ph" data-i18n-aria="ac.link_ph" autocomplete="off">
        <button id="acLookup" data-i18n="ac.lookup"></button>
      </div>
      <p class="hint" data-i18n="ac.link_hint"></p>
    </section>
    <section class="ac-card" data-panel="search" hidden>
      <div class="ac-row">
        <input type="search" id="acQuery" data-i18n-placeholder="ac.search_song_ph" data-i18n-aria="ac.search_song_ph" autocomplete="off">
        <button id="acFind" data-i18n="ac.search_go"></button>
      </div>
      <p class="hint" data-i18n="ac.search_hint"></p>
      <p class="hint" id="acFound" role="status" hidden></p>
      <div class="ac-results" id="acResults"></div>
      <div class="fr-selbar" id="acSelBar" hidden><b id="acSelCount"></b><button class="primary" id="acSelGo" data-i18n="ac.chart_selected"></button></div>
    </section>
    <section class="ac-card" data-panel="file link" id="acMeta" hidden>
      <div class="ac-meta">
        <div class="ac-art" id="acArt" hidden></div>
        <div class="ac-fields">${field("acArtist", "ac.artist")}${field("acTitle", "ac.name")}${field("acAlbum", "ac.album")}</div>
      </div>
    </section>
    <section class="ac-card" data-panel="library" hidden>
      <input type="search" id="acSearch" data-i18n-placeholder="ac.search_ph" autocomplete="off">
      <div class="ac-list" id="acList"></div>
    </section>
    <section class="ac-card" data-panel="library" id="acSong" hidden></section>
    <section class="ac-card" data-panel="file link search">
      <h3 data-i18n="ac.instruments"></h3>
      <div class="ac-checks">${check("inst", "guitar", "ac.inst.guitar", true)}${check("inst", "bass", "ac.inst.bass", true)}
        ${check("inst", "drums", "ac.inst.drums", true)}${check("inst", "rhythm", "ac.inst.split", false)}</div>
      <h3 data-i18n="ac.difficulties"></h3>
      <div class="ac-checks">${DIFFS.map((d) => check("diff", d, "diff." + d, true)).join("")}</div>
    </section>
    <section class="ac-card">
      <div data-panel="library" class="ac-output" hidden>
        <h3 data-i18n="ac.output"></h3>
        <label class="ac-check"><input type="radio" name="acOut" value="copy" checked> <span data-i18n="ac.output.copy"></span></label>
        <label class="ac-check"><input type="radio" name="acOut" value="inplace"> <span data-i18n="ac.output.inplace"></span></label>
        <p class="ac-warn" id="acWarn" data-i18n="ac.output.warn" hidden></p>
      </div>
      <label class="ac-check"><input type="checkbox" id="acProcess" checked> <span data-i18n="charts.then_process"></span></label>
      <div class="ac-row"><button class="primary" id="acGo" data-i18n="ac.generate"></button><span class="hint" data-i18n="ac.slow"></span></div>
    </section>
    <div class="ac-jobs" id="acJobs"></div>
  </div>`;
$("#view-spotify").after(view);
I18N.apply(view); I18N.apply(nav);

/* ------------------------------------------------------------ source */
function panels() {
  $$("[data-panel]", view).forEach((el) => {
    let on = el.dataset.panel.split(" ").includes(ac.src);
    if (el.id === "acMeta") on = on && !!(ac.src === "file" ? ac.file : ac.track);       // never for the search
    if (el.id === "acSong") on = on && !!ac.song;
    el.hidden = !on;
  });
  $$("#acSrc button").forEach((b) => b.classList.toggle("on", b.dataset.src === ac.src));
  const ready = ac.src === "file" ? !!ac.file : ac.src === "link" ? !!ac.track : ac.src === "search" ? ac.picks.size > 0
    : !!(ac.info && PARTS.some((p) => ac.cells[p]?.size));
  $("#acGo").disabled = ac.busy || !ready;
  $("#acGo").textContent = tr(ac.src === "search" ? "ac.chart_selected" : "ac.generate");
  $("#acSelBar").hidden = !ac.picks.size;
  $("#acSelCount").textContent = tr("ac.selected", { count: ac.picks.size });
  $("#acSelGo").disabled = ac.busy;
}
function fill(meta) {
  $("#acArtist").value = meta.artist || ""; $("#acTitle").value = meta.title || ""; $("#acAlbum").value = meta.album || "";
  const art = $("#acArt");
  art.hidden = !meta.artUrl;
  art.style.backgroundImage = meta.artUrl ? `url("${encodeURI(meta.artUrl)}")` : "";
}
function showSource(src) {
  ac.src = src;
  if (src === "file" && ac.file) fill(ac.file);
  if (src === "link" && ac.track) fill(ac.track);
  if (src === "library") loadSongs();
  panels();
}
$("#acSrc").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) showSource(b.dataset.src); });
// what was typed belongs to the current source
$("#acMeta").addEventListener("input", () => {
  const m = ac.src === "file" ? ac.file : ac.track;
  if (m) Object.assign(m, { artist: $("#acArtist").value, title: $("#acTitle").value, album: $("#acAlbum").value });
});

/* audio file: native picker, the browser's, or drag and drop */
function useFile(f) {
  ac.file = f; fill(f);
  $("#acFileName").textContent = f.name;
  panels();
}
async function upload(file) {
  if (!file) return;
  if (!EXTS.split(",").some((x) => file.name.toLowerCase().endsWith(x))) return toast(tr("ac.err.not_audio"), 5000);
  $("#acFileName").textContent = tr("ac.reading", { name: file.name });
  try {
    const r = await fetch(`/api/autochart/upload?name=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
    const d = await r.json();
    if (!r.ok) throw new Error(d.message || d.error);
    useFile(d);
  } catch (e) { $("#acFileName").textContent = ac.file?.name || ""; toast(e.message, 6000); }
}
$("#acPick").onclick = async () => {
  try {
    const d = await api("/api/autochart/pick", {});
    if (!d.native) $("#acFileIn").click();
    else if (d.path) useFile(d);
  } catch (e) { toast(e.message, 5000); }
};
$("#acFileIn").onchange = (e) => { upload(e.target.files[0]); e.target.value = ""; };
view.addEventListener("dragover", (e) => { e.preventDefault(); $("#acDrop").classList.add("over"); });
view.addEventListener("dragleave", (e) => { if (!view.contains(e.relatedTarget)) $("#acDrop").classList.remove("over"); });
view.addEventListener("drop", (e) => {
  e.preventDefault(); $("#acDrop").classList.remove("over");
  if (!e.dataTransfer.files.length) return;
  showSource("file"); upload(e.dataTransfer.files[0]);
});

/* a pasted song link: Spotify, Apple Music, YouTube Music or YouTube */
async function lookup() {
  const url = $("#acUrl").value.trim();
  if (!url) return;
  $("#acLookup").disabled = true;
  $("#acLookup").textContent = tr("common.loading");
  try {
    ac.track = { ...(await api("/api/autochart/link", { url })), url };
    fill(ac.track);
  } catch (e) { ac.track = null; toast(e.message, 6000); }
  $("#acLookup").disabled = false;
  $("#acLookup").textContent = tr("ac.lookup");
  panels();
}
$("#acLookup").onclick = lookup;
$("#acUrl").addEventListener("keydown", (e) => { if (e.key === "Enter") lookup(); });

/* ------------------------------------------------------------ song search */
let searchNo = 0, foundNote = null, drawn = "";
const BUSY = ["queued", "charting"];
function note(text, warn) {
  foundNote = text ? { text, warn } : null;
  const el = $("#acFound");
  el.hidden = !text;
  el.className = warn ? "ac-warn" : "hint";
  el.textContent = text || "";
}
async function search() {
  const term = $("#acQuery").value.trim();
  if (!term) return;
  const no = ++searchNo;
  note(tr("common.loading"));
  let results = [], error = "";
  try { results = (await api("/api/autochart/search", { term })).results; } catch (e) { error = e.message; }
  if (no !== searchNo) return;          // a newer search is on its way
  ac.results = results; ac.picks.clear(); ac.searched = !error;
  note(error || (results.length ? "" : tr("ac.no_results")), !!error);
  renderResults(); panels();
}
$("#acFind").onclick = search;
$("#acQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") search(); });
function cardState(id) {
  const st = ac.states.get(id);
  if (!st) return "";
  return `<div class="tags"><span class="pill ${st.state === "done" ? "ok" : st.state === "failed" ? "low" : "mid"}" title="${esc(st.error || "")}">${esc(tr("ac.state." + st.state))}</span></div>`
    + (st.state === "done" && st.output ? `<button data-open="${esc(st.output)}">${esc(tr("ac.open"))}</button>` : "")
    + (st.state === "failed" && st.error ? `<span class="ac-why">${esc(st.error)}</span>` : "");
}
function renderResults() {
  drawn = JSON.stringify([...ac.states]);
  $("#acResults").innerHTML = ac.results.map((s) => {
    const busy = BUSY.includes(ac.states.get(s.id)?.state), on = ac.picks.has(s.id);
    return `<div class="card${on ? " sel" : ""}" data-id="${esc(s.id)}">
      <div class="art"${s.thumb ? ` style="background-image:url('${esc(encodeURI(s.thumb))}')"` : ""}></div>
      <input type="checkbox" class="chk" aria-label="${esc(s.artist + " - " + s.title)}"${on ? " checked" : ""}${busy ? " disabled" : ""}>
      <div class="body"><b>${esc(s.title)}</b><span>${esc(s.artist)}</span><span>${esc(s.album)}</span>
        <span>${esc([s.year, fmtLen(s.duration)].filter(Boolean).join(" · "))}</span>${cardState(s.id)}</div></div>`;
  }).join("");
}
$("#acResults").addEventListener("click", (e) => {
  const open = e.target.closest("[data-open]");
  if (open) return openSong(open.dataset.open);
  const card = e.target.closest(".card");
  if (!card) return;
  const id = card.dataset.id, box = $(".chk", card);
  if (box.disabled) return;
  if (e.target !== box) box.checked = !box.checked;
  box.checked ? ac.picks.add(id) : ac.picks.delete(id);
  card.classList.toggle("sel", box.checked);
  panels();
});
/* the cards follow their jobs; a card keeps its last state after the job list is cleared */
function trackCards() {
  for (const st of ac.states.values()) {
    const j = lastJobs.find((x) => x.id === st.job);
    if (!j) continue;
    st.state = j.status === "done" ? "done" : j.status === "failed" ? "failed" : j.status === "running" ? "charting"
      : j.status === "cancelled" ? "" : "queued";
    st.output = j.output; st.error = j.error;
  }
  for (const [id, st] of ac.states) if (!st.state) ac.states.delete(id);
  if (JSON.stringify([...ac.states]) !== drawn) renderResults();
}

/* ------------------------------------------------------------ a song from the library */
async function loadSongs() {
  try { ac.songs = (await api("/api/library")).songs.filter((s) => !s.disabled); } catch (e) { toast(e.message, 5000); }
  renderList();
}
function renderList() {
  const terms = $("#acSearch").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const hits = ac.songs.filter((s) => { const hay = `${s.name} ${s.artist} ${s.album} ${s.charter}`.toLowerCase(); return terms.every((t) => hay.includes(t)); })
    .sort((a, b) => a.artist.localeCompare(b.artist) || a.name.localeCompare(b.name));
  $("#acList").innerHTML = hits.slice(0, 60).map((s) => `<button class="ac-hit${ac.song === s.id ? " on" : ""}" data-id="${esc(s.id)}">
      <b class="ellipsis">${esc(s.name)}</b><span class="ellipsis">${esc(s.artist)}${s.charter ? " · " + esc(s.charter) : ""}</span></button>`).join("")
    + (hits.length > 60 ? `<p class="hint">${esc(tr("ac.more", { count: hits.length - 60 }))}</p>` : "")
    || `<p class="hint">${esc(tr(ac.songs.length ? "lib.empty.nomatch" : "lib.empty.nosongs"))}</p>`;
}
$("#acSearch").addEventListener("input", renderList);
$("#acList").addEventListener("click", (e) => { const b = e.target.closest(".ac-hit"); if (b) chooseSong(b.dataset.id); });
async function chooseSong(id) {
  ac.song = id; ac.info = null; ac.cells = {};
  renderList();
  $("#acSong").innerHTML = `<p class="hint">${esc(tr("common.loading"))}</p>`;
  panels();
  try {
    const info = await api(`/api/autochart/song/${encodeURIComponent(id)}`);
    if (ac.song !== id) return;
    ac.info = info;
    for (const p of PARTS) ac.cells[p] = new Set(p === "rhythm" ? [] : DIFFS.filter((d) => canMake(p, d)));    // everything missing, rhythm on request
    renderGrid();
  } catch (e) { if (ac.song === id) $("#acSong").innerHTML = `<p class="ac-warn">${esc(e.message)}</p>`; }
  panels();
}
/* A missing cell can be made from a higher difficulty of the same instrument, or from the song's audio. */
function canMake(part, diff) {
  const have = ac.info.parts[part];
  if (have.includes(diff)) return false;
  // the rhythm guitar is woven from the lead and bass charts: no audio needed when the song has both
  const woven = part === "rhythm" && ["guitar", "bass"].every((p) => ac.info.parts[p].includes("expert"));
  return ac.info.hasAudio || woven || have.some((d) => DIFFS.indexOf(d) > DIFFS.indexOf(diff));
}
const partName = (p) => tr("ac.inst." + p);
function renderGrid() {
  const info = ac.info;
  if (!info) return;
  const cell = (p, d) => {
    const label = `${partName(p)}, ${dn(d)}`;
    if (info.parts[p].includes(d)) return `<td><span class="ac-has" role="img" title="${esc(tr("ac.has"))}" aria-label="${esc(label + ": " + tr("ac.has"))}">✓</span></td>`;
    return `<td><input type="checkbox" data-p="${p}" data-d="${d}" aria-label="${esc(label)}"${ac.cells[p].has(d) ? " checked" : ""}${canMake(p, d) ? "" : " disabled"}></td>`;
  };
  $("#acSong").innerHTML = `<div class="ac-songhead">${info.hasArt ? `<div class="ac-art" style="background-image:url('/media/art/${esc(info.id)}')"></div>` : ""}
      <div><h3>${esc(info.name)}</h3><p class="hint">${esc(info.artist)}${info.sng ? " · .sng" : ""}</p></div></div>
    <table class="ac-grid"><thead><tr><th></th>${DIFFS.map((d) => `<th title="${esc(dn(d))}"><span class="full">${esc(dn(d))}</span><span class="short">${esc(tr("diff.letter." + d))}</span></th>`).join("")}</tr></thead>
    <tbody>${PARTS.map((p) => `<tr><th><button class="ghost" data-row="${p}" title="${esc(tr("ac.row_tip"))}">${esc(partName(p))}</button></th>${DIFFS.map((d) => cell(p, d)).join("")}</tr>`).join("")}</tbody></table>
    <p class="hint">${esc(tr("ac.grid_hint"))}</p>${info.hasAudio ? "" : `<p class="ac-warn">${esc(tr("ac.err.no_audio"))}</p>`}`;
}
$("#acSong").addEventListener("change", (e) => {
  const c = e.target.closest("input[data-p]"); if (!c) return;
  c.checked ? ac.cells[c.dataset.p].add(c.dataset.d) : ac.cells[c.dataset.p].delete(c.dataset.d);
  panels();
});
$("#acSong").addEventListener("click", (e) => {
  const b = e.target.closest("[data-row]"); if (!b) return;
  const p = b.dataset.row, can = DIFFS.filter((d) => canMake(p, d));
  const all = can.every((d) => ac.cells[p].has(d));
  ac.cells[p] = new Set(all ? [] : can);
  renderGrid(); panels();
});
view.addEventListener("change", (e) => {
  if (e.target.name !== "acOut") return;
  ac.output = e.target.value;
  $("#acWarn").hidden = ac.output !== "inplace";
});

/* "then add video, lyrics and metadata": ticked unless it was unticked before (kept with the app's settings) */
api("/api/settings").then((d) => { $("#acProcess").checked = d.settings.autochart_process !== false; }).catch(() => {});
$("#acProcess").addEventListener("change", (e) => {
  api("/api/settings", { settings: { autochart_process: e.target.checked } }).catch((err) => toast(err.message, 5000));
});

/* ------------------------------------------------------------ start */
function request() {
  const process = $("#acProcess").checked;
  if (ac.src === "library") {
    const cells = Object.fromEntries(PARTS.map((p) => [p, [...(ac.cells[p] || [])]]));
    return { source: "library", id: ac.song, cells, output: ac.output, process };
  }
  const picked = (g) => $$(`input[data-${g}]`, view).filter((c) => c.checked).map((c) => c.dataset[g]);
  const options = { instruments: picked("inst"), difficulties: picked("diff"), process };
  if (ac.src === "search") {
    return { songs: ac.results.filter((s) => ac.picks.has(s.id))
      .map(({ id, artist, title, album, artUrl, duration }) => ({ id, artist, title, album, artUrl, duration })), ...options };
  }
  const meta = { artist: $("#acArtist").value.trim(), title: $("#acTitle").value.trim(), album: $("#acAlbum").value.trim() };
  if (ac.src === "file") return { source: "file", ...meta, path: ac.file.path, ...options };
  const t = ac.track;
  return { source: t.kind, ...meta, url: t.url, artUrl: t.artUrl, duration: t.duration, videoId: t.videoId, ...options };
}
async function go() {
  const batch = ac.src === "search", path = batch ? "/api/autochart/batch" : "/api/autochart/start";
  const body = request();
  if (body.output === "inplace"
      && !(await ask({ title: tr("ac.inplace_title"), text: tr("ac.output.warn"), ok: tr("ac.inplace_ok"), danger: true }))) return;
  ac.busy = true; panels();
  try {
    let r = await api(path, body);
    if (r.needModel) {
      const ok = await ask({ title: tr("ac.model_title", { mb: Math.round(r.size / 1e6) }), text: tr("ac.model_text"), ok: tr("ac.model_ok") });
      r = ok ? await api(path, { ...body, downloadModel: true }) : null;
    } else if (r.offerModel) {      // asked once: the older model keeps working
      const ok = await ask({ title: tr("ac.upgrade_title", { mb: Math.round(r.size / 1e6) }), text: tr("ac.upgrade_text"), ok: tr("ac.model_ok"), cancel: tr("ac.upgrade_keep") });
      r = await api(path, { ...body, [ok ? "downloadModel" : "keepModel"]: true });
    }
    if (r && batch) {
      for (const [id, job] of Object.entries(r.jobs)) { ac.states.set(id, { job, state: "queued" }); ac.picks.delete(id); }
      renderResults();
    }
    if (r) { toast(batch ? tr("toast.queued", { count: Object.keys(r.jobs).length }) : tr("toast.queued_one")); await pollJobs(true); }
  } catch (e) { toast(e.message, 6000); }
  ac.busy = false; panels();
}
$("#acGo").onclick = go;
$("#acSelGo").onclick = go;
/* Lead + Rhythm includes the lead guitar */
view.addEventListener("change", (e) => {
  const lead = $('input[data-inst="guitar"]', view), split = $('input[data-inst="rhythm"]', view);
  if (e.target === split && split.checked) lead.checked = true;
  if (e.target === lead && !lead.checked) split.checked = false;
});

/* ------------------------------------------------------------ progress and results */
const ACTIVE = ["queued", "running", "waiting"];
function addMedia(id) {
  api("/api/jobs", { ids: [id], kind: "media", options: { video: true, lyrics: true, force: false } })
    .then(() => { toast(tr("toast.queued_one")); pollJobs(true); }).catch((e) => toast(e.message, 5000));
}
function renderJobList() {
  let finishedShown = 0;          // everything still going, and the last five that finished
  const jobs = [...lastJobs].sort((a, b) => b.created - a.created).filter((j) => ACTIVE.includes(j.status) || finishedShown++ < 5);
  $("#acJobs").innerHTML = jobs.map((j) => `<div class="ac-job ${j.status}">
      <div><b>${esc(j.title)}</b><span>${esc(j.error || (j.status === "done" ? j.result : j.step) || tr("job.status." + j.status))}</span></div>
      <div class="ac-jobbtns">${ACTIVE.includes(j.status) ? `<button data-cancel="${esc(j.id)}">${esc(tr("jobs.cancel"))}</button>` : ""}
        ${j.status === "done" && j.output ? `<button data-open="${esc(j.output)}">${esc(tr("ac.open"))}</button>` : ""}
        ${j.status === "done" && j.output && j.source !== "library" && !j.process ? `<button data-media="${esc(j.output)}">${esc(tr("ac.add_media"))}</button>` : ""}</div></div>`).join("");
}
$("#acJobs").addEventListener("click", async (e) => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.cancel) { await api("/api/jobs/cancel", { id: b.dataset.cancel }); pollJobs(true); }
  else if (b.dataset.open) openSong(b.dataset.open);
  else if (b.dataset.media) addMedia(b.dataset.media);
});
async function finished(j) {
  if (j.status === "failed") return toast(`${j.title}: ${j.error}`, 9000, () => show("autochart"));
  if (j.status !== "done" || !j.output) return;
  toast(`${j.result} · ${tr("ac.open")}`, 9000, () => openSong(j.output));
  if (j.process || ["library", "search", "sync"].includes(j.source) || $("#dlg").open) return;      // the button in the list stays
  if (await ask({ title: tr("ac.media_title"), text: tr("ac.media_text", { name: j.title }), ok: tr("ac.add_media") })) addMedia(j.output);
}
function jobs(snap) {
  lastJobs = snap.jobs.filter((j) => j.kind === "autochart");
  const done = lastJobs.filter((j) => !ACTIVE.includes(j.status));
  if (seen) done.filter((j) => !seen.has(j.id)).forEach(finished);
  else seen = new Set();
  done.forEach((j) => seen.add(j.id));
  renderJobList();
  trackCards();
}

/* used by the favourites and friends lists: auto-charts made on another computer */
window.CHC.autochartSearch = (term) => {
  show("autochart"); showSource("search");
  $("#acQuery").value = term; search();
};
window.CHC.pickAudio = async () => {          // the chosen file's {path, ...}, or null
  const d = await api("/api/autochart/pick", {});
  if (d.native) return d.path ? d : null;
  return new Promise((resolve, reject) => {
    const input = Object.assign(document.createElement("input"), { type: "file", accept: EXTS });
    input.oncancel = () => resolve(null);
    input.onchange = async () => {
      const file = input.files[0];
      if (!file) return resolve(null);
      try {
        const r = await fetch(`/api/autochart/upload?name=${encodeURIComponent(file.name)}`, { method: "POST", body: file });
        const up = await r.json();
        if (!r.ok) throw new Error(up.message || up.error);
        resolve(up);
      } catch (e) { reject(e); }
    };
    input.click();
  });
};

addPage("autochart", {
  show() { if (ac.src === "library") loadSongs(); panels(); },
  refresh() {
    renderList(); renderGrid(); renderJobList(); renderResults();
    if (foundNote && !foundNote.warn) note(ac.searched && !ac.results.length ? tr("ac.no_results") : foundNote.text);
    panels();
  },
  jobs,
});
panels();
})();
