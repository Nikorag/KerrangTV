"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const token = location.pathname.split("/").filter(Boolean)[1] || "";
  const API = "/api/v1/public/polls/" + encodeURIComponent(token);
  let poll = null, left = 0, tick = null, busy = false, timer = null, lastFetch = 0, gone = false;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function say(text, cls) { const m = $("msg"); m.textContent = text; m.className = "msg" + (cls ? " " + cls : ""); }

  function render() {
    if (!poll) return;
    document.documentElement.style.setProperty("--acc", poll.channel.accent || "#ffd400");
    $("chan").textContent = poll.channel.name;
    if (!$("logo").src) {
      const slug = poll.channel.slug;
      $("logo").src = slug === "kerrang" ? "/logo.png" : "/logo/" + encodeURIComponent(slug) + ".png";
      $("logo").hidden = false;
      $("logo").addEventListener("error", () => { $("logo").hidden = true; });
    }
    document.title = "Vote - " + poll.channel.name;
    const open = poll.status === "open" && left > 0;
    const showResults = poll.status === "closed" && poll.results;
    const cards = $("cards");
    cards.textContent = "";
    poll.choices.forEach((c) => {
      const li = el("li", "card");
      const img = el("img", "art");
      img.alt = "";
      img.loading = "lazy";
      img.src = c.art;
      img.addEventListener("error", () => { const f = el("div", "art none", "♪"); img.replaceWith(f); });
      const meta = el("div", "meta");
      meta.appendChild(el("div", "artist", c.artist));
      meta.appendChild(el("div", "song", c.title));
      if (poll.voted === c.position) li.classList.add("picked");
      if (showResults) {
        const r = poll.results.find((x) => x.position === c.position);
        if (r) {
          if (r.winner) li.classList.add("winner");
          meta.appendChild(el("div", "pct", r.percent + "%  ·  " + r.votes + (r.votes === 1 ? " vote" : " votes") + (r.winner ? "  ★ WINNER" : "")));
          const bar = el("div", "bar");
          bar.style.width = r.percent + "%";
          li.appendChild(bar);
        }
      } else if (open && poll.voted === null) {
        const b = el("button", "btn", "VOTE");
        b.type = "button";
        b.disabled = busy;
        b.setAttribute("aria-label", "Vote for " + c.artist + " - " + c.title);
        b.addEventListener("click", () => vote(c.position));
        meta.appendChild(b);
      } else if (poll.voted === c.position) {
        meta.appendChild(el("div", "pct", "✓ YOUR VOTE"));
      }
      li.appendChild(img);
      li.appendChild(meta);
      cards.appendChild(li);
    });
    if (poll.status === "scheduled") say("Voting opens in a moment - keep watching!");
    else if (poll.status === "cancelled") say("This vote was cancelled.");
    else if (open && poll.voted !== null) say("Vote recorded - thanks! Watch the screen to see what wins.", "ok");
    else if (open) say("Tap the song you want to hear next.");
    else if (poll.status === "closed") {
      say(poll.results ? "Voting has closed. Here is how it went." : "Voting has closed - thanks for taking part!");
    } else if (poll.status === "open") say("Voting has closed - thanks for taking part!");
    $("timer").textContent = open ? "TIME LEFT " + fmt(left) : "";
    $("timer").classList.toggle("low", open && left <= 15);
  }
  const fmt = (s) => Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");

  async function load() {
    if (gone) return;
    try {
      const r = await fetch(API, { credentials: "same-origin" });
      if (r.status === 404) { gone = true; poll = null; say("This vote is not available any more."); $("cards").textContent = ""; return; }
      if (r.ok) { poll = await r.json(); left = poll.seconds_left; lastFetch = Date.now(); render(); }
    } catch (e) { /* offline: keep what we have */ }
    schedule();
  }
  function schedule() {
    clearTimeout(timer);
    const ms = !poll ? 5000 : poll.status === "scheduled" ? 3000 : poll.status === "open" ? 6000 : 0;   // finished polls stop polling
    if (ms) timer = setTimeout(load, ms);
  }
  async function vote(position) {
    if (busy) return;
    busy = true; render();
    try {
      const r = await fetch(API + "/vote", { method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ choice: position }) });
      const j = await r.json().catch(() => ({}));
      if (r.ok) { poll.voted = position; say("Vote recorded - thanks! Watch the screen to see what wins.", "ok"); }
      else if (j.code === "already_voted") { poll.voted = j.voted || poll.voted; }
      else say(j.error || "Could not record your vote.", "err");
      if (!r.ok && j.code !== "already_voted" && j.code !== "closed" && j.code !== "not_open") { busy = false; render(); say(j.error || "Could not record your vote.", "err"); return; }
    } catch (e) {
      say("No connection - try again.", "err");
    }
    busy = false;
    await load();
  }
  // local countdown between server updates; only the clock text changes, so buttons are never rebuilt mid-tap.
  // The server decides when voting really ends.
  tick = setInterval(() => {
    if (!poll || poll.status !== "open") return;
    const remaining = Math.max(0, poll.seconds_left - Math.round((Date.now() - lastFetch) / 1000));
    if (remaining === left) return;
    left = remaining;
    if (remaining === 0) { render(); setTimeout(load, 1500); return; }
    $("timer").textContent = "TIME LEFT " + fmt(left);
    $("timer").classList.toggle("low", left <= 15);
  }, 1000);
  $("foot").textContent = "One vote per viewer. The winner plays after the next song.";
  load();
})();
