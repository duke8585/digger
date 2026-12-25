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

const state = {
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

async function api(path, init) {
  const res = await fetch(path, { credentials: "same-origin", ...init });
  if (res.status === 401) location.href = `/login?next=${encodeURIComponent(location.pathname)}`;
  if (!res.ok) throw new Error(`${path}: ${res.status}`);
  return res.json();
}

function pending() { return store.get("pending", {}); }

async function flush() {
  const queue = pending();
  for (const t of Object.values(queue)) {
    try {
      const res = await fetch("/api/tags", {
        method: "POST", credentials: "same-origin", headers: { "content-type": "application/json" }, body: JSON.stringify(t),
      });
      if (!res.ok && res.status !== 409) throw new Error(String(res.status));
      const now = pending();
      if (now[t.id]?.updated_at === t.updated_at) delete now[t.id];
      store.set("pending", now);
    } catch {
      break;
    }
  }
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

function renderStatus() {
  const n = Object.keys(pending()).length;
  const tagged = state.tracks.filter((t) => isTagged(tagsOf(t.id))).length;
  $("status").textContent =
    `${state.tracks.length} tracks · ${tagged} tagged` + (n ? ` · ${n} waiting to sync${navigator.onLine ? "" : " (offline)"}` : " · all saved");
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
  window.addEventListener("online", flush);
}

async function main() {
  wire();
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

main().catch((err) => { $("status").textContent = `Failed to load: ${err.message}`; });
