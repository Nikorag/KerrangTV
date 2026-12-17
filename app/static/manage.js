"use strict";
/* Libraries, Styles, AI Curation and per-channel assets / look.
   Runs inside the admin page and reuses its helpers ($, $$, esc, api, toast, dur, ago, thumb, statusBadge, catLabel, CH, chName). */
const MGR = (() => {
  const qs = o => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== "" && v != null)).toString();
  const list = s => String(s || "").split(",").map(x => x.trim()).filter(Boolean);
  const hours = s => (s / 3600).toFixed(1);
  const yt = id => "https://www.youtube.com/watch?v=" + encodeURIComponent(id);
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const opts = (rows, sel, none) => (none != null ? `<option value="">${esc(none)}</option>` : "") +
    rows.map(r => `<option value="${esc(r[0])}" ${String(r[0]) === String(sel) ? "selected" : ""}>${esc(r[1])}</option>`).join("");

  /* ---------- one dialog for every small form ---------- */
  let onSave = null;
  function dialog(title, body, save, saveLabel = "Save", wide = false) {
    $("#mg-title").textContent = title;
    $("#mg-body").innerHTML = body;
    $("#mg-err").textContent = "";
    $("#mg-dlg").style.width = wide ? "min(900px,95vw)" : "";
    $("#mg-save").textContent = saveLabel;
    $("#mg-save").style.display = save ? "" : "none";
    onSave = save;
    if (!$("#mg-dlg").open) $("#mg-dlg").showModal();
  }
  const closeDlg = () => $("#mg-dlg").close();

  /* ---------- channels (for assignment) ---------- */
  let CHANS = [];
  async function loadChans() { CHANS = (await api("/api/channels")).channels.filter(c => !c.archived && c.kind !== "jellyfin"); return CHANS; }
  const chanChecks = (cls, picked) => CHANS.map(c =>
    `<label><input type="checkbox" class="${cls}" value="${esc(c.slug)}" ${picked.includes(c.slug) ? "checked" : ""}> ${esc(c.name)}</label>`).join("") || '<span class="dim">No channels.</span>';

  /* ================= Libraries ================= */
  const LB = {
    sel: null, libs: [], dflt: null, pg: 0, per: 50, total: 0, rows: {},
    async load() {
      await loadChans();
      const d = await api("/api/libraries");
      LB.libs = d.libraries; LB.dflt = d.default;
      if (LB.sel != null && !LB.libs.some(l => l.id === LB.sel)) LB.sel = null;
      LB.sel == null ? LB.list() : await LB.detail();
    },
    list() {
      $("#lb-body").innerHTML = `<div class="panel"><h2>Libraries</h2>
        <div class="row"><button class="b p" id="lb-new">New library</button><button class="b" id="lb-imp">Import a library file</button><input type="file" id="lb-file" accept=".json,application/json" style="display:none">
        <button class="b" id="lb-dups">Find duplicate songs</button>
        <span class="dim small grow">A library is a named collection of tracks. A channel plays only from the libraries assigned to it. Tracks can sit in several libraries, and deleting a library never deletes tracks.</span></div>
        <div class="cards">${LB.libs.map(l => `<div class="card" data-id="${l.id}">
          <div><b>${esc(l.name)}</b> ${l.default ? '<span class="badge cat" title="New videos are added here unless you choose another library">default</span>' : ""}
            ${l.genre ? `<span class="badge">${esc(l.genre)}</span>` : ""}${l.era ? `<span class="badge">${esc(l.era)}</span>` : ""}</div>
          <div class="small dim">${esc(l.description || "")}</div>
          <div class="small">${l.tracks} track${l.tracks === 1 ? "" : "s"} &middot; ${l.playable} playable &middot; ${hours(l.seconds)} h</div>
          <div class="small">On: ${l.channels.length ? l.channels.map(s => `<span class="badge">${esc(chName(s))}</span>`).join(" ") : '<span class="dim">no channel yet</span>'}</div>
          <div class="row" style="margin:6px 0 0"><button class="b p" data-a="open">Open</button><button class="b" data-a="edit">Edit</button><button class="b" data-a="dup">Duplicate</button>
            <a class="b" style="text-decoration:none" href="/api/libraries/${l.id}/export" download>Export</a><button class="b d" data-a="del">Delete</button></div></div>`).join("")}</div></div>
        <div class="panel" id="lb-dup-out" style="display:none"></div>`;
    },
    form(l) {
      const v = l || {};
      dialog(l ? "Edit " + l.name : "New library", `<div class="form"><label>Name</label><input id="lbf-name" type="text" maxlength="80" value="${esc(v.name || "")}">
        <label>Description</label><input id="lbf-desc" type="text" value="${esc(v.description || "")}">
        <label>Genre</label><input id="lbf-genre" type="text" value="${esc(v.genre || "")}" placeholder="optional, e.g. pop-punk">
        <label>Era</label><input id="lbf-era" type="text" value="${esc(v.era || "")}" placeholder="optional, e.g. 2000s">
        <label>Artwork URL</label><input id="lbf-art" type="text" value="${esc(v.artwork_url || "")}" placeholder="optional"></div>`, async () => {
        const b = {name: $("#lbf-name").value, description: $("#lbf-desc").value, genre: $("#lbf-genre").value, era: $("#lbf-era").value, artwork_url: $("#lbf-art").value};
        if (l) await api("/api/libraries/" + l.id, {method: "PATCH", json: b}); else { const r = await api("/api/libraries", {method: "POST", json: b}); LB.sel = r.library.id; LB.pg = 0; }
        closeDlg(); toast("Saved"); await LB.load();
      });
    },
    async remove(l) {
      if (!confirm(`Delete the library "${l.name}"? Its tracks stay in the catalogue and in any other library.`)) return;
      try { await api("/api/libraries/" + l.id, {method: "DELETE"}); }
      catch (e) { if (!confirm(e.message + "\n\nDelete it anyway?")) return; await api("/api/libraries/" + l.id + "?force=1", {method: "DELETE"}); }
      toast("Library deleted"); LB.sel = null; await LB.load();
    },
    async detail() {
      const l = LB.libs.find(x => x.id === LB.sel);
      const [st] = await Promise.all([api(`/api/libraries/${l.id}/stats`)]);
      const s = st.stats;
      const p = qs({q: $("#lt-q") ? $("#lt-q").value : "", status: $("#lt-status") ? $("#lt-status").value : "", sort: $("#lt-sort") ? $("#lt-sort").value : "artist", limit: LB.per, offset: LB.pg * LB.per});
      const t = await api(`/api/libraries/${l.id}/tracks?${p}`);
      LB.total = t.total; LB.rows = Object.fromEntries(t.items.map(i => [i.id, i]));
      const keep = ["lt-q", "lt-status", "lt-sort"].map(id => $("#" + id) ? $("#" + id).value : null);
      const others = LB.libs.filter(x => x.id !== l.id);
      $("#lb-body").innerHTML = `<div class="panel"><div class="row"><button class="b" id="lb-back">&larr; All libraries</button><h2 style="margin:0">${esc(l.name)}</h2>
          ${l.default ? '<span class="badge cat">default</span>' : ""}<span class="grow"></span><button class="b" data-a="edit">Edit</button></div>
        <p class="dim small">${esc(l.description || "")}</p>
        <div class="tiles"><div class="tile"><b>${s.tracks}</b><span>Tracks</span><small>${s.playable} playable</small></div><div class="tile"><b>${s.artists}</b><span>Artists</span></div>
          <div class="tile"><b>${s.hours}</b><span>Hours</span></div><div class="tile"><b style="color:${s.unavailable ? "var(--bad)" : "inherit"}">${s.unavailable}</b><span>Unavailable</span><small>${s.unchecked} unchecked</small></div></div>
        <div class="small"><b>Plays on:</b> <span class="checks" id="lb-chans">${chanChecks("lb-ch", s.channels)}</span></div>
        <div class="small dim" style="margin-top:6px">${s.decades.map(([d, n]) => `${esc(d)}: ${n}`).join(" &middot; ")}${s.top_artists.length ? "<br>Top artists: " + s.top_artists.map(([a, n]) => `${esc(a)} (${n})`).join(", ") : ""}</div></div>
        <div class="panel"><h2>Tracks</h2>
        <div class="row"><input type="search" id="lt-q" class="grow" placeholder="Search artist or title..."><select id="lt-status"><option value="">Any status</option><option value="problem">Unavailable / problem</option></select>
          <select id="lt-sort"><option value="artist">Sort: artist</option><option value="title">title</option><option value="year">year</option><option value="added">recently added</option><option value="plays">most played</option></select></div>
        <div class="row small"><span class="dim">${t.total} track${t.total === 1 ? "" : "s"}</span><span class="grow"></span><span class="dim">With selected:</span>
          <button class="b" data-a="rm">Remove from library</button>
          <select id="lt-copy"><option value="">Copy to...</option>${opts(others.map(o => [o.id, o.name]))}</select>
          <select id="lt-move"><option value="">Move to...</option>${opts(others.map(o => [o.id, o.name]))}</select>
          <button class="b" data-a="dups">Duplicates here</button></div>
        <div class="scroll"><table id="lt-tab"><tr><th><input type="checkbox" id="lt-all"></th><th></th><th>Artist</th><th>Title</th><th>Year</th><th>Genre</th><th class="n">Length</th><th>Status</th></tr>
        ${t.items.map(i => `<tr class="${i.enabled ? "" : "off"}"><td><input type="checkbox" class="lt-sel" value="${i.id}"></td><td>${thumb(i)}</td><td>${esc(i.artist)}</td><td>${esc(i.title)}</td><td>${i.year || ""}</td><td>${esc(i.genre)}</td><td class="n">${dur(i.duration)}</td><td>${statusBadge(i)}</td></tr>`).join("") || '<tr><td colspan="8" class="dim">No tracks yet. Add some below, or use "Add content" and choose this library.</td></tr>'}</table></div>
        <div class="row" style="margin-top:10px"><button class="b" id="lt-prev">&larr; Prev</button><span class="dim" id="lt-pg">Page ${LB.pg + 1} of ${Math.max(1, Math.ceil(t.total / LB.per))}</span><button class="b" id="lt-next">Next &rarr;</button></div></div>
        <div class="panel"><h2>Add tracks already in the catalogue</h2>
        <div class="row"><input type="search" id="la-q" class="grow" placeholder="Search every track..."><button class="b p" id="la-go">Search</button></div><div class="scroll"><table id="la-res"></table></div></div>
        <div class="panel" id="lb-dup-out" style="display:none"></div>`;
      ["lt-q", "lt-status", "lt-sort"].forEach((id, n) => { if (keep[n] != null) $("#" + id).value = keep[n]; });
    },
    async dups(ref) {
      const d = await api(ref == null ? "/api/catalogue/duplicates" : `/api/libraries/${ref}/duplicates`);
      const box = $("#lb-dup-out"); box.style.display = "";
      box.innerHTML = `<h2>Duplicate songs</h2>` + (d.groups.length ? d.groups.map(g => `<table style="margin-bottom:10px">${g.map(i => `<tr><td>${thumb(i)}</td><td>${what(i)} <span class="dim small">${esc(i.video_id || "")}</span></td><td class="n">${dur(i.duration)}</td><td>${statusBadge(i)}</td></tr>`).join("")}</table>`).join("") : '<p class="dim">No duplicates found.</p>');
      box.scrollIntoView({behavior: "smooth"});
    },
    sel_ids: () => $$(".lt-sel:checked").map(c => +c.value),
    wire() {
      const root = $("#lb-body");
      root.addEventListener("click", async e => {
        const b = e.target.closest("button"); if (!b) return;
        const card = b.closest(".card"); const l = LB.libs.find(x => x.id === (card ? +card.dataset.id : LB.sel));
        try {
          if (b.id === "lb-new") return LB.form(null);
          if (b.id === "lb-imp") return $("#lb-file").click();
          if (b.id === "lb-dups") return LB.dups(null);
          if (b.id === "lb-back") { LB.sel = null; LB.pg = 0; return LB.load(); }
          if (b.id === "lt-prev") { if (LB.pg > 0) { LB.pg--; await LB.detail(); } return; }
          if (b.id === "lt-next") { if ((LB.pg + 1) * LB.per < LB.total) { LB.pg++; await LB.detail(); } return; }
          if (b.id === "la-go") return LB.search();
          if (b.classList.contains("sadd")) { await api(`/api/libraries/${LB.sel}/tracks`, {method: "POST", json: {ids: [+b.dataset.id]}}); b.outerHTML = '<span class="badge ok">added</span>'; return; }
          const a = b.dataset.a; if (!a) return;
          if (a === "open") { LB.sel = l.id; LB.pg = 0; return LB.load(); }
          if (a === "edit") return LB.form(l);
          if (a === "dup") { await api(`/api/libraries/${l.id}/duplicate`, {method: "POST", json: {}}); toast("Library duplicated"); return LB.load(); }
          if (a === "del") return LB.remove(l);
          if (a === "dups") return LB.dups(LB.sel);
          if (a === "rm") {
            const ids = LB.sel_ids(); if (!ids.length) return toast("Select some tracks first", true);
            if (!confirm(`Remove ${ids.length} track(s) from "${l.name}"? They stay in the catalogue.`)) return;
            const r = await api(`/api/libraries/${l.id}/tracks/remove`, {method: "POST", json: {ids}}); toast(`Removed ${r.removed}`); return LB.load();
          }
        } catch (err) { /* the toast already says why */ }
      });
      root.addEventListener("change", async e => {
        const t = e.target;
        try {
          if (t.id === "lb-file") { const f = t.files[0]; if (!f) return; const data = JSON.parse(await f.text()); const r = await api("/api/libraries/import", {method: "POST", json: {export: data}}); toast(`Imported ${r.library ? r.library.name : "library"}`); t.value = ""; return LB.load(); }
          if (t.id === "lt-all") return $$(".lt-sel").forEach(c => c.checked = t.checked);
          if (["lt-status", "lt-sort"].includes(t.id)) { LB.pg = 0; return LB.detail(); }
          if (t.id === "lt-copy" || t.id === "lt-move") {
            const ids = LB.sel_ids(), to = t.value; t.value = ""; if (!to) return;
            if (!ids.length) return toast("Select some tracks first", true);
            const mv = t.id === "lt-move"; await api(`/api/libraries/${LB.sel}/tracks/${mv ? "move" : "copy"}`, {method: "POST", json: {to: +to, ids}});
            toast(`${mv ? "Moved" : "Copied"} ${ids.length} track(s)`); return LB.load();
          }
          if (t.classList.contains("lb-ch")) {
            const c = CHANS.find(x => x.slug === t.value), cur = c.libraries.map(x => x.id).filter(x => x !== LB.sel);
            await api(`/api/channels/${c.slug}/libraries`, {method: "PUT", json: {libraries: t.checked ? [...cur, LB.sel] : cur}});
            toast(`${c.name} ${t.checked ? "now plays" : "no longer plays"} this library`); await LB.load();
          }
        } catch (err) { if (t.classList.contains("lb-ch")) t.checked = !t.checked; }
      });
      let to; root.addEventListener("input", e => { if (e.target.id === "lt-q") { clearTimeout(to); to = setTimeout(() => { LB.pg = 0; LB.detail().then(() => { const q = $("#lt-q"); q.focus(); q.setSelectionRange(q.value.length, q.value.length); }); }, 350); } });
      root.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.id === "la-q") LB.search(); });
    },
    async search() {
      const d = await api("/api/items?" + qs({q: $("#la-q").value, category: "music_video", limit: 50, sort: "artist"}));
      $("#la-res").innerHTML = d.items.map(i => `<tr><td>${thumb(i)}</td><td>${what(i)}</td><td>${i.year || ""}</td><td><button class="b sadd" data-id="${i.id}">Add</button></td></tr>`).join("") || '<tr><td class="dim">Nothing found.</td></tr>';
    },
  };

  /* ================= Styles ================= */
  const QUICK = [["repeat_minutes", "Don't repeat a video within (min)", "number"], ["artist_gap", "Artist separation (items)", "number"],
    ["interstitial_every", "Interstitial after every N videos", "number", "0 = never"], ["interstitial_max_consecutive", "Max consecutive interstitials", "number"],
    ["interstitial_repeat_minutes", "Don't repeat an interstitial within (min)", "number"], ["lookahead_items", "Items planned ahead", "number"], ["timezone", "Timezone", "text"]];
  const LISTS = [["exclude_genres", "Never play these genres"], ["exclude_artists", "Never play these artists"], ["exclude_tracks", "Never play these videos (YouTube ids)"]];
  const STY = {
    rows: [],
    async load() {
      await loadChans();
      STY.rows = (await api("/api/styles")).styles;
      $("#sty-body").innerHTML = `<div class="panel"><h2>Programming styles</h2>
        <div class="row"><button class="b p" id="sty-new">New style</button>
        <span class="dim small grow">A style is a reusable set of scheduling rules: weights by genre, artist, decade or track, time-of-day weighting, hosted blocks and exclusions. Channels follow a style and can override single settings. A style never decides which libraries a channel plays.</span></div>
        <div class="cards">${STY.rows.map(s => `<div class="card" data-id="${s.id}"><div><b>${esc(s.name)}</b></div><div class="small dim">${esc(s.description || "")}</div>
          <div class="small">${Object.keys(s.config).length} setting${Object.keys(s.config).length === 1 ? "" : "s"} set &middot; used by: ${s.channels.length ? s.channels.map(c => `<span class="badge">${esc(chName(c))}</span>`).join(" ") : '<span class="dim">no channel</span>'}</div>
          <div class="row" style="margin:6px 0 0"><button class="b p" data-a="edit">Edit</button><button class="b" data-a="dup">Duplicate</button><button class="b d" data-a="del">Delete</button></div></div>`).join("")}</div></div>`;
    },
    create() {
      dialog("New style", `<div class="form"><label>Name</label><input id="sf-name" type="text" maxlength="80"><label>Description</label><input id="sf-desc" type="text">
        <label>Start from</label><select id="sf-from"><option value="">Empty (the standard defaults)</option>
        ${STY.rows.map(s => `<option value="s:${s.id}">A copy of the style ${esc(s.name)}</option>`).join("")}
        ${CHANS.map(c => `<option value="c:${esc(c.slug)}">The current schedule of ${esc(c.name)}</option>`).join("")}</select></div>`, async () => {
        const f = $("#sf-from").value, b = {name: $("#sf-name").value, description: $("#sf-desc").value};
        if (f.startsWith("s:")) b.from_style = +f.slice(2); else if (f.startsWith("c:")) b.from_channel = f.slice(2); else b.config = {};
        const r = await api("/api/styles", {method: "POST", json: b}); await STY.load(); STY.edit(r.style);
      }, "Create");
    },
    edit(s) {
      const c = s.config, adv = {};
      Object.keys(c).forEach(k => { if (!QUICK.some(q => q[0] === k) && !LISTS.some(q => q[0] === k)) adv[k] = c[k]; });
      dialog("Edit style: " + s.name, `<div class="form"><label>Name</label><input id="sf-name" type="text" maxlength="80" value="${esc(s.name)}"><label>Description</label><input id="sf-desc" type="text" value="${esc(s.description || "")}"></div>
        <h2 style="margin-top:14px">Rules <span class="dim" style="text-transform:none;letter-spacing:0;font-weight:400">&middot; leave blank to use the default</span></h2>
        <div class="form">${QUICK.map(([k, l, t, h]) => `<label>${l}</label><input id="sq-${k}" type="${t}" step="any" value="${esc(c[k] ?? "")}">${h ? `<div class="hint">${h}</div>` : ""}`).join("")}
        ${LISTS.map(([k, l]) => `<label>${l}</label><input id="sl-${k}" type="text" value="${esc((c[k] || []).join(", "))}" placeholder="comma separated">`).join("")}</div>
        <h2 style="margin-top:14px">Weights, dayparts and blocks (JSON)</h2>
        <textarea id="sf-adv" style="min-height:200px" spellcheck="false">${esc(JSON.stringify(adv, null, 1))}</textarea>
        <div class="hint dim small">Keys: genre_weights, artist_weights, decade_weights ("1990s": 2), track_weights (video id: 3), year_weights, dayparts, blocks. Higher weight = played more often; 0 = never.</div>`, async () => {
        let cfg; try { cfg = JSON.parse($("#sf-adv").value || "{}"); } catch (e) { $("#mg-err").textContent = "The JSON is not valid: " + e.message; return; }
        QUICK.forEach(([k, , t]) => { const v = $("#sq-" + k).value.trim(); if (v !== "") cfg[k] = t === "number" ? Number(v) : v; });
        LISTS.forEach(([k]) => { const v = list($("#sl-" + k).value); if (v.length) cfg[k] = v; });
        await api("/api/styles/" + s.id, {method: "PATCH", json: {name: $("#sf-name").value, description: $("#sf-desc").value, config: cfg}});
        closeDlg(); toast("Style saved: channels using it re-plan"); await STY.load();
      }, "Save", true);
    },
    wire() {
      $("#sty-body").addEventListener("click", async e => {
        const b = e.target.closest("button"); if (!b) return;
        try {
          if (b.id === "sty-new") return STY.create();
          const card = b.closest(".card"), s = STY.rows.find(x => x.id === +card.dataset.id), a = b.dataset.a;
          if (a === "edit") return STY.edit(s);
          if (a === "dup") { await api(`/api/styles/${s.id}/duplicate`, {method: "POST", json: {}}); toast("Style duplicated"); return STY.load(); }
          if (a === "del") {
            if (!confirm(`Delete the style "${s.name}"?${s.channels.length ? " The channels using it go back to the standard defaults, keeping their own overrides." : ""}`)) return;
            await api("/api/styles/" + s.id, {method: "DELETE"}); toast("Style deleted"); await STY.load();
          }
        } catch (err) { /* toast shown */ }
      });
    },
  };

  /* ================= per channel: libraries, style, assets, look ================= */
  const CHX = {
    async libsStyle(slug) {
      await loadChans();
      const [libs, styles, cur] = await Promise.all([api("/api/libraries"), api("/api/styles"), api(`/api/channels/${slug}/style`)]);
      const c = CHANS.find(x => x.slug === slug), have = c.libraries.map(x => x.id);
      dialog(`${c.name}: libraries and style`, `<h2>Plays from</h2><div class="checks">${libs.libraries.map(l => `<label><input type="checkbox" class="cl-lib" value="${l.id}" ${have.includes(l.id) ? "checked" : ""}> ${esc(l.name)} <span class="dim small">(${l.playable} playable)</span></label>`).join("<br>")}</div>
        <div class="hint dim small" style="margin:6px 0">A channel only schedules tracks from its libraries. With none ticked it shows its holding slate.</div>
        <h2 style="margin-top:14px">Programming style</h2><div class="row"><select id="cl-style">${opts(styles.styles.map(s => [s.id, s.name]), cur.style ? cur.style.id : "", "No style (standard defaults)")}</select></div>
        <div class="small dim">${cur.overrides.length ? `This channel overrides: ${cur.overrides.map(esc).join(", ")}. <label><input type="checkbox" id="cl-reset"> clear its overrides when saving</label>` : "This channel has no overrides of its own."}</div>`, async () => {
        await api(`/api/channels/${slug}/libraries`, {method: "PUT", json: {libraries: $$(".cl-lib:checked").map(x => +x.value)}});
        await api(`/api/channels/${slug}/style`, {method: "PUT", json: {style: $("#cl-style").value || null, reset_overrides: !!($("#cl-reset") && $("#cl-reset").checked)}});
        closeDlg(); toast("Saved"); await CHS.changed();
      });
    },
    BRAND: [["logo_enabled", "Show logo", "bool"], ["logo_width_pct", "Logo width (% of frame)", "number"], ["logo_margin_x", "Logo margin X", "number"], ["logo_margin_y", "Logo margin Y", "number"], ["logo_opacity", "Logo opacity (0-1)", "number"],
      ["caption_enabled", "Show caption at the start", "bool"], ["caption_start", "Start caption after (s)", "number"], ["caption_seconds", "Start caption shown for (s)", "number"],
      ["caption_end_enabled", "Show caption near the end", "bool"], ["caption_end_before", "End caption this many s before the end", "number"], ["caption_end_seconds", "End caption shown for (s)", "number"], ["caption_margin_x", "Caption margin X", "number"], ["caption_margin_y", "Caption margin Y", "number"],
      ["caption_font", "Caption font", "text"], ["caption_color", "Caption colour", "color"], ["caption_box_color", "Caption box colour", "color"]],
    async assets(slug) {
      const q = "?channel=" + encodeURIComponent(slug);
      const [mine, free, set] = await Promise.all([api(`/api/channels/${slug}/assets`), api("/api/assets?" + qs({unattached: 1, limit: 200})), api("/api/settings" + q)]);
      const look = (set.settings.channel || {}).branding || {}, shared = set.settings.stream || {}, name = chName(slug);
      const row = i => `<tr><td><input type="checkbox" class="as-sel" value="${i.id}"></td><td>${thumb(i)}</td><td>${what(i)}</td><td><span class="badge cat">${catLabel(i.category)}</span></td><td class="n">${dur(i.duration)}</td></tr>`;
      dialog(`${name}: assets and look`, `<h2>Idents, bumpers and promos on this channel</h2>
        <div class="scroll" style="max-height:200px"><table>${mine.assets.map(row).join("") || '<tr><td class="dim">None attached: this channel plays no interstitials.</td></tr>'}</table></div>
        <div class="row" style="margin-top:6px"><button class="b" id="as-detach">Detach selected</button><select id="as-copy">${opts(CHANS.filter(c => c.slug !== slug).map(c => [c.slug, c.name]), "", "Copy all from channel...")}</select></div>
        <h2 style="margin-top:12px">Not attached to any channel</h2>
        <div class="scroll" style="max-height:180px"><table>${free.assets.map(row).join("") || '<tr><td class="dim">Every ident, bumper and promo is attached to a channel.</td></tr>'}</table></div>
        <div class="row" style="margin-top:6px"><button class="b" id="as-attach">Attach selected to ${esc(name)}</button></div>
        <h2 style="margin-top:12px">Look <span class="dim" style="text-transform:none;letter-spacing:0;font-weight:400">&middot; blank uses the shared Stream setting</span></h2>
        <div class="row"><img id="as-logo" src="/logo/${encodeURIComponent(slug)}.png?${Date.now()}" style="height:44px;background:repeating-conic-gradient(#333 0 25%,#222 0 50%) 0/16px 16px;padding:4px;border-radius:4px">
          <input type="file" id="as-file" accept="image/*"><button class="b" id="as-up">Upload logo</button><button class="b" id="as-reset">Restore default logo</button></div>
        <div class="form">${CHX.BRAND.map(([k, l, t]) => {
          const v = look[k], sv = shared[k], ph = sv == null ? "" : String(sv);
          if (t === "bool") return `<label>${l}</label><select id="br-${k}"><option value="">Shared (${sv ? "on" : "off"})</option><option value="1" ${v === true ? "selected" : ""}>On</option><option value="0" ${v === false ? "selected" : ""}>Off</option></select>`;
          if (t === "color") return `<label>${l}</label><div class="row" style="margin:0"><input type="text" id="br-${k}" value="${esc(v ?? "")}" placeholder="${esc(ph)}" maxlength="9" style="width:110px"><span class="dim small">e.g. #FFFFFF</span></div>`;
          return `<label>${l}</label><input type="${t}" step="any" id="br-${k}" value="${esc(v ?? "")}" placeholder="${esc(ph)}">`;
        }).join("")}</div>`, async () => {
        const out = {};
        CHX.BRAND.forEach(([k, , t]) => { const el = $("#br-" + k), v = el.value.trim(); if (v === "") return; out[k] = t === "bool" ? v === "1" : t === "number" ? Number(v) : v; });
        await api("/api/settings" + q, {method: "PUT", json: {channel: {branding: out}}});
        closeDlg(); toast("Saved: the look applies from the next item"); await CHS.changed();
      }, "Save look", true);
      const ids = () => $$(".as-sel:checked").map(c => +c.value);
      const again = () => CHX.assets(slug);
      $("#as-detach").onclick = async () => { if (!ids().length) return toast("Select some assets first", true); await api(`/api/channels/${slug}/assets/detach`, {method: "POST", json: {ids: ids()}}); again(); };
      $("#as-attach").onclick = async () => { if (!ids().length) return toast("Select some assets first", true); await api(`/api/channels/${slug}/assets`, {method: "POST", json: {ids: ids()}}); again(); };
      $("#as-copy").onchange = async e => { if (e.target.value && confirm(`Attach every asset of ${chName(e.target.value)} to ${name} too?`)) { await api(`/api/channels/${slug}/assets/copy`, {method: "POST", json: {from: e.target.value}}); again(); } else e.target.value = ""; };
      $("#as-up").onclick = async () => { const f = $("#as-file").files[0]; if (!f) return toast("Choose an image first", true); await api("/api/logo" + q, {method: "POST", body: f}); $("#as-logo").src = `/logo/${encodeURIComponent(slug)}.png?${Date.now()}`; toast("Logo updated"); };
      $("#as-reset").onclick = async () => { await api("/api/logo" + q, {method: "DELETE"}); $("#as-logo").src = `/logo/${encodeURIComponent(slug)}.png?${Date.now()}`; toast("Default logo restored"); };
    },
  };

  /* ================= AI curation ================= */
  const AI = {
    st: null, jobs: [], sel: null, cands: [], filter: "", timer: null, libs: [],
    async status() {
      try { AI.st = await api("/api/ai/status"); } catch (e) { AI.st = {available: false}; }
      $("#nav [data-tab=ai]").style.display = AI.st.available ? "" : "none";
      return AI.st;
    },
    async load() {
      await AI.status();
      if (!AI.st.available) { $("#ai-body").innerHTML = `<div class="panel"><h2>AI curation</h2><p class="dim">AI curation is switched off${AI.st.reason ? ": " + esc(AI.st.reason) : ""}. The rest of the app works without it.</p></div>`; return; }
      AI.libs = (await api("/api/libraries")).libraries;
      AI.jobs = (await api("/api/ai/jobs")).jobs;
      if (AI.sel != null && !AI.jobs.some(j => j.id === AI.sel)) AI.sel = null;
      AI.draw();
      if (AI.sel != null) await AI.review();
      clearTimeout(AI.timer);
      if (AI.jobs.some(j => j.running || ["queued", "running"].includes(j.status))) AI.timer = setTimeout(() => { if (active() === "ai") AI.load(); }, 2500);
    },
    draw() {
      const s = AI.st;
      $("#ai-body").innerHTML = `<div class="panel"><h2>Suggest tracks</h2>
        <p class="dim small">Describe the music you want. The AI proposes artists and songs; every suggestion is then matched to a real YouTube video and checked. Nothing enters a library until you approve it. Model: <b>${esc(s.model)}</b></p>
        <textarea id="ai-prompt" style="min-height:80px;font-family:inherit" placeholder="e.g. 50 melodic pop-punk and emo anthems from 2000 to 2008, no more than two songs per band"></textarea>
        <div class="row" style="margin-top:8px"><label>How many <input type="number" id="ai-target" min="1" max="${s.max_target}" value="50" style="width:80px"></label>
          <label>Into library <select id="ai-lib">${opts(AI.libs.map(l => [l.id, l.name]), AI.libs.find(l => l.default)?.id)}</select></label>
          <button class="b p" id="ai-go">Find tracks</button></div>
        <details><summary class="dim small" style="cursor:pointer">Advanced</summary><div class="form" style="margin-top:8px">
          <label>Eras</label><input id="ai-eras" type="text" placeholder="comma separated, e.g. 1990s, 2000s"><label>Genres</label><input id="ai-genres" type="text" placeholder="comma separated">
          <label>Years from / to</label><div class="row" style="margin:0"><input id="ai-from" type="number" style="width:90px"><input id="ai-to" type="number" style="width:90px"></div>
          <label>Max per artist</label><input id="ai-max" type="number" min="1" value="3" style="width:90px"><label>Leave out artists</label><input id="ai-ex" type="text" placeholder="comma separated"></div></details></div>
        <div class="panel"><h2>Jobs</h2><div class="scroll"><table><tr><th>#</th><th>Request</th><th>Status</th><th>Progress</th><th></th></tr>
        ${AI.jobs.map(j => { const run = j.running || ["queued", "running"].includes(j.status); return `<tr data-id="${j.id}" class="${j.id === AI.sel ? "" : ""}"><td>${j.id}</td><td>${esc(j.prompt.slice(0, 90))}${j.prompt.length > 90 ? "..." : ""}</td>
          <td><span class="badge ${j.status === "completed" ? "ok" : ["failed", "cancelled"].includes(j.status) ? "bad" : j.status === "interrupted" ? "warn" : "playing"}">${esc(j.status)}</span>${j.note ? `<div class="small dim">${esc(j.note)}</div>` : ""}${j.error ? `<div class="small" style="color:var(--bad)">${esc(j.error)}</div>` : ""}</td>
          <td style="min-width:160px">${j.found} / ${j.target} found &middot; batch ${j.batches}<div class="bar"><i style="width:${Math.min(100, j.found / Math.max(1, j.target) * 100)}%"></i></div></td>
          <td style="white-space:nowrap"><button class="b p" data-a="open">Review</button> ${run ? '<button class="b" data-a="cancel">Cancel</button>' : '<button class="b" data-a="resume">Resume</button> <button class="b d" data-a="del">Delete</button>'}</td></tr>`; }).join("") || '<tr><td class="dim">No jobs yet.</td></tr>'}</table></div></div>
        <div id="ai-review"></div>`;
    },
    async review() {
      const j = AI.jobs.find(x => x.id === AI.sel); if (!j) return;
      const d = await api(`/api/ai/jobs/${j.id}/candidates?` + qs({status: AI.filter, limit: 500}));
      AI.cands = d.candidates;
      const c = j.counts || {}, n = k => c[k] || 0;
      $("#ai-review").innerHTML = `<div class="panel"><h2>Review job ${j.id}</h2>
        <div class="row small"><span>${n("proposed")} proposed &middot; ${n("approved")} approved &middot; ${n("rejected")} rejected &middot; ${n("imported")} imported${n("duplicate") ? ` &middot; ${n("duplicate")} already in the catalogue` : ""}</span><span class="grow"></span>
          <select id="rv-filter"><option value="">All</option>${["proposed", "approved", "rejected", "imported", "duplicate"].map(s => `<option ${AI.filter === s ? "selected" : ""}>${s}</option>`).join("")}</select>
          <button class="b" id="rv-verified" title="Approve proposed tracks that matched cleanly: a good score and no warnings">Approve all verified</button>
          <select id="rv-lib">${opts(AI.libs.map(l => [l.id, l.name]), j.library_id || AI.libs.find(l => l.default)?.id)}</select>
          <button class="b p" id="rv-import" ${n("approved") ? "" : "disabled"}>Import ${n("approved")} approved</button></div>
        <div class="scroll"><table id="rv-tab"><tr><th></th><th>Suggested</th><th>Matched video</th><th class="n">Length</th><th>Confidence</th><th>Notes</th><th>Status</th><th></th></tr>
        ${AI.cands.map(x => `<tr data-id="${x.id}" class="${x.status === "rejected" ? "off" : ""}"><td>${x.thumbnail ? `<img class="th" loading="lazy" src="${esc(x.thumbnail)}" alt="">` : '<div class="th" style="width:64px;aspect-ratio:16/9;background:#000"></div>'}</td>
          <td><b>${esc(x.artist)}</b> &ndash; ${esc(x.title)}<div class="small dim">${x.year || ""} ${esc(x.genre || "")}</div></td>
          <td>${x.video_id ? `<a target="_blank" rel="noopener" href="${yt(x.video_id)}">${esc(x.found_title || x.video_id)}</a><div class="small dim">${esc(x.channel || "")}</div>` : '<span class="dim">no video found</span>'}</td>
          <td class="n">${x.duration ? dur(x.duration) : ""}</td><td><span class="badge ${x.confidence >= 0.75 ? "ok" : x.confidence >= 0.45 ? "warn" : "bad"}">${Math.round((x.confidence || 0) * 100)}%</span></td>
          <td class="small">${x.warnings.map(w => `<div>${esc(w)}</div>`).join("")}</td><td><span class="badge ${x.status === "approved" || x.status === "imported" ? "ok" : x.status === "rejected" ? "bad" : ""}">${esc(x.status)}</span></td>
          <td style="white-space:nowrap">${["imported", "duplicate"].includes(x.status) ? "" : `${x.status === "approved" ? "" : '<button class="b" data-a="ok" ' + (x.video_id ? "" : "disabled") + ">Approve</button> "}${x.status === "rejected" ? "" : '<button class="b" data-a="no">Reject</button> '}<button class="b" data-a="edit">Edit</button> <button class="b" data-a="alt">Find another</button>`}</td></tr>`).join("") || '<tr><td colspan="8" class="dim">Nothing here yet.</td></tr>'}</table></div></div>`;
    },
    controls() {
      const o = {}, l = id => list($("#" + id).value), n = id => $("#" + id).value;
      if (l("ai-eras").length) o.eras = l("ai-eras"); if (l("ai-genres").length) o.genres = l("ai-genres"); if (l("ai-ex").length) o.exclude_artists = l("ai-ex");
      if (n("ai-from")) o.year_from = +n("ai-from"); if (n("ai-to")) o.year_to = +n("ai-to"); if (n("ai-max")) o.max_per_artist = +n("ai-max");
      return o;
    },
    edit(x) {
      dialog("Edit suggestion", `<div class="form"><label>Artist</label><input id="ae-artist" type="text" value="${esc(x.artist)}"><label>Title</label><input id="ae-title" type="text" value="${esc(x.title)}">
        <label>Year</label><input id="ae-year" type="number" value="${x.year || ""}"><label>Genre</label><input id="ae-genre" type="text" value="${esc(x.genre || "")}"></div>
        <p class="dim small">This changes the details that will be saved with the track. To change the video, use "Find another".</p>`, async () => {
        await api("/api/ai/candidates/" + x.id, {method: "PATCH", json: {artist: $("#ae-artist").value, title: $("#ae-title").value, year: $("#ae-year").value, genre: $("#ae-genre").value}});
        closeDlg(); await AI.load();
      });
    },
    async alternatives(x) {
      dialog("Finding other videos...", '<p class="dim">Searching YouTube...</p>', null);
      let d; try { d = await api(`/api/ai/candidates/${x.id}/alternatives`, {method: "POST"}); } catch (e) { closeDlg(); return; }
      dialog(`Another video for ${x.artist} - ${x.title}`, `<div class="scroll" style="max-height:60vh"><table>${d.alternatives.map(a => `<tr><td>${a.thumbnail ? `<img class="th" src="${esc(a.thumbnail)}" alt="">` : ""}</td>
        <td><a target="_blank" rel="noopener" href="${yt(a.video_id)}">${esc(a.raw_title || a.title || a.video_id)}</a><div class="small dim">${esc(a.channel || "")} &middot; ${dur(a.duration || 0)}</div></td>
        <td><button class="b p alt-use" data-v="${esc(a.video_id)}">Use this</button></td></tr>`).join("") || '<tr><td class="dim">No other playable videos were found.</td></tr>'}</table></div>`, null, "Save", true);
      $("#mg-body").onclick = async e => { const b = e.target.closest(".alt-use"); if (!b) return; try { await api(`/api/ai/candidates/${x.id}/replace`, {method: "POST", json: {video_id: b.dataset.v}}); closeDlg(); toast("Video replaced"); await AI.load(); } catch (err) { /* toast */ } };
    },
    wire() {
      const root = $("#ai-body");
      root.addEventListener("click", async e => {
        const b = e.target.closest("button"); if (!b) return;
        try {
          if (b.id === "ai-go") {
            const r = await api("/api/ai/jobs", {method: "POST", json: {prompt: $("#ai-prompt").value, target: +$("#ai-target").value, library: +$("#ai-lib").value, controls: AI.controls()}});
            AI.sel = r.job.id; toast("Looking for tracks..."); return AI.load();
          }
          if (b.id === "rv-verified") { const r = await api(`/api/ai/jobs/${AI.sel}/approve-verified`, {method: "POST"}); toast(`Approved ${r.approved} verified track(s)`); return AI.load(); }
          if (b.id === "rv-import") {
            const r = await api(`/api/ai/jobs/${AI.sel}/import`, {method: "POST", json: {library: +$("#rv-lib").value}});
            toast(`Imported ${r.imported} track(s)${r.linked ? `, ${r.linked} already known and linked` : ""}${r.errors.length ? `, ${r.errors.length} failed` : ""}`, r.errors.length > 0 && !r.imported);
            if (r.check_job) api("/api/jobs/" + r.check_job).then(d => watchJob(d.job, false)).catch(() => {});
            return AI.load();
          }
          const tr = b.closest("tr"), a = b.dataset.a; if (!a || !tr) return;
          if (tr.closest("#rv-tab")) {
            const x = AI.cands.find(c => c.id === +tr.dataset.id);
            if (a === "ok" || a === "no") { await api("/api/ai/candidates/" + x.id, {method: "PATCH", json: {status: a === "ok" ? "approved" : "rejected"}}); return AI.load(); }
            if (a === "edit") return AI.edit(x);
            if (a === "alt") return AI.alternatives(x);
          } else {
            const id = +tr.dataset.id;
            if (a === "open") { AI.sel = id; AI.filter = ""; return AI.load(); }
            if (a === "cancel") { await api(`/api/ai/jobs/${id}/cancel`, {method: "POST"}); toast("Stopping after the current track"); return AI.load(); }
            if (a === "resume") {
              const j = AI.jobs.find(x => x.id === id), t = prompt("How many tracks in total should this job find?", j.target); if (t === null) return;
              await api(`/api/ai/jobs/${id}/resume`, {method: "POST", json: {target: +t}}); AI.sel = id; return AI.load();
            }
            if (a === "del") { if (!confirm("Delete this job and its suggestions? Tracks already imported stay in their library.")) return; await api("/api/ai/jobs/" + id, {method: "DELETE"}); if (AI.sel === id) AI.sel = null; return AI.load(); }
          }
        } catch (err) { /* toast shown */ }
      });
      root.addEventListener("change", e => { if (e.target.id === "rv-filter") { AI.filter = e.target.value; AI.review(); } });
    },
  };

  function init() {
    $("#mg-cancel").onclick = closeDlg;
    $("#mg-save").onclick = async () => { if (!onSave) return; $("#mg-save").disabled = true; try { await onSave(); } catch (e) { $("#mg-err").textContent = e.message; } finally { $("#mg-save").disabled = false; } };
    LB.wire(); STY.wire(); AI.wire();
    AI.status();
  }
  const load = tab => ({libraries: LB, styles: STY, ai: AI}[tab] || {load() {}}).load();
  return {init, load, LB, STY, AI, CHX, dialog, loadChans, chanChecks, opts};
})();
