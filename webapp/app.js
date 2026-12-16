(() => {
  const CFG = window.KICKOFF_CONFIG;
  const $ = (id) => document.getElementById(id);

  // ---------- per-device storage (the server copy is what alerts use) ----------
  const load = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } };
  const save = (k, v) => { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} };

  let clubs = load("kickoff.clubs", []);
  let prefs = Object.assign({ big: false, nobar: true }, load("kickoff.prefs", {}));
  let city = load("kickoff.city", "");
  let filter = load("kickoff.filter", "big");
  let view = "big";
  let nobarMatch = null;               // when opened from a match card
  let fixtures = [], logos = {}, nobar = [], nobarUpdated = "";

  // ---------- helpers ----------
  const toast = (msg) => {
    const t = $("toast"); t.textContent = msg; t.classList.add("show");
    clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("show"), 2600);
  };
  const norm = (s) => String(s || "").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase()
    .replace(/[^a-z0-9 ]/g, " ").replace(/\b(fc|cf|afc)\b/g, " ").replace(/\s+/g, " ").trim();
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const initials = (n) => String(n).split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
  const fixLogo = (url) => {   // browsers block drive.google.com/uc in <img>; thumbnail endpoint works
    const m = /drive\.google\.com\/.*(?:[?&]id=|\/d\/)([\w-]{20,})/.exec(url || "");
    return m ? `https://drive.google.com/thumbnail?id=${m[1]}&sz=w128` : url;
  };
  const logoHtml = (team) => {
    const url = fixLogo(logos[team]);
    return url && /^https:\/\//.test(url)
      ? `<img class="logo" src="${esc(url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'logo',textContent:'${esc(initials(team))}'}))">`
      : `<span class="logo">${esc(initials(team))}</span>`;
  };
  const isMine = (team) => clubs.some((c) => norm(c) === norm(team));
  const matchKey = (h, a) => norm(h) + "|" + norm(a);

  function parseCSV(text) {
    const rows = []; let row = [], cell = "", q = false;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (q) {
        if (ch === '"' && text[i + 1] === '"') { cell += '"'; i++; }
        else if (ch === '"') q = false;
        else cell += ch;
      } else if (ch === '"') q = true;
      else if (ch === ",") { row.push(cell); cell = ""; }
      else if (ch === "\n" || ch === "\r") {
        if (ch === "\r" && text[i + 1] === "\n") i++;
        row.push(cell); rows.push(row); row = []; cell = "";
      } else cell += ch;
    }
    if (cell || row.length) { row.push(cell); rows.push(row); }
    return rows;
  }

  // ---------- time (everything is WIB) ----------
  const kickoff = (date, time) => {
    const d = /^(\d{2})\/(\d{2})\/(\d{4})$/.exec(date), t = /^(\d{2}):(\d{2})$/.exec(time);
    return d && t ? new Date(Date.UTC(+d[3], +d[2] - 1, +d[1], +t[1] - 7, +t[2])) : null;
  };
  const fmt = (dt, o) => dt.toLocaleString("id-ID", { timeZone: "Asia/Jakarta", ...o });
  const wibKey = (dt) => dt.toLocaleDateString("en-CA", { timeZone: "Asia/Jakarta" });
  const wibTime = (dt) => fmt(dt, { hour: "2-digit", minute: "2-digit", hour12: false }).replace(".", ":");
  const wibHour = (dt) => +dt.toLocaleString("en-GB", { timeZone: "Asia/Jakarta", hour: "2-digit", hour12: false }) % 24;
  const dayLabel = (dt) => {
    const k = wibKey(dt), today = wibKey(new Date()), tmr = wibKey(new Date(Date.now() + 864e5));
    if (k === today) return "Hari ini";
    if (k === tmr) return "Besok";
    return fmt(dt, { weekday: "long", day: "numeric", month: "short" });
  };
  // Night slot: the thing FotMob doesn't care about.
  const slot = (dt) => {
    const h = wibHour(dt);
    if (h >= 0 && h < 4) return { key: "night", label: "🦉 Begadang" };
    if (h >= 4 && h < 6) return { key: "night", label: "🌅 Subuh" };
    if (h >= 21) return { key: "late", label: "🌙 Malam" };
    if (h >= 17) return { key: "prime", label: "🌆 Prime time" };
    return { key: "day", label: "☀️ Siang" };
  };
  const countdown = (dt) => {
    const m = Math.round((dt - Date.now()) / 6e4);
    if (m <= 0) return m > -110 ? "Sedang berlangsung" : "Selesai";
    if (m < 60) return `${m} menit lagi`;
    const h = Math.floor(m / 60);
    return h < 24 ? `${h} jam ${m % 60} menit lagi` : `${Math.floor(h / 24)} hari lagi`;
  };
  const nobarFor = (m) => nobar.filter((e) => matchKey(e.home, e.away) === matchKey(m.home, m.away));
  const worthIt = (m) => m.big || isMine(m.home) || isMine(m.away);

  // ---------- data ----------
  async function loadFixtures() {
    try {
      const res = await fetch(CFG.FIXTURES_CSV, { cache: "no-store" });
      if (!res.ok) throw new Error(res.status);
      const rows = parseCSV(await res.text());
      const head = rows.shift().map((h) => h.trim());
      const col = (n) => head.indexOf(n);
      const iH = col("Home Team"), iA = col("Away Team"), iD = col("Date"), iT = col("Time"),
            iC = col("Competition"), iHL = col("Home Team Logo"), iAL = col("Away Team Logo"), iM = col("Match Type"),
            iHC = col("Home Club Type"), iAC = col("Away Club Type");
      const cutoff = Date.now() - 2 * 3600e3;
      fixtures = rows.map((r) => ({
        home: r[iH], away: r[iA], comp: r[iC], big: r[iM] === "Big Match",
        bigClub: r[iHC] === "Big Club" || r[iAC] === "Big Club",
        at: kickoff((r[iD] || "").trim(), (r[iT] || "").trim()),
      })).filter((m) => m.home && m.away && m.at && m.at.getTime() > cutoff).sort((a, b) => a.at - b.at);
      rows.forEach((r) => { if (r[iHL]) logos[r[iH]] = r[iHL]; if (r[iAL]) logos[r[iA]] = r[iAL]; });
    } catch {
      $("matches").innerHTML = `<p class="empty"><b>Jadwal gagal dimuat</b>Cek koneksi lalu muat ulang.</p>`;
      window.BallHeadLoader?.done();
      return;
    }
    renderAll();
    window.BallHeadLoader?.done();
  }

  // Nobar = hand-curated nobar.json + approved rows from the finder's sheet tab.
  async function loadNobar() {
    const cutoff = Date.now() - 3 * 3600e3;
    let list = [];
    try {
      const data = await (await fetch("nobar.json", { cache: "no-store" })).json();
      list = data.events || [];
      nobarUpdated = data.updated || "";
    } catch {}
    try {
      if (CFG.NOBAR_CSV) {
        const res = await fetch(CFG.NOBAR_CSV, { cache: "no-store" });
        if (res.ok) {
          const rows = parseCSV(await res.text());
          const head = rows.shift().map((h) => h.trim());
          const g = (r, n) => (r[head.indexOf(n)] || "").trim();
          for (const r of rows) {
            if (!/^true$/i.test(g(r, "Approved"))) continue;
            list.push({ home: g(r, "Home"), away: g(r, "Away"), date: g(r, "Date"), kickoff: g(r, "Kickoff WIB"),
                        open: g(r, "Open Gate WIB"), city: g(r, "City"), venue: g(r, "Venue"), type: g(r, "Venue Type"),
                        address: g(r, "Address"), organiser: g(r, "Organiser"), price: g(r, "Price"), post: g(r, "Instagram Post"),
                        lat: g(r, "Lat"), lng: g(r, "Lng"), geo: g(r, "Geo") });
          }
        }
      }
    } catch {}
    // When the automatic finder last checked Instagram (nobar_meta!B1, e.g. "15/12/2026 14:43").
    try {
      if (CFG.NOBAR_META_CSV) {
        const res = await fetch(CFG.NOBAR_META_CSV, { cache: "no-store" });
        if (res.ok) {
          const last = parseCSV(await res.text()).find((r) => /last run/i.test(r[0] || ""));
          if (last && /^\d{2}\/\d{2}\/\d{4} \d{2}:\d{2}$/.test((last[1] || "").trim())) nobarUpdated = last[1].trim();
        }
      }
    } catch {}
    const seen = new Set();
    nobar = list.map((e) => ({ ...e, at: kickoff(e.date, e.kickoff) }))
      .filter((e) => e.at && e.at.getTime() > cutoff && e.venue)
      .filter((e) => { const k = norm(e.venue) + "|" + matchKey(e.home, e.away); return !seen.has(k) && seen.add(k); })
      .sort((a, b) => a.at - b.at || String(a.city).localeCompare(b.city));
    renderAll();
  }

  // ---------- JADWAL ----------
  function renderHero() {
    const soon = fixtures.filter((m) => m.at - Date.now() < 36 * 3600e3);
    const pick = soon.find((m) => isMine(m.home) || isMine(m.away)) || soon.find((m) => m.big) || soon.find((m) => m.bigClub);
    const box = $("hero");
    if (!pick) { box.hidden = true; return; }
    const s = slot(pick.at), n = nobarFor(pick).length, tv = (CFG.BROADCASTERS || {})[pick.comp];
    const why = isMine(pick.home) || isMine(pick.away) ? "Klubmu main" : pick.big ? "Big Match" : "Jangan lewatkan";
    box.hidden = false;
    box.innerHTML = `
      <div class="eyebrow">${esc(dayLabel(pick.at))} · ${esc(why)}</div>
      <div class="teams">
        <div class="side">${logoHtml(pick.home)}<span>${esc(pick.home)}</span></div>
        <div class="clock"><div class="t">${wibTime(pick.at)}</div><div class="cd">${esc(countdown(pick.at))}</div></div>
        <div class="side">${logoHtml(pick.away)}<span>${esc(pick.away)}</span></div>
      </div>
      <div class="meta">
        <span class="tag">${esc(pick.comp)}</span>
        ${pick.big ? '<span class="tag big">🔥 Big Match</span>' : ""}
        ${s.key === "night" ? `<span class="tag night">${s.label}</span>` : ""}
        ${tv ? `<span class="tag tv">📺 ${esc(tv)}</span>` : ""}
        ${n ? `<button class="tag nb" data-nobar="${esc(matchKey(pick.home, pick.away))}">📍 ${n} nobar</button>` : ""}
      </div>`;
  }

  function renderMatches() {
    let list = fixtures;
    if (filter === "big") list = fixtures.filter((m) => m.big);
    if (filter === "mine") list = fixtures.filter((m) => isMine(m.home) || isMine(m.away));
    if (filter === "night") list = fixtures.filter((m) => slot(m.at).key === "night" && (m.bigClub || isMine(m.home) || isMine(m.away)));
    if (filter === "all") list = fixtures.slice(0, 80);
    document.querySelectorAll(".pill[data-filter]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.filter === filter));

    const box = $("matches");
    if (!list.length) {
      const msg = {
        mine: clubs.length ? ["Belum ada jadwal klubmu", "Coba lagi setelah jadwal diperbarui."] : ["Belum ada klub favorit", "Tambahkan di tab Klubku."],
        big: ["Belum ada Big Match", "Lihat tab Semua untuk jadwal lain."],
        night: ["Tidak ada laga begadang", "Malam ini kamu bisa tidur nyenyak 😴"],
        all: ["Belum ada jadwal", ""],
      }[filter];
      box.innerHTML = `<p class="empty"><b>${msg[0]}</b>${msg[1]}</p>`;
      return;
    }
    box.innerHTML = matchList(list);
  }

  // One match card, shared by the Big Match and Jadwal tabs.
  function matchCard(m) {
    const s = slot(m.at), n = nobarFor(m).length, tv = (CFG.BROADCASTERS || {})[m.comp];
    const tags = [
      m.big ? '<span class="tag big">🔥 Big Match</span>' : "",
      s.key === "night" && worthIt(m) ? `<span class="tag night">${s.label}</span>` : "",
      tv ? `<span class="tag tv">📺 ${esc(tv)}</span>` : "",
      n ? `<button class="tag nb" data-nobar="${esc(matchKey(m.home, m.away))}">📍 ${n} nobar</button>` : "",
    ].join("");
    return `<div class="match ${m.big ? "big" : ""}">
      <div class="row">
        <div class="team ${isMine(m.home) ? "mine" : ""}">${logoHtml(m.home)}<span class="n">${esc(m.home)}</span></div>
        <div class="mid"><div class="t">${wibTime(m.at)}</div><div class="c">${esc(compLabel(m.comp))}</div></div>
        <div class="team away ${isMine(m.away) ? "mine" : ""}">${logoHtml(m.away)}<span class="n">${esc(m.away)}</span></div>
      </div>
      ${tags ? `<div class="tags">${tags}</div>` : ""}
    </div>`;
  }
  function matchList(list) {
    let html = "", last = "";
    for (const m of list) {
      const k = wibKey(m.at);
      if (k !== last) { last = k; html += `<div class="day">${esc(dayLabel(m.at))}</div>`; }
      html += matchCard(m);
    }
    return html;
  }

  // ---------- JADWAL: every scraped match, filter by league ----------
  const COMP_ORDER = ["EPL", "UCL", "UEL", "UECL", "Laliga", "Serie A", "Fa Cup"];
  const COMP_LABEL = { EPL: "Premier League", UCL: "Liga Champions", UEL: "Liga Europa", UECL: "Conference League",
                       Laliga: "LaLiga", "Serie A": "Serie A", "Fa Cup": "FA Cup" };
  const COMP_SHORT = { EPL: "EPL", UCL: "UCL", UEL: "UEL", UECL: "UECL", Laliga: "LaLiga", "Serie A": "Serie A", "Fa Cup": "FA Cup" };
  const compLabel = (c) => COMP_SHORT[c] || c;
  let league = load("kickoff.league", "all");
  function renderSchedule() {
    const present = [...new Set(fixtures.map((m) => m.comp))]
      .sort((a, b) => (COMP_ORDER.indexOf(a) + 1 || 99) - (COMP_ORDER.indexOf(b) + 1 || 99));
    if (league !== "all" && !present.includes(league)) league = "all";
    $("leagueFilters").innerHTML = [`<button class="pill" data-league="all" aria-pressed="${league === "all"}">Semua liga</button>`]
      .concat(present.map((c) => `<button class="pill" data-league="${esc(c)}" aria-pressed="${c === league}">${esc(compLabel(c))}</button>`)).join("");
    const list = league === "all" ? fixtures : fixtures.filter((m) => m.comp === league);
    $("scheduleTitle").textContent = league === "all" ? "Semua jadwal" : (COMP_LABEL[league] || league);
    $("scheduleCount").textContent = list.length ? `${list.length} laga` : "";
    $("allMatches").innerHTML = list.length ? matchList(list.slice(0, 200))
      : `<p class="empty"><b>Belum ada jadwal</b>Jadwal diperbarui tiap hari.</p>`;
  }
  $("leagueFilters").addEventListener("click", (e) => {
    const b = e.target.closest("[data-league]"); if (!b) return;
    league = b.dataset.league; save("kickoff.league", league); renderSchedule();
  });

  document.querySelectorAll(".pill[data-filter]").forEach((b) => b.addEventListener("click", () => {
    filter = b.dataset.filter; save("kickoff.filter", filter); renderMatches();
  }));
  document.addEventListener("click", (e) => {
    const b = e.target.closest("[data-nobar]"); if (!b) return;
    nobarMatch = b.dataset.nobar; show("nobar");
  });

  // ---------- NOBAR ----------
  function renderNobar() {
    const cities = [...new Set(nobar.map((e) => e.city))].sort();
    const fbox = $("cityFilters");
    fbox.innerHTML = [`<button class="pill" data-city="" aria-pressed="${!city}">Semua kota</button>`]
      .concat(cities.map((c) => `<button class="pill" data-city="${esc(c)}" aria-pressed="${c === city}">${esc(c)}</button>`)).join("")
      + (nobarMatch ? `<button class="pill" data-clear="1" aria-pressed="true">✕ Satu laga</button>` : "");

    let list = nobar.filter((e) => !city || e.city === city);
    if (nobarMatch) list = list.filter((e) => matchKey(e.home, e.away) === nobarMatch);
    // Live distance (computed on the phone; the location never leaves it).
    for (const e of list) e.km = userPos && e.lat && e.lng ? distanceKm(userPos, e) : null;
    if (userPos) list = [...list].sort((a, b) => (a.km ?? 1e9) - (b.km ?? 1e9) || a.at - b.at);
    renderNearBar();
    const box = $("nobarList");
    if (!list.length) {
      box.innerHTML = `<p class="empty"><b>Belum ada nobar${city ? " di " + esc(city) : ""}</b>Info nobar biasanya muncul 1–3 hari sebelum laga. Cek lagi nanti ya.</p>`;
    } else {
      let html = "", last = "";
      for (const e of list) {
        const k = matchKey(e.home, e.away) + e.date;
        if (!userPos && k !== last) {      // grouped by match; flat "nearest first" when sorting by distance
          last = k;
          html += `<div class="day">${esc(e.home)} vs ${esc(e.away)} · ${esc(dayLabel(e.at))}, ${esc(e.kickoff)}</div>`;
        }
        const dist = e.km == null ? "" : `<span class="tag km">📍 ± ${fmtKm(e.km)}${e.geo === "area" ? " · perkiraan area" : ""}</span>`;
        html += `<article class="nobar">
          ${userPos ? `<div class="vs">${esc(e.home)} vs ${esc(e.away)} · ${esc(dayLabel(e.at))}, ${esc(e.kickoff)}</div>` : ""}
          <div class="venue">${esc(e.venue)} ${dist}</div>
          <div class="where">${esc(e.city)}${e.address ? " · " + esc(e.address) : ""}</div>
          <dl class="facts">
            ${e.open ? `<dt>Buka</dt><dd>${esc(e.open)} WIB · KO ${esc(e.kickoff)}</dd>` : `<dt>Kick-off</dt><dd>${esc(e.kickoff)} WIB</dd>`}
            ${e.price ? `<dt>HTM</dt><dd>${esc(e.price)}</dd>` : ""}
            ${e.type ? `<dt>Tempat</dt><dd>${esc(e.type)}</dd>` : ""}
            ${e.organiser ? `<dt>Oleh</dt><dd>${esc(e.organiser)}</dd>` : ""}
          </dl>
          <div class="btn-links">
            <a class="link-btn" href="${esc(routeUrl(e))}" target="_blank" rel="noopener">Rute 🧭</a>
            ${/^https:\/\/www\.instagram\.com\//.test(e.post) ? `<a class="link-btn" href="${esc(e.post)}" target="_blank" rel="noopener">Info &amp; reservasi ↗</a>` : ""}
          </div>
        </article>`;
      }
      box.innerHTML = html;
    }
    $("nobarUpdated").textContent = nobarUpdated ? `Dicek otomatis dari Instagram: ${nobarUpdated} WIB · tiap Selasa & Jumat` : "";
    const c = $("nobarCount");
    c.hidden = !nobar.length; c.textContent = nobar.length;
  }

  // ---------- distance to nobar ----------
  let userPos = null, watchId = null;
  function distanceKm(a, e) {                       // haversine, straight line
    const R = 6371, rad = (x) => (x * Math.PI) / 180;
    const dLat = rad(+e.lat - a.lat), dLng = rad(+e.lng - a.lng);
    const h = Math.sin(dLat / 2) ** 2 + Math.cos(rad(a.lat)) * Math.cos(rad(+e.lat)) * Math.sin(dLng / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }
  const fmtKm = (km) => (km < 1 ? `${Math.max(100, Math.round(km * 10) * 100)} m` : `${km < 10 ? km.toFixed(1).replace(".", ",") : Math.round(km)} km`);
  function routeUrl(e) {                            // Google Maps directions: free link, no API
    const dest = e.lat && e.lng ? `${e.lat},${e.lng}` : [e.venue, e.address, e.city].filter(Boolean).join(", ");
    return "https://www.google.com/maps/dir/?api=1&destination=" + encodeURIComponent(dest);
  }
  function renderNearBar() {
    const btn = $("nearBtn"), st = $("nearStatus");
    if (!("geolocation" in navigator)) { btn.hidden = true; return; }
    btn.textContent = userPos ? "✕ Urutan normal" : "📍 Urutkan dari terdekat";
    btn.setAttribute("aria-pressed", !!userPos);
    if (userPos) {
      const withCoords = nobar.filter((e) => e.lat && e.lng).length;
      st.textContent = withCoords ? "Jarak garis lurus dari lokasimu sekarang · diperbarui saat kamu bergerak"
        : "Lokasi venue belum tersedia; pakai tombol Rute untuk arah.";
    }
  }
  $("nearBtn").addEventListener("click", () => {
    if (userPos || watchId !== null) {                // turn off
      if (watchId !== null) navigator.geolocation.clearWatch(watchId);
      watchId = null; userPos = null; $("nearStatus").textContent = ""; renderNobar(); return;
    }
    $("nearStatus").textContent = "Mencari lokasimu…";
    watchId = navigator.geolocation.watchPosition(
      (p) => { userPos = { lat: p.coords.latitude, lng: p.coords.longitude }; renderNobar(); },
      (err) => {
        if (err.code === 1 || !userPos) {         // denied, or never got a fix: stop
          navigator.geolocation.clearWatch(watchId); watchId = null; userPos = null;
          $("nearStatus").textContent = err.code === 1 ? "Izin lokasi ditolak. Aktifkan di pengaturan browser untuk melihat jarak."
            : "Lokasi tidak bisa didapat. Coba lagi sebentar.";
          renderNobar();
        }
        // A brief GPS blip while we already have a position: keep the last one, keep watching.
      },
      { enableHighAccuracy: false, maximumAge: 60000, timeout: 30000 });
  });

  $("cityFilters").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.dataset.clear) nobarMatch = null;
    else { city = b.dataset.city; save("kickoff.city", city); syncSoon(); }
    renderNobar(); renderPrefs();
  });

  // ---------- KLUBKU ----------
  const allTeams = () => [...new Set(fixtures.flatMap((m) => [m.home, m.away]))].sort((a, b) => a.localeCompare(b));
  function renderChips() {
    $("chips").innerHTML = clubs.length
      ? clubs.map((c, i) => `<button class="chip" data-i="${i}" aria-label="Hapus ${esc(c)}">${logoHtml(c)}${esc(c)}<span class="x">✕</span></button>`).join("")
      : `<p class="sub" style="margin:0">Belum ada klub. Cari di bawah untuk menambahkan.</p>`;
  }
  function renderResults() {
    const q = norm($("search").value), box = $("results");
    if (!q) { box.innerHTML = ""; return; }
    const hits = allTeams().filter((t) => norm(t).includes(q) && !isMine(t)).slice(0, 12);
    box.innerHTML = hits.length
      ? hits.map((t) => `<li><button data-team="${esc(t)}">${logoHtml(t)}<span>${esc(t)}</span><span class="add">+ Tambah</span></button></li>`).join("")
      : `<li class="sub" style="padding:10px 8px">Klub tidak ditemukan.</li>`;
  }
  function renderPrefs() {
    $("prefBig").checked = prefs.big;
    $("prefNobar").checked = prefs.nobar;
    $("cityLabel").textContent = city || "Belum dipilih (pilih di tab Nobar)";
  }
  function setClubs(next) {
    clubs = next; save("kickoff.clubs", clubs);
    renderAll(); syncSoon();
  }
  $("chips").addEventListener("click", (e) => {
    const b = e.target.closest(".chip"); if (!b) return;
    const removed = clubs[+b.dataset.i];
    setClubs(clubs.filter((_, i) => i !== +b.dataset.i)); toast(`${removed} dihapus`);
  });
  $("results").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-team]"); if (!b) return;
    setClubs([...clubs, b.dataset.team]); $("search").value = ""; renderResults();
    toast(`Mengikuti ${b.dataset.team}`);
  });
  $("search").addEventListener("input", renderResults);
  for (const [id, key] of [["prefBig", "big"], ["prefNobar", "nobar"]]) {
    $(id).addEventListener("change", (e) => { prefs[key] = e.target.checked; save("kickoff.prefs", prefs); renderStatus(); syncSoon(); });
  }

  // ---------- views ----------
  function show(v) {
    view = v;
    for (const name of ["big", "jadwal", "nobar", "klub"]) $("view-" + name).hidden = name !== v;
    document.querySelectorAll("nav.tabs button").forEach((b) => b.setAttribute("aria-selected", b.dataset.view === v));
    if (v === "nobar") renderNobar();
    window.scrollTo({ top: 0 });
  }
  document.querySelectorAll("nav.tabs button").forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.view === "nobar") nobarMatch = null;
    show(b.dataset.view);
  }));
  $("bellBtn").addEventListener("click", () => show("klub"));

  function renderAll() {
    renderHero(); renderMatches(); renderSchedule(); renderChips(); renderResults(); renderNobar(); renderPrefs();
    if (reg) renderStatus();
  }

  // ---------- push notifications ----------
  const supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  let reg = null;

  const b64ToBytes = (b64) => {
    const raw = atob((b64 + "=".repeat((4 - (b64.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  };
  async function post(body) {
    // text/plain avoids a CORS preflight (Google Apps Script can't answer one).
    const res = await fetch(CFG.SUBSCRIBE_URL, { method: "POST", headers: { "Content-Type": "text/plain;charset=utf-8" }, body: JSON.stringify(body) });
    const out = await res.json().catch(() => ({}));
    if (!res.ok || out.ok === false) throw new Error(out.error || `HTTP ${res.status}`);
    return out;
  }
  const currentSub = async () => (reg ? reg.pushManager.getSubscription() : null);
  const payload = (sub) => ({ action: "subscribe", subscription: sub.toJSON(), clubs, prefs: { big: prefs.big, nobar: prefs.nobar, city } });

  async function sync() {
    const sub = await currentSub(); if (!sub) return;
    try { await post(payload(sub)); } catch { toast("Gagal menyimpan pilihanmu. Dicoba lagi saat aplikasi dibuka."); }
  }
  let syncTimer;
  const syncSoon = () => { clearTimeout(syncTimer); syncTimer = setTimeout(sync, 800); };

  async function renderStatus() {
    const sub = await currentSub();
    const on = !!sub && Notification.permission === "granted";
    $("status").classList.toggle("on", on);
    $("bellBtn").classList.toggle("on", on);
    $("statusText").textContent = on ? "Notifikasi aktif" : "Notifikasi mati";
    $("statusSub").textContent = on
      ? (clubs.length || prefs.big
          ? `HP kamu bunyi ±15 menit sebelum ${clubs.length === 1 ? clubs[0] : clubs.length ? "klubmu" : "Big Match"} kick-off${prefs.big && clubs.length ? " + semua Big Match" : ""}.`
          : "Sekarang pilih minimal satu klub di bawah.")
      : "Nyalakan supaya HP kamu bunyi 15 menit sebelum klubmu main, walau aplikasi ditutup.";
    $("enableBtn").hidden = on;
    $("onRow").hidden = !on;
    $("deniedHint").hidden = Notification.permission !== "denied";
  }

  async function enable() {
    const btn = $("enableBtn");
    btn.disabled = true; btn.textContent = "Menyalakan…";
    try {
      if (await Notification.requestPermission() !== "granted") return;
      const sub = (await currentSub()) || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(CFG.VAPID_PUBLIC_KEY) });
      await post(payload(sub));
      toast(clubs.length ? "Notifikasi aktif ✓" : "Notifikasi aktif ✓ Sekarang pilih klubmu.");
    } catch (e) {
      toast("Gagal menyalakan notifikasi: " + e.message);
    } finally {
      btn.disabled = false; btn.textContent = "Nyalakan notifikasi";
      renderStatus();
    }
  }
  async function disable() {
    const sub = await currentSub();
    if (sub) { try { await post({ action: "unsubscribe", subscription: sub.toJSON() }); } catch {} await sub.unsubscribe(); }
    toast("Notifikasi dimatikan"); renderStatus();
  }
  async function test() {
    await reg.showNotification("⚽ Arsenal vs Man City · 15 menit lagi", {
      body: "Kick-off 23:30 WIB · 📺 Vidio · 📍 3 nobar di Jakarta", icon: "icon-192.png", badge: "badge-96.png", vibrate: [200, 100, 200], tag: "test",
    });
  }
  async function initPush() {
    if (!supported) {
      $("enableBtn").hidden = true;
      $(isIOS && !standalone ? "iosHint" : "unsupportedHint").hidden = false;
      return;
    }
    reg = await navigator.serviceWorker.register("sw.js");
    await navigator.serviceWorker.ready;
    $("enableBtn").addEventListener("click", enable);
    $("offBtn").addEventListener("click", disable);
    $("testBtn").addEventListener("click", test);
    await renderStatus();
    sync();
  }

  // ---------- start ----------
  renderAll();
  loadFixtures();
  loadNobar();
  initPush().catch((e) => toast("Error: " + e.message));
  setInterval(renderHero, 60e3);   // keep the countdown fresh
})();
