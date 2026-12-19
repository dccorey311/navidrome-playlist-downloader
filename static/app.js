// Navidrome Playlist Importer frontend. All untrusted text is rendered with textContent.
"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  session: null,
  job: null,
  rows: [],
  filter: "all",
  ownPlaylists: [],
  created: null,
  detail: null,
  detailDirty: false,
};

// ---------- helpers ----------

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key in node) node[key] = value;
    else node.setAttribute(key, value);
  }
  for (const child of children) {
    if (child == null) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function fmtDuration(seconds) {
  if (!seconds) return "";
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

function setError(id, message) {
  const node = $(id);
  node.textContent = message || "";
  node.hidden = !message;
}

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(method, path, body) {
  const headers = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (state.session && method !== "GET") headers["X-CSRF-Token"] = state.session.csrf_token;
  let resp;
  try {
    resp = await fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Can't reach the importer. Check your connection.");
  }
  let data = {};
  try {
    data = await resp.json();
  } catch {
    /* empty or non-JSON body */
  }
  if (!resp.ok) {
    if (resp.status === 401 && path !== "/api/login") {
      state.session = null;
      location.hash = "#/login";
    }
    throw new ApiError(resp.status, data.error || `Request failed (${resp.status}).`);
  }
  return data;
}

function showView(name) {
  for (const section of document.querySelectorAll("main > section")) {
    section.hidden = section.id !== `view-${name}`;
  }
  $("topbar").hidden = !state.session;
  for (const link of document.querySelectorAll("[data-nav]")) {
    link.classList.toggle("active", name.startsWith(link.dataset.nav.replace(/s$/, "")));
  }
  setError("global-error", "");
  window.scrollTo(0, 0);
}

// ---------- routing ----------

async function route() {
  const hash = location.hash || "#/import";
  if (!state.session) {
    showView("login");
    return;
  }
  $("whoami").textContent = state.session.username;
  if (hash.startsWith("#/playlists/")) {
    await openPlaylist(decodeURIComponent(hash.slice("#/playlists/".length)));
  } else if (hash === "#/playlists") {
    await loadPlaylists();
  } else if (hash === "#/review" && state.job) {
    showView("review");
  } else if (hash === "#/done" && state.created) {
    showView("success");
  } else {
    showView("import");
  }
}

// ---------- auth ----------

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  setError("login-error", "");
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    state.session = await api("POST", "/api/login", {
      username: form.username.value,
      password: form.password.value,
    });
    form.password.value = "";
    if (!location.hash || location.hash === "#/login") location.hash = "#/import";
    else await route();
  } catch (err) {
    setError("login-error", err.message);
  } finally {
    button.disabled = false;
  }
});

$("logout").addEventListener("click", async () => {
  try {
    await api("POST", "/api/logout", {});
  } catch {
    /* session may already be gone */
  }
  state.session = null;
  state.job = null;
  state.rows = [];
  location.hash = "#/login";
  showView("login");
});

// ---------- import ----------

$("import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  setError("import-error", "");
  form.querySelector("button").disabled = true;
  try {
    const job = await api("POST", "/api/import", { url: form.url.value });
    updateProgress(job);
    followJob(job.id);
  } catch (err) {
    setError("import-error", err.message);
    form.querySelector("button").disabled = false;
  }
});

function updateProgress(progress) {
  $("progress").hidden = false;
  let label = "Reading playlist…";
  let pct = 0;
  if (progress.state === "matching" || progress.state === "done") {
    pct = progress.total ? Math.round((progress.done / progress.total) * 100) : 0;
    label = `Matching ${progress.done} / ${progress.total} tracks…`;
  }
  $("progress-label").textContent = label;
  $("progress-fill").style.width = `${pct}%`;
}

function followJob(jobId) {
  let finished = false;
  const finish = async () => {
    if (finished) return;
    finished = true;
    await loadJob(jobId);
  };
  const poll = async () => {
    try {
      const progress = await api("GET", `/api/import/${encodeURIComponent(jobId)}`);
      updateProgress(progress);
      if (progress.state === "done" || progress.state === "error") await finish();
      else setTimeout(poll, 1000);
    } catch (err) {
      setError("import-error", err.message);
      $("import-form").querySelector("button").disabled = false;
    }
  };
  if (!window.EventSource) {
    poll();
    return;
  }
  const source = new EventSource(`/api/import/${encodeURIComponent(jobId)}/events`);
  source.onmessage = (msg) => {
    const progress = JSON.parse(msg.data);
    updateProgress(progress);
    if (progress.state === "done" || progress.state === "error") {
      source.close();
      finish();
    }
  };
  source.onerror = () => {
    // SSE can be blocked by proxies; fall back to polling.
    source.close();
    if (!finished) poll();
  };
}

async function loadJob(jobId) {
  const form = $("import-form");
  form.querySelector("button").disabled = false;
  $("progress").hidden = true;
  let job;
  try {
    job = await api("GET", `/api/import/${encodeURIComponent(jobId)}`);
  } catch (err) {
    setError("import-error", err.message);
    return;
  }
  if (job.state === "error") {
    setError("import-error", job.error || "The import failed.");
    return;
  }
  state.job = job;
  state.filter = "all";
  state.rows = job.rows.map((row) => ({
    ...row,
    choice: 0,
    selected: row.status === "matched",
  }));
  form.reset();
  renderReview();
  location.hash = "#/review";
  await refreshOwnPlaylists();
}

// ---------- review ----------

function candidateLabel(c) {
  const bits = [c.title, c.artist];
  if (c.album) bits.push(c.album);
  if (c.duration_s) bits.push(fmtDuration(c.duration_s));
  return `${bits.join(" · ")} (${Math.round(c.score * 100)}%)`;
}

function renderReview() {
  const job = state.job;
  $("review-title").textContent = `Review: ${job.playlist_name || "playlist"}`;
  const warnings = $("review-warnings");
  warnings.replaceChildren(...job.warnings.map((w) => el("li", { text: w })));
  $("pl-name").value = job.playlist_name || "Imported playlist";
  $("pl-public").checked = false;
  setError("create-error", "");

  const container = $("review-rows");
  container.replaceChildren(...state.rows.map(renderRow));
  renderMissing();
  applyFilter();
  updateCounters();
  checkNameConflict();
}

function renderRow(row) {
  const src = row.source;
  const checkbox = el("input", {
    type: "checkbox",
    checked: row.selected,
    disabled: row.status === "missing",
    "aria-label": `Include ${src.title}`,
    onchange: (e) => {
      row.selected = e.target.checked;
      updateCounters();
    },
  });
  const srcSub = [src.artists.join(", "), src.album, fmtDuration((src.duration_ms || 0) / 1000)]
    .filter(Boolean)
    .join(" · ");
  const srcBlock = el("div", { class: "src" }, el("div", { class: "t", text: src.title }),
    el("div", { class: "sub", text: srcSub }));

  const dst = el("div", { class: "dst" });
  const score = el("span", { class: `badge score ${row.status}` });
  const paint = () => {
    const c = row.candidates[row.choice];
    if (!c) {
      dst.replaceChildren(el("div", { class: "sub", text: "Not in the library" }));
      score.textContent = "missing";
      return;
    }
    const sub = [c.artist, c.album, fmtDuration(c.duration_s)].filter(Boolean).join(" · ");
    const children = [el("div", { class: "t", text: c.title }), el("div", { class: "sub", text: sub })];
    if (row.candidates.length > 1) {
      const select = el("select", {
        "aria-label": "Choose a different match",
        onchange: (e) => {
          row.choice = Number(e.target.value);
          paint();
        },
      }, ...row.candidates.map((cand, i) => el("option", { value: String(i), text: candidateLabel(cand), selected: i === row.choice })));
      children.push(select);
    }
    dst.replaceChildren(...children);
    score.textContent = `${Math.round(c.score * 100)}%`;
  };
  paint();

  const node = el("div", { class: `track ${row.status}` }, checkbox, srcBlock, dst, score);
  row.node = node;
  row.checkbox = checkbox;
  return node;
}

function applyFilter() {
  for (const row of state.rows) {
    row.node.hidden = state.filter !== "all" && row.status !== state.filter;
  }
  for (const button of document.querySelectorAll("[data-filter]")) {
    button.classList.toggle("active", button.dataset.filter === state.filter);
  }
}

function updateCounters() {
  const counts = { matched: 0, uncertain: 0, missing: 0 };
  let selected = 0;
  for (const row of state.rows) {
    counts[row.status] += 1;
    if (row.selected && row.candidates.length) selected += 1;
  }
  $("count-matched").textContent = counts.matched;
  $("count-uncertain").textContent = counts.uncertain;
  $("count-missing").textContent = counts.missing;
  $("count-selected").textContent = selected;
  $("create-btn").disabled = selected === 0;
}

for (const button of document.querySelectorAll("[data-filter]")) {
  button.addEventListener("click", () => {
    state.filter = button.dataset.filter;
    applyFilter();
  });
}

function setSelected(status, value) {
  for (const row of state.rows) {
    if (row.status === status) {
      row.selected = value;
      row.checkbox.checked = value;
    }
  }
  updateCounters();
}

$("tick-matched").addEventListener("click", () => setSelected("matched", true));
$("untick-uncertain").addEventListener("click", () => setSelected("uncertain", false));
$("new-import").addEventListener("click", () => {
  state.job = null;
  location.hash = "#/import";
});

async function refreshOwnPlaylists() {
  try {
    state.ownPlaylists = (await api("GET", "/api/playlists")).playlists;
  } catch {
    state.ownPlaylists = [];
  }
  checkNameConflict();
}

function conflictingPlaylist() {
  const name = $("pl-name").value.trim().toLowerCase();
  return state.ownPlaylists.find((p) => p.name.trim().toLowerCase() === name) || null;
}

function checkNameConflict() {
  $("name-conflict").hidden = !conflictingPlaylist();
}

$("pl-name").addEventListener("input", checkNameConflict);

$("create-btn").addEventListener("click", async () => {
  setError("create-error", "");
  const name = $("pl-name").value.trim();
  if (!name) {
    setError("create-error", "Please enter a playlist name.");
    return;
  }
  const songIds = state.rows
    .filter((r) => r.selected && r.candidates[r.choice])
    .map((r) => r.candidates[r.choice].id);
  const existing = conflictingPlaylist();
  const append = existing && document.querySelector("input[name=conflict]:checked").value === "append";
  const button = $("create-btn");
  button.disabled = true;
  try {
    const result = await api("POST", `/api/import/${encodeURIComponent(state.job.id)}/create`, {
      name,
      song_ids: songIds,
      public: $("pl-public").checked,
      append_to: append ? existing.id : null,
    });
    state.created = result;
    $("success-text").textContent = append
      ? `Added ${result.added} tracks to "${result.name}".`
      : `Created "${result.name}" with ${result.added} tracks.`;
    $("success-link").href = result.url;
    location.hash = "#/done";
    refreshOwnPlaylists();
  } catch (err) {
    setError("create-error", err.message);
  } finally {
    button.disabled = false;
  }
});

$("success-back").addEventListener("click", () => {
  location.hash = "#/review";
});

// ---------- missing ----------

function missingRows() {
  return state.rows.filter((r) => r.status === "missing");
}

function renderMissing() {
  const rows = missingRows();
  $("missing-card").hidden = rows.length === 0;
  $("missing-count").textContent = rows.length;
  $("copy-status").textContent = "";
  $("missing-list").replaceChildren(
    ...rows.map((r) => {
      const s = r.source;
      const text = `${s.artists.join(", ")} – ${s.title}${s.album ? ` (${s.album})` : ""}`;
      return el("li", { text });
    }),
  );
}

$("copy-missing").addEventListener("click", async () => {
  const text = missingRows()
    .map((r) => `${r.source.artists.join(", ")} - ${r.source.title}${r.source.album ? ` (${r.source.album})` : ""}`)
    .join("\n");
  try {
    await navigator.clipboard.writeText(text);
    $("copy-status").textContent = "Copied.";
  } catch {
    $("copy-status").textContent = "Copy failed; select the list manually.";
  }
});

function csvCell(value) {
  let v = String(value ?? "");
  if (/^[=+\-@\t\r]/.test(v)) v = `'${v}`; // avoid spreadsheet formula injection
  return `"${v.replace(/"/g, '""')}"`;
}

$("csv-missing").addEventListener("click", () => {
  const lines = [["title", "artists", "album"].map(csvCell).join(",")];
  for (const r of missingRows()) {
    lines.push([r.source.title, r.source.artists.join(", "), r.source.album].map(csvCell).join(","));
  }
  const blob = new Blob([`${lines.join("\r\n")}\r\n`], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = el("a", { href: url, download: "missing-tracks.csv" });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

// ---------- playlist manager ----------

async function loadPlaylists() {
  showView("playlists");
  const list = $("playlists");
  list.replaceChildren(el("li", { class: "muted", text: "Loading…" }));
  try {
    const { playlists } = await api("GET", "/api/playlists");
    state.ownPlaylists = playlists;
    $("playlists-empty").hidden = playlists.length > 0;
    list.replaceChildren(
      ...playlists.map((p) =>
        el("li", {},
          el("a", { href: `#/playlists/${encodeURIComponent(p.id)}` },
            el("span", { text: p.name }),
            el("span", {
              class: "sub",
              text: `${p.song_count} tracks · ${fmtDuration(p.duration_s) || "0:00"}${p.public ? " · public" : ""}`,
            }),
          ),
        ),
      ),
    );
  } catch (err) {
    list.replaceChildren();
    setError("global-error", err.message);
  }
}

async function openPlaylist(id) {
  showView("playlist");
  setError("detail-error", "");
  try {
    state.detail = await api("GET", `/api/playlists/${encodeURIComponent(id)}`);
  } catch (err) {
    setError("detail-error", err.message);
    $("detail-tracks").replaceChildren();
    return;
  }
  state.detailDirty = false;
  renderDetail();
}

function renderDetail() {
  const d = state.detail;
  $("detail-name").value = d.name;
  $("detail-public").checked = d.public;
  $("detail-link").href = d.url;
  $("detail-meta").textContent = `${d.tracks.length} tracks · ${fmtDuration(d.tracks.reduce((a, t) => a + t.duration_s, 0)) || "0:00"}`;
  $("detail-save-order").disabled = !state.detailDirty;
  $("detail-remove").disabled = true;
  const list = $("detail-tracks");
  list.replaceChildren(
    ...d.tracks.map((t, pos) => {
      const box = el("input", {
        type: "checkbox",
        "aria-label": `Select ${t.title}`,
        onchange: updateRemoveButton,
      });
      box.dataset.pos = String(pos);
      const sub = [t.artist, t.album, fmtDuration(t.duration_s)].filter(Boolean).join(" · ");
      const moves = el("div", { class: "moves" },
        el("button", { type: "button", text: "↑", "aria-label": "Move up", disabled: pos === 0, onclick: () => move(pos, -1) }),
        el("button", { type: "button", text: "↓", "aria-label": "Move down", disabled: pos === d.tracks.length - 1, onclick: () => move(pos, 1) }),
      );
      return el("li", { class: "track" }, box,
        el("div", { class: "src" }, el("div", { class: "t", text: t.title }), el("div", { class: "sub", text: sub })),
        moves);
    }),
  );
}

function selectedPositions() {
  return [...document.querySelectorAll("#detail-tracks input[type=checkbox]:checked")].map((b) => Number(b.dataset.pos));
}

function updateRemoveButton() {
  $("detail-remove").disabled = state.detailDirty || selectedPositions().length === 0;
}

function move(pos, delta) {
  const tracks = state.detail.tracks;
  const target = pos + delta;
  if (target < 0 || target >= tracks.length) return;
  [tracks[pos], tracks[target]] = [tracks[target], tracks[pos]];
  state.detailDirty = true;
  renderDetail();
}

async function detailAction(fn) {
  setError("detail-error", "");
  try {
    await fn();
    await openPlaylist(state.detail.id);
  } catch (err) {
    setError("detail-error", err.message);
  }
}

$("detail-rename").addEventListener("click", () => {
  const name = $("detail-name").value.trim();
  if (!name) {
    setError("detail-error", "Please enter a name.");
    return;
  }
  detailAction(() => api("PATCH", `/api/playlists/${encodeURIComponent(state.detail.id)}`, { name }));
});

$("detail-public").addEventListener("change", (e) => {
  detailAction(() => api("PATCH", `/api/playlists/${encodeURIComponent(state.detail.id)}`, { public: e.target.checked }));
});

$("detail-remove").addEventListener("click", () => {
  const entries = selectedPositions().map((pos) => {
    const t = state.detail.tracks[pos];
    return { index: t.index, id: t.id };
  });
  if (!entries.length) return;
  detailAction(() => api("POST", `/api/playlists/${encodeURIComponent(state.detail.id)}/remove`, { entries }));
});

$("detail-save-order").addEventListener("click", () => {
  const songIds = state.detail.tracks.map((t) => t.id);
  detailAction(() => api("PUT", `/api/playlists/${encodeURIComponent(state.detail.id)}/tracks`, { song_ids: songIds }));
});

$("detail-delete").addEventListener("click", async () => {
  const d = state.detail;
  if (!window.confirm(`Delete the playlist "${d.name}"? This can't be undone.`)) return;
  try {
    await api("DELETE", `/api/playlists/${encodeURIComponent(d.id)}`);
    location.hash = "#/playlists";
  } catch (err) {
    setError("detail-error", err.message);
  }
});

// ---------- boot ----------

window.addEventListener("hashchange", route);

(async () => {
  try {
    const info = await api("GET", "/api/session");
    state.session = info.authenticated ? info : null;
  } catch (err) {
    setError("global-error", err.message);
  }
  await route();
})();
