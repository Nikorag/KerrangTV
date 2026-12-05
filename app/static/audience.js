"use strict";
/* Audience Interaction: Overview, Voting, Messages, Requests, Broadcast Graphics.
   Runs inside the admin page and reuses its helpers ($, esc, api, toast, CH, chName, clock, ago, dur). */
const AUD = (() => {
  const V = "/api/v1/admin/audience";
  const SUBS = [["overview", "Overview"], ["voting", "Voting"], ["messages", "Messages"], ["requests", "Requests"], ["graphics", "Broadcast Graphics"]];
  let sub = "overview", busy = false, picked = [];
  const root = () => $("#aud-body");
  const when = t => (t ? new Date(t * 1000).toLocaleString([], {day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit"}) : "");
  const tile = (v, l, s = "") => `<div class="tile"><b>${v}</b><span>${esc(l)}</span>${s ? `<small>${s}</small>` : ""}</div>`;
  const badge = (s, c = "") => `<span class="badge ${c || (["approved", "open", "scheduled", "played", "closed"].includes(s) ? "ok" : ["rejected", "failed", "cancelled", "removed", "deleted"].includes(s) ? "bad" : s === "pending" || s === "unmatched" ? "warn" : "")}">${esc(s)}</span>`;
  const q = p => p + (p.includes("?") ? "&" : "?") + "channel=" + encodeURIComponent(CH);

  function init() {
    $("#aud-nav").innerHTML = SUBS.map(([id, l]) => `<button class="b" data-sub="${id}">${l}</button>`).join("");
    $("#aud-nav").onclick = e => { if (e.target.dataset.sub) go(e.target.dataset.sub); };
    root().addEventListener("click", onClick);
    root().addEventListener("change", onChange);
  }
  function go(id) { sub = id; load(true); }
  async function load(force) {
    if (busy) return;
    busy = true;
    $$("#aud-nav button").forEach(b => b.classList.toggle("p", b.dataset.sub === sub));
    try {
      if (force) root().innerHTML = '<p class="dim">Loading…</p>';
      await ({overview, voting, messages, requests, graphics}[sub])(force);
    } catch (e) { if (force) root().innerHTML = `<p style="color:var(--bad)">${esc(e.message)}</p>`; }
    finally { busy = false; }
  }
  const tick = () => { if (sub !== "graphics" && !root().querySelector("input:focus,textarea:focus,select:focus")) load(false); };

  /* ---------- overview ---------- */
  async function overview() {
    const d = await api(V);
    const s = d.stats, chans = Object.values(d.channels), on = chans.filter(c => c.enabled).length;
    root().innerHTML =
      `<div class="panel row" style="align-items:center;margin-bottom:16px"><b>Audience participation</b>
        <span class="badge ${on === chans.length ? "ok" : on ? "warn" : "bad"}">${on === chans.length ? "ON for all channels" : on ? `ON for ${on} of ${chans.length}` : "OFF"}</span>
        <span class="grow dim small">Off hides the QR codes and ticker, stops new polls and cancels a running one, and closes the phone pages' voting, messages and requests. Playback is not affected.</span>
        <button class="b p" data-act="all-on">Turn on all</button><button class="b d" data-act="all-off">Turn off all</button></div>` +
      (d.warnings.length ? `<div class="panel" style="border-color:var(--warn)">${d.warnings.map(w => `<p style="color:var(--warn);margin:4px 0">${esc(w)}</p>`).join("")}</div>` : "") +
      `<div class="tiles">${tile(s.polls.active, "Active polls", `${s.polls.closed} closed`)}${tile(s.polls.votes, "Votes cast")}
        ${tile(s.messages.pending, "Messages waiting", `${s.messages.approved} approved`)}${tile(s.requests.pending + s.requests.unmatched, "Requests to review", `${s.requests.approved + s.requests.scheduled} queued`)}</div>
      <p class="small dim">Public address: <b>${esc(d.base_url || "none")}</b> (${esc(d.base_source)})</p>
      <div class="grid g2">` + Object.entries(d.channels).map(([slug, c]) => {
        const qr = c.qr, v = c.voting;
        return `<div class="panel"><h2>${esc(c.name)} <span class="dim" style="text-transform:none">&middot; ${c.viewers} watching</span></h2>
          <div class="row"><span class="badge ${c.enabled ? "ok" : "bad"}">${c.enabled ? "participation on" : "participation off"}</span>
            <button class="b ${c.enabled ? "d" : "p"}" data-act="toggle" data-slug="${esc(slug)}" data-on="${c.enabled ? "0" : "1"}">${c.enabled ? "Turn off" : "Turn on"}</button></div>
          <div class="row" style="align-items:flex-start">
            ${qr.png ? `<img src="${esc(qr.png)}?${Date.now()}" alt="QR" style="width:120px;height:120px;image-rendering:pixelated;background:#fff;padding:4px;border-radius:4px">` : `<div class="dim small" style="width:120px">No QR: no public address</div>`}
            <div class="small"><div>On-screen QR: ${badge(qr.active ? "on" : "off", qr.active ? "ok" : "warn")} ${qr.active ? `${esc(qr.corner)} &middot; ${qr.pixels}px` : ""}</div>
            <div class="mono dim" style="word-break:break-all">${esc(qr.url || "")}</div>
            <div>Voting: ${badge(v.enabled ? "enabled" : "disabled", v.enabled ? "ok" : "")} ${v.active ? `poll #${v.active.id} ${badge(v.active.status)}` : v.next_at ? `next ~${clock(v.next_at)}` : ""}</div>
            <div>Messages: ${badge(c.messages.enabled ? "enabled" : "disabled", c.messages.enabled ? "ok" : "")} ${c.messages.auto_approve ? "auto-approve" : "moderated"} &middot; ${c.messages.pending || 0} waiting</div>
            <div>Requests: ${badge(c.requests.enabled ? "enabled" : "disabled", c.requests.enabled ? "ok" : "")} &middot; ${(c.requests.pending || 0) + (c.requests.unmatched || 0)} to review</div></div></div></div>`;
      }).join("") + `</div>
      <div class="grid g2"><div class="panel"><h2>Top requested songs</h2><table>${s.top_songs.map(t => `<tr><td>${esc(t.artist)} &ndash; ${esc(t.title)}</td><td class="n">${t.requests}</td></tr>`).join("") || '<tr><td class="dim">None yet</td></tr>'}</table></div>
      <div class="panel"><h2>Top requested artists</h2><table>${s.top_artists.map(t => `<tr><td>${esc(t.artist)}</td><td class="n">${t.requests}</td></tr>`).join("") || '<tr><td class="dim">None yet</td></tr>'}</table></div></div>`;
  }

  /* ---------- voting ---------- */
  async function voting() {
    const d = await api(q(V + "/polls?limit=30"));
    const mine = d.polls.filter(p => p.channel === CH);
    const act = mine.find(p => ["scheduled", "open"].includes(p.status));
    root().innerHTML = `<div class="grid g2"><div class="panel"><h2>Poll on ${esc(chName(CH))}</h2>` + (act ? pollCard(act, true) :
      `<p class="dim">No poll running. Polls start by themselves at random intervals (see Broadcast Graphics); or start one now.</p>
       <div class="form"><label>Voting window (s)</label><input type="number" id="np-dur" min="30" placeholder="default">
       <label>Minimum votes</label><input type="number" id="np-min" min="1" placeholder="default">
       <label>Show intro ident</label><input type="checkbox" id="np-ident" checked style="justify-self:start">
       <label>Pick tracks</label><div><input type="text" id="np-q" placeholder="Search the channel's tracks (leave empty for a random draw)"><div id="np-res" class="small"></div><div id="np-pick" class="small"></div></div></div>
       <div class="row" style="margin-top:10px"><button class="b p" id="np-go">Start poll</button></div>`) +
      `</div><div class="panel"><h2>History</h2><div class="scroll"><table><tr><th>#</th><th>When</th><th>Status</th><th>Outcome</th><th class="n">Votes</th></tr>` +
      mine.filter(p => p !== act).map(p => `<tr><td>${p.id}</td><td>${when(p.created_at)}</td><td>${badge(p.status)}</td><td class="small">${esc(p.outcome || "")}${p.choices.filter(c => c.winner).map(c => ` &ndash; ${esc(c.artist)}: ${esc(c.title)}`).join("")}</td><td class="n">${p.total_votes}</td></tr>`).join("") +
      `</table></div></div></div>`;
    picked = [];
  }
  function pollCard(p, live) {
    const max = Math.max(1, ...p.choices.map(c => c.votes));
    return `<p>#${p.id} ${badge(p.status)} <span class="small dim">${p.status === "scheduled" ? "opens when the ident ends" : `closes ${clock(p.closes_at)}`} &middot; min ${p.min_votes} vote(s) &middot; ${p.total_votes} cast</span></p>
      ${p.choices.map(c => `<div class="small" style="margin:4px 0">${c.position}. ${esc(c.artist)} &ndash; ${esc(c.title)} <b>${c.votes}</b><div class="bar"><i style="width:${c.votes / max * 100}%"></i></div></div>`).join("")}
      ${live ? `<div class="row" style="margin-top:10px"><button class="b p" data-act="poll-close" data-id="${p.id}">Close now</button><button class="b d" data-act="poll-cancel" data-id="${p.id}">Cancel</button>${p.url ? `<a class="b" style="text-decoration:none" target="_blank" rel="noopener" href="/api/v1/admin/audience/qr/poll/${p.id}.png">QR</a>` : ""}</div>
      <div class="mono dim small" style="word-break:break-all">${esc(p.url || "")}</div>` : ""}`;
  }
  let searchT;
  async function pollSearch(text) {
    clearTimeout(searchT);
    searchT = setTimeout(async () => {
      if (!text.trim()) { $("#np-res").innerHTML = ""; return; }
      const d = await api(q(V + "/polls/candidates?q=" + encodeURIComponent(text)));
      $("#np-res").innerHTML = d.tracks.map(t => `<div><button class="b" data-act="pick" data-id="${t.id}" data-label="${esc(t.artist + " - " + t.title)}">+</button> ${esc(t.artist)} &ndash; ${esc(t.title)}</div>`).join("") || '<span class="dim">No matches</span>';
    }, 250);
  }
  const drawPicked = () => { $("#np-pick").innerHTML = picked.length ? "Chosen: " + picked.map(p => esc(p.label)).join(" · ") + ' <button class="b" data-act="unpick">clear</button>' : ""; };

  /* ---------- messages ---------- */
  let msgFilter = "pending";
  async function messages() {
    const [d, b] = await Promise.all([api(q(V + "/messages?limit=100" + (msgFilter ? "&status=" + msgFilter : ""))), api(V + "/blocks")]);
    root().innerHTML = `<div class="row"><select id="m-filter">${["pending", "approved", "rejected", "deleted", ""].map(s => `<option value="${s}" ${s === msgFilter ? "selected" : ""}>${s || "all"}${s ? " (" + (d.counts[s] || 0) + ")" : ""}</option>`).join("")}</select>
      <button class="b p" data-act="m-approve-all">Approve ticked</button><button class="b" data-act="m-reject-all">Reject ticked</button><span class="dim small">${d.messages.length} shown</span></div>
      <div class="scroll"><table><tr><th></th><th>Time</th><th>Nick</th><th>Message</th><th>Status</th><th></th></tr>` +
      d.messages.map(m => `<tr data-id="${m.id}"><td><input type="checkbox" class="m-sel" value="${m.id}"></td><td class="small">${when(m.created_at)}</td><td>${esc(m.nick)}</td><td>${esc(m.body)}${m.flagged ? ' <span class="badge warn" title="Profanity filter">flagged</span>' : ""}${m.reason ? `<div class="small dim">${esc(m.reason)}</div>` : ""}</td><td>${badge(m.status)}${m.shown_count ? `<div class="small dim">aired ${m.shown_count}x</div>` : ""}</td>
        <td style="white-space:nowrap"><button class="b" data-act="m-set" data-s="approved" data-id="${m.id}">Approve</button> <button class="b" data-act="m-set" data-s="rejected" data-id="${m.id}">Reject</button> <button class="b d" data-act="m-set" data-s="deleted" data-id="${m.id}">Delete</button> <button class="b" data-act="m-block" data-id="${m.id}" title="Block this nickname">Block nick</button> <button class="b" data-act="m-block-dev" data-id="${m.id}" title="Block this device">Block device</button></td></tr>`).join("") +
      `</table></div><div class="panel" style="margin-top:16px"><h2>Blocked</h2>
      <div class="row"><input type="text" id="b-nick" placeholder="Nickname to block"><button class="b" data-act="b-add">Block</button></div>
      <table>${b.blocks.map(x => `<tr><td>${esc(x.kind)}</td><td class="mono">${esc(x.value)}</td><td class="small dim">${esc(x.note || "")}</td><td><button class="b" data-act="b-del" data-id="${x.id}">Remove</button></td></tr>`).join("") || '<tr><td class="dim">Nothing blocked</td></tr>'}</table></div>`;
  }

  /* ---------- requests ---------- */
  let reqFilter = "open";
  async function requests() {
    const d = await api(q(V + "/requests?limit=200&status=" + reqFilter));
    const acts = r => {
      const a = [];
      if (["pending", "unmatched"].includes(r.status)) a.push(["approve", "Approve", "p"], ["reject", "Reject", "d"]);
      if (["approved", "scheduled"].includes(r.status)) a.push(["remove", "Remove", "d"]);
      if (["pending", "approved"].includes(r.status)) a.push([r.priority ? "deprioritise" : "prioritise", r.priority ? "Unstar" : "Prioritise", ""]);
      return a.map(([x, l, c]) => `<button class="b ${c}" data-act="r-do" data-do="${x}" data-id="${r.id}" ${r.kind === "artist" && x === "approve" && r.status === "unmatched" ? 'data-ask="1"' : ""}>${l}</button>`).join(" ");
    };
    root().innerHTML = `<div class="row"><select id="r-filter">${["open", "pending", "unmatched", "approved", "scheduled", "played", "rejected", "removed", ""].map(s => `<option value="${s}" ${s === reqFilter ? "selected" : ""}>${s || "all"}${d.counts[s] ? " (" + d.counts[s] + ")" : ""}</option>`).join("")}</select>
      <span class="small dim">Approved requests are slotted in after upcoming songs, never interrupting playback and always respecting artist separation.</span></div>
      <div class="scroll"><table><tr><th>Time</th><th>Type</th><th>Request</th><th>From</th><th>Status</th><th></th></tr>` +
      d.requests.map(r => `<tr><td class="small">${when(r.created_at)}</td><td>${esc(r.kind)}</td>
        <td>${r.kind === "song" ? `${esc(r.artist)} &ndash; ${esc(r.title)}` : `Artist: <b>${esc(r.matched_artist || r.artist_query)}</b>${r.matched_artist && r.matched_artist !== r.artist_query ? ` <span class="dim small">(asked "${esc(r.artist_query)}")</span>` : ""}`}${r.extra_votes ? ` <span class="badge">+${r.extra_votes}</span>` : ""}${r.note ? `<div class="small dim">${esc(r.note)}</div>` : ""}</td>
        <td>${esc(r.nick || "")}</td><td>${badge(r.status)}${r.priority ? ' <span class="badge cat">priority</span>' : ""}</td><td style="white-space:nowrap">${acts(r)}</td></tr>`).join("") + `</table></div>`;
  }

  /* ---------- broadcast graphics ---------- */
  const NF = [["enabled", "Audience participation (master switch)", "bool", "Off = no QR, ticker, polls, messages or requests on this channel"], ["qr_enabled", "On-screen QR code", "bool"], ["qr_mode", "QR shown", ["caption", "always"], "caption = only while the artist and title are on screen"], ["qr_corner", "QR corner", ["auto", "tl", "tr", "bl", "br"], "auto = opposite the logo"], ["qr_module_px", "QR size (px per module)", "number"], ["qr_label", "QR label", "text"],
    ["messages_enabled", "Text-in messages", "bool"], ["auto_approve", "Auto-approve messages", "bool", "Off = every message waits for you"], ["profanity_filter", "Profanity filter", "bool"], ["profanity_action", "When it matches", ["hold", "mask", "reject"]],
    ["message_max_chars", "Max message length", "number"], ["message_cooldown_seconds", "Seconds between messages", "number"], ["messages_per_hour", "Messages per viewer per hour", "number"],
    ["ticker_enabled", "Ticker on air", "bool"], ["ticker_label", "Ticker label", "text"], ["ticker_start", "Appears N s into a video", "number"], ["ticker_seconds", "Stays up (s)", "number"], ["ticker_speed", "Scroll speed (px/s)", "number"],
    ["ticker_max_messages", "Messages per appearance", "number"], ["ticker_every_videos", "Every Nth video", "number"], ["ticker_color", "Accent colour", "text"], ["ticker_background", "Background colour", "text"], ["ticker_text_color", "Text colour", "text"],
    ["requests_enabled", "Requests", "bool"], ["request_auto_approve", "Auto-approve requests", "bool"], ["request_every_videos", "At most one per N videos", "number"], ["request_min_ahead", "Never nearer than N videos", "number"], ["requests_per_hour", "Requests per viewer per hour", "number"], ["request_repeat_minutes", "Refuse repeats within (min)", "number"],
    ["vote_enabled", "Voting", "bool"], ["vote_duration_seconds", "Voting window (s)", "number"], ["vote_min_votes", "Minimum votes", "number"], ["vote_min_gap_minutes", "Shortest gap between polls (min)", "number"], ["vote_max_gap_minutes", "Longest gap (min)", "number"],
    ["vote_ident_seconds", "Ident length (s)", "number"], ["vote_choices", "Choices per poll", "number"], ["vote_show_results", "Show results to voters", "bool"], ["votes_per_network", "Votes per network per poll", "number"]];
  async function graphics(force) {
    if (!force && root().querySelector("#g-save")) return;
    const d = await api(cq("/api/settings"));
    const c = d.settings.interaction, a = d.settings.audience;
    const field = (id, [k, l, t, h], v) => {
      const inp = Array.isArray(t) ? `<select id="${id}">${t.map(o => `<option ${o === v ? "selected" : ""}>${o}</option>`).join("")}</select>` :
        t === "bool" ? `<input type="checkbox" id="${id}" ${v ? "checked" : ""} style="justify-self:start">` :
        `<input type="${t === "number" ? "number" : "text"}" step="any" id="${id}" value="${esc(v)}">`;
      return `<label for="${id}">${l}</label>${inp}${h ? `<div class="hint">${h}</div>` : ""}`;
    };
    root().innerHTML = `<div class="grid g2"><div class="panel"><h2>Public address <span class="dim" style="text-transform:none">&middot; all channels</span></h2>
      <div class="form"><label for="g-url">Public base URL</label><input type="text" id="g-url" value="${esc(a.public_url)}" placeholder="https://tv.example.com">
      <div class="hint">What phones open when they scan a QR. Must be reachable from the internet; never a Docker hostname or localhost.</div>
      <label for="g-words">Extra blocked words</label><input type="text" id="g-words" value="${esc((a.extra_blocked_words || []).join(", "))}"><div class="hint">Comma separated.</div>
      <label for="g-ret">Keep records (days)</label><input type="number" id="g-ret" value="${esc(a.retention_days)}">
      <label for="g-ip">Keep network hashes (hours)</label><input type="number" id="g-ip" value="${esc(a.ip_retention_hours)}"></div></div>
      <div class="panel"><h2>${esc(chName(CH))} <span class="dim" style="text-transform:none">&middot; this channel only</span></h2><div class="form">${NF.map(f => field("g-" + f[0], f, c[f[0]])).join("")}</div></div></div>
      <div class="row"><button class="b p" id="g-save">Save</button><span class="dim small">Graphics and timing apply from the next item; the QR appears on the next programme start.</span></div>`;
  }
  async function saveGraphics() {
    const inter = {};
    for (const [k, , t] of NF) { const el = $("#g-" + k); inter[k] = t === "bool" ? el.checked : t === "number" ? Number(el.value) : el.value; }
    const audience = {public_url: $("#g-url").value.trim(), extra_blocked_words: $("#g-words").value.split(",").map(s => s.trim()).filter(Boolean),
      retention_days: Number($("#g-ret").value), ip_retention_hours: Number($("#g-ip").value)};
    await api(cq("/api/settings"), {method: "PUT", json: {interaction: inter, audience}});
    toast("Saved"); await graphics(true);
  }

  /* ---------- events ---------- */
  const post = (path, json) => api(path, {method: "POST", json});
  const refreshSoon = () => load(false);
  async function onClick(e) {
    const t = e.target.closest("[data-act]");
    if (!t && e.target.id !== "g-save" && e.target.id !== "np-go") return;
    const act = t ? t.dataset.act : e.target.id === "g-save" ? "g-save" : "np-go", id = t && t.dataset.id;
    try {
      switch (act) {
        case "toggle": await post(V + "/enabled", {channel: t.dataset.slug, enabled: t.dataset.on === "1"}); toast(t.dataset.on === "1" ? "Participation on" : "Participation off"); break;
        case "all-on": case "all-off": {
          const on = act === "all-on";
          if (!on && !confirm("Turn off audience participation on every channel? A running poll is cancelled.")) return;
          await post(V + "/enabled", {enabled: on}); toast(on ? "Participation on for all channels" : "Participation off for all channels"); break;
        }
        case "poll-close": await post(`${V}/polls/${id}/close`); toast("Poll closed"); break;
        case "poll-cancel": if (!confirm("Cancel this poll? Votes are discarded.")) return; await post(`${V}/polls/${id}/cancel`); toast("Poll cancelled"); break;
        case "pick": if (!picked.some(p => p.id === +id) && picked.length < 8) picked.push({id: +id, label: t.dataset.label}); drawPicked(); return;
        case "unpick": picked = []; drawPicked(); return;
        case "np-go": {
          const body = {channel: CH, ident: $("#np-ident").checked};
          if ($("#np-dur").value) body.duration = +$("#np-dur").value;
          if ($("#np-min").value) body.min_votes = +$("#np-min").value;
          if (picked.length) body.item_ids = picked.map(p => p.id);
          await post(V + "/polls", body); toast("Poll created"); break;
        }
        case "m-set": await post(V + "/messages/moderate", {ids: [+id], status: t.dataset.s}); break;
        case "m-approve-all": case "m-reject-all": {
          const ids = $$(".m-sel:checked").map(c => +c.value);
          if (!ids.length) return toast("Tick some messages first", true);
          await post(V + "/messages/moderate", {ids, status: act === "m-approve-all" ? "approved" : "rejected"}); break;
        }
        case "m-block": await post(`${V}/messages/${id}/block`, {kind: "nick"}); toast("Nickname blocked"); break;
        case "m-block-dev": await post(`${V}/messages/${id}/block`, {kind: "device"}); toast("Device blocked"); break;
        case "b-add": if (!$("#b-nick").value.trim()) return; await post(V + "/blocks", {nick: $("#b-nick").value}); break;
        case "b-del": await api(`${V}/blocks/${id}`, {method: "DELETE"}); break;
        case "r-do": {
          const body = {};
          if (t.dataset.ask) { const a = prompt("Which artist in the library does this mean? (leave empty to keep as typed)"); if (a === null) return; if (a) body.artist = a; }
          await post(`${V}/requests/${id}/${t.dataset.do}`, body); break;
        }
        case "g-save": await saveGraphics(); return;
      }
      refreshSoon();
    } catch (err) { /* api() already toasted */ }
  }
  function onChange(e) {
    if (e.target.id === "m-filter") { msgFilter = e.target.value; load(true); }
    if (e.target.id === "r-filter") { reqFilter = e.target.value; load(true); }
  }
  document.addEventListener("input", e => { if (e.target.id === "np-q") pollSearch(e.target.value); });
  return {init, load, tick, go};
})();
