const TOKEN = /(^|\s)#[a-z0-9]+(?::[a-z0-9]+)?(?=\s|$)/g;
const STARTER_TAGS = ["dubby", "dreamy", "hypnotic", "deep", "dark", "breakbeat", "acid", "minimal"];
const $ = (id) => document.getElementById(id);
const audio = $("audio");

const store = {
  get(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch {}
  },
};

const PROVIDER_LABEL = { google: "Google", github: "GitHub", dev: "Local dev" };

const state = {
  me: null,
  meState: "loading",
  authExpired: false,
  authEpoch: 0,
  loadError: null,
  syncError: false,
  staleCount: 0,
  tracks: [],
  tags: new Map(),
  visible: [],
  currentId: null,
  speedPct: 0,
  rangePct: 8,
  closedMonths: new Set(store.get("closedMonths", [])),
  onlyUntagged: false,
  query: "",
};

const emptyTags = (id) => ({ id, energy: null, mood: null, bassweight: null, free: [], updated_at: 0 });
const tagsOf = (id) => state.tags.get(id) ?? emptyTags(id);
const isTagged = (t) => t.energy !== null || t.mood !== null || t.bassweight !== null || t.free.length > 0;

function tokens(t) {
  return [
    t.energy && `#energy:${t.energy}`,
    t.mood && `#mood:${t.mood}`,
    t.bassweight && `#bassweight:${t.bassweight}`,
    ...t.free.map((f) => `#${f}`),
  ].filter(Boolean);
}

function commentAfter(comment, t) {
  return [comment.replace(TOKEN, " ").replace(/\s+/g, " ").trim(), ...tokens(t)].filter(Boolean).join(" ");
}

function fmt(sec) {
  if (!Number.isFinite(sec)) return "0:00";
  const s = Math.floor(sec);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

function escapeHtml(s) {
  return s.replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
}

function loginHref() {
  return `/login?next=${encodeURIComponent(location.pathname + location.search)}`;
}

async function api(path, init) {
  const res = await fetch(path, { credentials: "same-origin", ...init });
  if (res.status === 401) location.href = loginHref();
  if (!res.ok) throw new Error(`${path}: ${res.status}`);
  return res.json();
}

let meRequest = null;
async function loadMe() {
  if (meRequest) return meRequest;
  const reqEpoch = state.authEpoch;
  state.meState = "loading";
  renderSettings();
  meRequest = (async () => {
    try {
      const res = await fetch("/me", { credentials: "same-origin" });
      if (res.status === 401) {
        state.authEpoch += 1;
        state.authExpired = true;
        state.meState = "auth_expired";
        renderTopBar();
        renderStatus();
        return null;
      }
      if (!res.ok) throw new Error(String(res.status));
      state.me = await res.json();
      state.meState = "ok";
      if (state.authEpoch === reqEpoch) state.authExpired = false;
      renderTopBar();
      renderStatus();
      return state.me;
    } catch {
      state.meState = "error";
      renderTopBar();
      return null;
    } finally {
      meRequest = null;
    }
  })();
  return meRequest;
}

function pending() { return store.get("pending", {}); }

async function refreshServerTags() {
  try {
    const res = await fetch("/api/tags", { credentials: "same-origin" });
    if (res.status === 401) {
      state.authEpoch += 1;
      state.authExpired = true;
      return;
    }
    if (!res.ok) return;
    const tags = await res.json();
    const pendingMap = pending();
    for (const t of tags) {
      if (pendingMap[t.id]) continue;
      const cur = state.tags.get(t.id);
      if (!cur || (t.updated_at ?? 0) >= (cur.updated_at ?? 0)) {
        state.tags.set(t.id, t);
      }
    }
    renderDeck();
    renderList();
  } catch {}
}

async function flush() {
  const queue = pending();
  let sawStale = false;
  let savedAny = false;
  for (const t of Object.values(queue)) {
    const reqEpoch = state.authEpoch;
    try {
      const res = await fetch("/api/tags", {
        method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify(t),
      });
      if (res.status === 401) {
        state.authEpoch += 1;
        state.authExpired = true;
        state.syncError = false;
        break;
      }
      if (res.status === 409) {
        if (state.authEpoch === reqEpoch) state.authExpired = false;
        state.syncError = false;
        state.staleCount += 1;
        sawStale = true;
      } else if (!res.ok) {
        state.syncError = true;
        break;
      } else {
        if (state.authEpoch === reqEpoch) state.authExpired = false;
        state.syncError = false;
        savedAny = true;
      }
      const now = pending();
      if (now[t.id]?.updated_at === t.updated_at) delete now[t.id];
      store.set("pending", now);
    } catch {
      state.syncError = navigator.onLine;
      break;
    }
  }
  if (savedAny && !sawStale) state.staleCount = 0;
  if (sawStale) await refreshServerTags();
  renderStatus();
}

function saveTags(t) {
  t.updated_at = Date.now();
  state.tags.set(t.id, t);
  store.set("pending", { ...pending(), [t.id]: t });
  renderDeck();
  renderList();
  flush();
}

function renderTopBar() {
  const me = state.me;
  const userEl = $("top-user");
  const ghEl = $("top-github");
  if (me?.user) {
    const prov = me.provider ? (PROVIDER_LABEL[me.provider] ?? me.provider) : null;
    userEl.textContent = me.user;
    userEl.title = prov ? `Signed in as ${me.user} via ${prov}` : `Signed in as ${me.user}`;
    userEl.hidden = false;
  } else {
    userEl.hidden = true;
  }
  if (typeof me?.repoUrl === "string" && /^https?:\/\//.test(me.repoUrl)) {
    ghEl.href = me.repoUrl;
    ghEl.hidden = false;
  } else {
    ghEl.hidden = true;
  }
  renderSettings();
}

function syncSummaryHtml() {
  const n = Object.keys(pending()).length;
  const changes = `${n} change${n === 1 ? "" : "s"}`;
  if (state.authExpired) {
    const detail = n ? `to sync ${changes}` : "to keep syncing";
    return `<a href="${escapeHtml(loginHref())}">Sign in again</a> ${detail}`;
  }
  if (n) {
    if (!navigator.onLine) return `${changes} waiting to sync (offline)`;
    if (state.syncError) return `${changes} waiting to sync (retry on next save)`;
    return `${changes} waiting to sync`;
  }
  if (state.staleCount > 0) {
    return state.staleCount === 1
      ? "1 older save superseded by a newer edit"
      : `${state.staleCount} older saves superseded by newer edits`;
  }
  return navigator.onLine ? "All changes saved" : "All changes saved (offline)";
}

function renderSettings() {
  const me = state.me;
  const userEl = $("settings-user");
  const provEl = $("settings-provider");
  const actionsEl = $("settings-account-actions");
  const retryBtn = $("settings-retry-me");
  const reloginLink = $("settings-relogin");
  const logoutForm = $("settings-logout-form");

  if (state.authExpired || state.meState === "auth_expired") {
    userEl.textContent = me?.user ? `${me.user} (session expired)` : "Session expired";
    provEl.textContent = me?.provider ? (PROVIDER_LABEL[me.provider] ?? me.provider) : "—";
    reloginLink.href = loginHref();
    reloginLink.hidden = false;
    retryBtn.hidden = true;
    actionsEl.hidden = false;
    logoutForm.hidden = true;
  } else if (me?.user) {
    const prov = me.provider ? (PROVIDER_LABEL[me.provider] ?? me.provider) : "Signed-in session";
    userEl.textContent = me.user;
    provEl.textContent = prov;
    reloginLink.hidden = true;
    retryBtn.hidden = true;
    actionsEl.hidden = true;
    logoutForm.hidden = false;
  } else if (state.meState === "error") {
    userEl.textContent = "Unavailable";
    provEl.textContent = "Could not load account";
    reloginLink.hidden = true;
    retryBtn.hidden = false;
    actionsEl.hidden = false;
    logoutForm.hidden = false;
  } else {
    userEl.textContent = "Loading…";
    provEl.textContent = "—";
    reloginLink.hidden = true;
    retryBtn.hidden = true;
    actionsEl.hidden = true;
    logoutForm.hidden = false;
  }

  const tagged = state.tracks.filter((t) => isTagged(tagsOf(t.id))).length;
  $("settings-library").textContent = state.tracks.length ? `${state.tracks.length} tracks · ${tagged} tagged` : "No tracks loaded";
  $("settings-sync").innerHTML = syncSummaryHtml();
}

function openSettings() {
  if (state.meState !== "ok") loadMe();
  renderSettings();
  const dialog = $("settings-sheet");
  if (!dialog.open) dialog.showModal();
  $("settings-btn").setAttribute("aria-expanded", "true");
  $("settings-close").focus();
}

function closeSettings() {
  const dialog = $("settings-sheet");
  if (dialog.open) dialog.close();
}

function renderStatus() {
  if (state.loadError) {
    $("status").textContent = `Failed to load: ${state.loadError}`;
    renderSettings();
    return;
  }
  const tagged = state.tracks.filter((t) => isTagged(tagsOf(t.id))).length;
  $("status").innerHTML = `${state.tracks.length} tracks · ${tagged} tagged · ${syncSummaryHtml()}`;
  renderSettings();
}

function matchesQuery(track) {
  if (!state.query) return true;
  const hay = `${track.title} ${track.artist} ${track.album} ${track.month} ${track.filename}`.toLowerCase();
  return state.query.split(/\s+/).every((w) => hay.includes(w));
}

const isHidden = (track) => state.onlyUntagged && track.id !== state.currentId && isTagged(tagsOf(track.id));

function renderList() {
  const matched = state.tracks.filter(matchesQuery);
  const byMonthAll = Map.groupBy(matched, (t) => t.month);
  const byMonth = Map.groupBy(matched.filter((t) => !isHidden(t)), (t) => t.month);
  const months = [...byMonthAll.keys()].sort().reverse();
  state.visible = months.flatMap((m) => byMonth.get(m) ?? []);
  $("list").innerHTML = months
    .map((m) => {
      const closed = state.closedMonths.has(m);
      const all = byMonthAll.get(m);
      const tracks = byMonth.get(m) ?? [];
      const tagged = all.filter((t) => isTagged(tagsOf(t.id))).length;
      const hidden = all.length - tracks.length;
      const hiddenNote = hidden ? ` (${hidden} hidden)` : "";
      const label = `<span>${m} · ${tagged}/${all.length} tagged${hiddenNote}</span>`;
      if (tracks.length === 0) return `<div class="month empty">${label}</div>`;
      const head = `<button class="month${closed ? " closed" : ""}" data-month="${m}">${label}</button>`;
      return head + (closed ? "" : tracks.map(rowHtml).join(""));
    })
    .join("");
  const expandable = [...byMonth.keys()];
  const allClosed = expandable.length > 0 && expandable.every((m) => state.closedMonths.has(m));
  $("fold-all").textContent = allClosed ? "<>" : "><";
  $("fold-all").setAttribute("aria-label", allClosed ? "Expand all" : "Collapse all");
  renderStatus();
}

function rowHtml(track) {
  const t = tagsOf(track.id);
  const minis = [
    t.energy && `<span class="mini e${t.energy}">E${t.energy}</span>`,
    t.mood && `<span class="mini ${t.mood}">${t.mood}</span>`,
    t.bassweight && `<span class="mini b${t.bassweight}">B${t.bassweight}</span>`,
    ...t.free.map((f) => `<span class="mini">#${escapeHtml(f)}</span>`),
  ].filter(Boolean).join("");
  return `<div class="row${track.id === state.currentId ? " playing" : ""}" data-id="${track.id}">
    ${isTagged(t) ? "" : '<span class="dot" title="untagged"></span>'}
    <div class="row-main">
      <div class="row-title">${escapeHtml(track.title)}</div>
      <div class="row-sub">${escapeHtml(track.artist)} · ${escapeHtml(track.album)} · ${track.format} · ${fmt(track.duration)}</div>
    </div>
    <div class="row-tags">${minis}</div>
  </div>`;
}

function freeSuggestions() {
  const used = new Set();
  for (const t of state.tags.values()) for (const f of t.free) used.add(f);
  return [...new Set([...STARTER_TAGS, ...[...used].sort()])];
}

function renderDeck() {
  const track = state.tracks.find((t) => t.id === state.currentId);
  $("deck").hidden = !track;
  if (!track) return;
  const t = tagsOf(track.id);
  $("now-title").textContent = track.title;
  const link = track.bandcamp_url ? ` · <a href="${escapeHtml(track.bandcamp_url)}" target="_blank" rel="noopener">Bandcamp ↗</a>` : "";
  $("now-sub").innerHTML = `${escapeHtml(track.artist)} · ${track.month} · BPM ${track.bpm ?? "–"} · key ${track.key ?? "–"}${link}`;

  for (const seg of document.querySelectorAll(".seg")) {
    const axis = seg.dataset.axis;
    const labels = seg.dataset.labels.split(",");
    seg.innerHTML = seg.dataset.values
      .split(",")
      .map((v, i) => `<button data-v="${v}" title="#${axis}:${v}" class="${String(t[axis]) === v ? "sel" : ""}">${labels[i]}</button>`)
      .join("");
  }
  $("free").innerHTML = freeSuggestions()
    .map((f) => `<button class="chip${t.free.includes(f) ? " sel" : ""}" data-f="${escapeHtml(f)}">#${escapeHtml(f)}</button>`)
    .join("");
  $("cmt-before").textContent = track.comment || "(empty)";
  const after = commentAfter(track.comment, t);
  $("cmt-after").innerHTML = escapeHtml(after || "(empty)").replace(/(#[a-z0-9:]+)/g, '<span class="tok">$1</span>');
}

function applySpeed() {
  audio.preservesPitch = false;
  audio.webkitPreservesPitch = false;
  audio.playbackRate = 1 + state.speedPct / 100;
  const sign = state.speedPct > 0 ? "+" : state.speedPct < 0 ? "−" : "±";
  const track = state.tracks.find((t) => t.id === state.currentId);
  const bpm = track?.bpm ? ` · ${(track.bpm * audio.playbackRate).toFixed(1)}` : "";
  $("speed-reset").textContent = `${state.speedPct !== 0 ? "↺ " : ""}${sign}${Math.abs(state.speedPct).toFixed(1)}%${bpm}`;
  $("speed-reset").classList.toggle("off0", state.speedPct !== 0);
  $("speed").min = -state.rangePct;
  $("speed").max = state.rangePct;
  $("speed").value = state.speedPct;
  $("range").textContent = `±${state.rangePct}`;
}

function play(id, autoplay = true) {
  const track = state.tracks.find((t) => t.id === id);
  if (!track) return;
  state.currentId = id;
  audio.src = `/audio/${id}`;
  applySpeed();
  if (autoplay) audio.play().catch(() => {});
  if ("mediaSession" in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: track.title, artist: track.artist, album: track.album });
  }
  renderDeck();
  renderList();
}

function step(delta) {
  const i = state.visible.findIndex((t) => t.id === state.currentId);
  const next = state.visible[i + delta];
  if (next) play(next.id);
}

function wire() {
  $("brand").addEventListener("click", (e) => {
    e.preventDefault();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });
  $("settings-btn").addEventListener("click", openSettings);
  $("settings-close").addEventListener("click", closeSettings);
  $("settings-retry-me").addEventListener("click", loadMe);
  const settingsDialog = $("settings-sheet");
  settingsDialog.addEventListener("click", (e) => {
    if (e.target === settingsDialog) closeSettings();
  });
  settingsDialog.addEventListener("close", () => {
    $("settings-btn").setAttribute("aria-expanded", "false");
    $("settings-btn").focus();
  });

  $("list").addEventListener("click", (e) => {
    const month = e.target.closest("button.month");
    if (month) {
      const m = month.dataset.month;
      state.closedMonths.has(m) ? state.closedMonths.delete(m) : state.closedMonths.add(m);
      store.set("closedMonths", [...state.closedMonths]);
      renderList();
      return;
    }
    const row = e.target.closest(".row");
    if (row) play(row.dataset.id);
  });
  $("fold-all").addEventListener("click", () => {
    const months = [...new Set(state.visible.map((t) => t.month))];
    const allClosed = months.every((m) => state.closedMonths.has(m));
    for (const m of months) allClosed ? state.closedMonths.delete(m) : state.closedMonths.add(m);
    store.set("closedMonths", [...state.closedMonths]);
    renderList();
  });
  $("search").addEventListener("input", (e) => { state.query = e.target.value.trim().toLowerCase(); renderList(); });
  $("only-untagged").addEventListener("click", (e) => {
    state.onlyUntagged = !state.onlyUntagged;
    e.currentTarget.setAttribute("aria-pressed", String(state.onlyUntagged));
    renderList();
  });

  $("play").addEventListener("click", () => (audio.paused ? audio.play() : audio.pause()));
  $("prev").addEventListener("click", () => step(-1));
  $("next").addEventListener("click", () => step(1));
  $("collapse").addEventListener("click", () => $("deck").classList.toggle("collapsed"));
  audio.addEventListener("play", () => { $("play").classList.add("is-playing"); applySpeed(); });
  audio.addEventListener("pause", () => { $("play").classList.remove("is-playing"); });
  audio.addEventListener("ended", () => step(1));
  audio.addEventListener("loadedmetadata", applySpeed);
  // iOS can leave a range input in :active after a touch, so track the drag explicitly
  let seeking = false;
  const duration = () => (Number.isFinite(audio.duration) ? audio.duration : state.tracks.find((t) => t.id === state.currentId)?.duration || 0);
  audio.addEventListener("timeupdate", () => {
    $("time").textContent = fmt(audio.currentTime);
    $("dur").textContent = fmt(duration());
    if (!seeking) $("seek").value = (audio.currentTime / duration()) * 1000 || 0;
  });
  const seek = $("seek");
  seek.addEventListener("pointerdown", () => { seeking = true; });
  for (const ev of ["pointerup", "pointercancel", "change"]) seek.addEventListener(ev, () => { seeking = false; });
  seek.addEventListener("input", (e) => { audio.currentTime = (e.target.value / 1000) * duration(); });

  $("speed").addEventListener("input", (e) => { state.speedPct = Number(e.target.value); applySpeed(); });
  const resetSpeed = () => { state.speedPct = 0; applySpeed(); };
  $("speed-reset").addEventListener("click", resetSpeed);
  $("speed").addEventListener("dblclick", resetSpeed);
  $("range").addEventListener("click", () => {
    state.rangePct = state.rangePct === 8 ? 16 : 8;
    state.speedPct = Math.max(-state.rangePct, Math.min(state.rangePct, state.speedPct));
    applySpeed();
  });

  $("tagpanel").addEventListener("click", (e) => {
    const t = structuredClone(tagsOf(state.currentId));
    const seg = e.target.closest(".seg button");
    const chip = e.target.closest(".chip");
    if (seg) {
      const axis = seg.parentElement.dataset.axis;
      const v = axis === "mood" ? seg.dataset.v : Number(seg.dataset.v);
      t[axis] = t[axis] === v ? null : v;
    } else if (chip) {
      const f = chip.dataset.f;
      t.free = t.free.includes(f) ? t.free.filter((x) => x !== f) : [...t.free, f].sort();
    } else {
      return;
    }
    saveTags(t);
  });
  $("add-free").addEventListener("submit", (e) => {
    e.preventDefault();
    const f = $("free-input").value.toLowerCase().replace(/[^a-z0-9]/g, "");
    $("free-input").value = "";
    if (!f || !state.currentId) return;
    const t = structuredClone(tagsOf(state.currentId));
    if (!t.free.includes(f)) t.free = [...t.free, f].sort();
    saveTags(t);
  });

  if ("mediaSession" in navigator) {
    navigator.mediaSession.setActionHandler("play", () => audio.play());
    navigator.mediaSession.setActionHandler("pause", () => audio.pause());
    navigator.mediaSession.setActionHandler("previoustrack", () => step(-1));
    navigator.mediaSession.setActionHandler("nexttrack", () => step(1));
    navigator.mediaSession.setActionHandler("seekto", (d) => { audio.currentTime = d.seekTime; });
  }
  window.addEventListener("online", () => {
    if (state.meState !== "ok") loadMe();
    flush();
  });
  window.addEventListener("offline", renderStatus);
}

async function main() {
  wire();
  loadMe();
  const [library, tags] = await Promise.all([api("/api/library"), api("/api/tags").catch(() => [])]);
  state.tracks = library.tracks;
  for (const t of tags) state.tags.set(t.id, t);
  for (const t of Object.values(pending())) state.tags.set(t.id, t);
  applySpeed();
  renderList();
  const first = state.visible.find((t) => !isTagged(tagsOf(t.id))) ?? state.visible[0];
  if (first) play(first.id, false);
  flush();
}

main().catch((err) => {
  state.loadError = err.message;
  renderStatus();
});
