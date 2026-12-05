"use strict";
/* Text-in page: a 1999-style handset. Every string a viewer types ends up in the DOM through
   textContent only; the server sanitises again, this is just the UI. */
(function () {
  const $ = (id) => document.getElementById(id);
  const slug = location.pathname.split("/").filter(Boolean)[1] || "";
  const API = "/api/v1/public";
  const MULTITAP_MS = 900;
  const KEYS = [["1", ".,'?!-@:/()&+_1"], ["2", "abc2"], ["3", "def3"], ["4", "ghi4"], ["5", "jkl5"], ["6", "mno6"],
    ["7", "pqrs7"], ["8", "tuv8"], ["9", "wxyz9"], ["*", "*"], ["0", " 0"], ["#", ""]];
  const PALETTE = [[28, 42, 20], [74, 98, 52], [111, 138, 82], [156, 184, 114]];

  let info = null;
  let screen = "boot";
  let menuIdx = 0;
  let nick = "";
  try { nick = localStorage.getItem("nick") || ""; } catch (e) { /* private mode */ }
  const ed = { text: "", max: 160, mode: "Abc", pend: null, timer: null };
  let afterName = "compose";
  let results = [], resIdx = 0, note = "", lastErr = "";

  const screenEl = $("screen"), lcd = $("lcd"), native = $("native");

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function say(text) { $("live").textContent = text; }

  // ---------------------------------------------------------------- text entry
  function commitPending() {
    clearTimeout(ed.timer);
    ed.pend = null;
  }
  function capitalise() {
    if (ed.mode === "ABC") return true;
    if (ed.mode === "abc" || ed.mode === "123") return false;
    const t = ed.text.replace(/\s+$/, "");
    return t === "" || /[.!?]$/.test(t) && /\s$/.test(ed.text);
  }
  function typeChar(ch) {
    if (ed.text.length >= ed.max) return;
    ed.text += ch;
  }
  function pressKey(k) {
    if (!isEditor()) return;
    const def = KEYS.find((x) => x[0] === k);
    if (k === "#") { commitPending(); ed.mode = ed.mode === "Abc" ? "ABC" : ed.mode === "ABC" ? "abc" : ed.mode === "abc" ? "123" : "Abc"; render(); return; }
    if (ed.mode === "123" || k === "*") { commitPending(); typeChar(k === "0" && ed.mode !== "123" ? " " : k); render(); return; }
    const set = def[1];
    if (ed.pend && ed.pend.key === k && ed.text.length > 0) {
      ed.pend.i = (ed.pend.i + 1) % set.length;        // same key again within the window: cycle the letter
      ed.text = ed.text.slice(0, -1);
    } else {
      commitPending();
      if (ed.text.length >= ed.max) return;
      ed.pend = { key: k, i: 0, cap: ed.mode === "ABC" || (ed.mode === "Abc" && capitalise()) };
    }
    let ch = set[ed.pend.i];
    if (ed.pend.cap && /[a-z]/.test(ch)) ch = ch.toUpperCase();
    typeChar(ch);
    clearTimeout(ed.timer);
    ed.timer = setTimeout(() => { commitPending(); render(); }, MULTITAP_MS);
    render();
  }
  function backspace() {
    commitPending();
    ed.text = ed.text.slice(0, -1);
    render();
  }
  function setBuffer(v) {
    commitPending();
    ed.text = v.replace(/[\r\n\t]+/g, " ").slice(0, ed.max);
    render();
  }
  function edit(text, max, mode) {
    commitPending();
    ed.text = text || "";
    ed.max = max;
    ed.mode = mode || "Abc";
  }
  function isEditor() { return ["name", "compose", "songq", "artistq"].includes(screen); }

  // ---------------------------------------------------------------- screens
  function menuItems() {
    const items = [];
    if (info.vote && info.vote.open_token) items.push(["vote", "VOTE NOW!"]);
    if (info.messages.enabled) items.push(["write", "Write message"]);
    if (info.requests.enabled) { items.push(["song", "Request song"]); items.push(["artist", "Request artist"]); }
    if (info.enabled === false) items.push(["about", "Lines are closed"]);
    items.push(["name", "My name"]);
    items.push(["about", "About"]);
    return items;
  }
  function softkeys(l, r) { $("sk-left").textContent = l || ""; $("sk-right").textContent = r || ""; }
  function list(rows, idx, visible) {
    const start = Math.max(0, Math.min(idx - Math.floor(visible / 2), rows.length - visible));
    rows.slice(start, start + visible).forEach((r, i) => {
      const row = el("span", "row" + (start + i === idx ? " sel" : ""), (start + i + 1) + " " + r);
      screenEl.appendChild(row);
    });
  }
  function drawArt(canvas, src) {
    const img = new Image();
    img.onload = () => {
      const n = 20, off = document.createElement("canvas");
      off.width = off.height = n;
      const c = off.getContext("2d");
      c.drawImage(img, 0, 0, img.width, img.height, 0, 0, n, n);
      const d = c.getImageData(0, 0, n, n);
      for (let i = 0; i < d.data.length; i += 4) {
        const y = 0.3 * d.data[i] + 0.59 * d.data[i + 1] + 0.11 * d.data[i + 2];
        const p = PALETTE[Math.min(3, Math.floor(y / 64))];
        d.data[i] = p[0]; d.data[i + 1] = p[1]; d.data[i + 2] = p[2]; d.data[i + 3] = 255;
      }
      canvas.width = canvas.height = n;
      canvas.getContext("2d").putImageData(d, 0, 0);
    };
    img.src = src;
  }

  function render() {
    screenEl.textContent = "";
    native.classList.toggle("on", isEditor());
    if (!info && screen !== "boot") return;
    switch (screen) {
      case "boot":
        screenEl.appendChild(el("span", "big center", "Connecting"));
        softkeys("", "");
        break;
      case "nosignal":
        screenEl.appendChild(el("span", "big center", "No signal"));
        screenEl.appendChild(el("span", "mt center dim", lastErr || "Try again"));
        softkeys("Retry", "");
        break;
      case "home": {
        screenEl.appendChild(el("span", "hdr center", info.name.toUpperCase()));
        screenEl.appendChild(el("span", "big", "TEXT THE"));
        screenEl.appendChild(el("span", "big", "STUDIO"));
        screenEl.appendChild(el("span", "mt center dim", nick ? "Hi " + nick : "Press the key"));
        softkeys("Menu", "");
        break;
      }
      case "menu": {
        screenEl.appendChild(el("span", "hdr", "Menu"));
        list(menuItems().map((m) => m[1]), menuIdx, 4);
        softkeys("Select", "Back");
        break;
      }
      case "name":
      case "compose":
      case "songq":
      case "artistq": {
        const title = { name: "Your name:", compose: "Write message", songq: "Song search:", artistq: "Artist name:" }[screen];
        screenEl.appendChild(el("span", "hdr", title));
        const box = el("span", "msgbox");
        box.appendChild(document.createTextNode(ed.text));
        box.appendChild(el("span", "cursor"));
        screenEl.appendChild(box);
        screenEl.appendChild(el("span", "counter", ed.text.length + "/" + ed.max));
        softkeys(screen === "compose" ? "Send" : "OK", ed.mode);
        box.scrollTop = box.scrollHeight;
        break;
      }
      case "sending":
        screenEl.appendChild(el("span", "env fly"));
        screenEl.appendChild(el("span", "big center", "Sending..."));
        softkeys("", "");
        break;
      case "sent":
        screenEl.appendChild(el("span", "env"));
        screenEl.appendChild(el("span", "big center", "Message sent"));
        screenEl.appendChild(el("span", "mt center dim", note));
        softkeys("OK", "");
        break;
      case "error":
        screenEl.appendChild(el("span", "hdr", "Not sent"));
        screenEl.appendChild(el("span", "msgbox", note));
        softkeys("OK", "");
        break;
      case "songres": {
        screenEl.appendChild(el("span", "hdr", results.length ? "Pick a song" : "No results"));
        if (results.length) {
          const cur = results[resIdx];
          const canvas = el("canvas", "art");
          canvas.width = canvas.height = 20;
          screenEl.appendChild(canvas);
          drawArt(canvas, cur.art);
          screenEl.appendChild(el("span", "row", cur.artist));
          screenEl.appendChild(el("span", "row dim", cur.title));
          screenEl.appendChild(el("span", "row center", (resIdx + 1) + "/" + results.length));
        } else {
          screenEl.appendChild(el("span", "msgbox", "Nothing on this channel matches. Try fewer letters."));
        }
        softkeys(results.length ? "Request" : "Search", "Back");
        break;
      }
      case "reqdone":
        screenEl.appendChild(el("span", "env"));
        screenEl.appendChild(el("span", "big center", "Request sent"));
        screenEl.appendChild(el("span", "mt center dim", note));
        softkeys("OK", "");
        break;
      case "about":
        screenEl.appendChild(el("span", "hdr", "About"));
        screenEl.appendChild(el("span", "msgbox", info.messages.moderated
          ? "The studio reads every text before it goes on air. Be kind! Up to " + info.messages.max_chars + " letters."
          : "Texts go straight to the screen. Be kind! Up to " + info.messages.max_chars + " letters."));
        softkeys("OK", "");
        break;
      default:
        break;
    }
    say(screenEl.textContent);
  }

  // ---------------------------------------------------------------- actions
  function go(s) { commitPending(); screen = s; render(); if (isEditor()) native.value = ed.text; }
  function openEditor(s, text, max, mode) { edit(text, max, mode); go(s); }

  async function post(path, body) {
    const r = await fetch(API + path, { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    let j = {};
    try { j = await r.json(); } catch (e) { /* not json */ }
    if (!r.ok) {
      const wait = j.retry_after ? " Try again in " + j.retry_after + "s." : "";
      const err = new Error((j.error || "Something went wrong.") + wait);
      err.status = r.status;
      throw err;
    }
    return j;
  }
  function fail(e) { note = e.message || "Could not send."; go("error"); }

  async function loadInfo() {
    try {
      const r = await fetch(API + "/channels/" + encodeURIComponent(slug), { credentials: "same-origin" });
      if (!r.ok) throw new Error(r.status === 404 ? "No such channel" : "Server busy");
      info = await r.json();
    } catch (e) {
      lastErr = e.message; screen = "nosignal"; render(); return;
    }
    document.title = "Text " + info.name;
    document.documentElement.style.setProperty("--shell", info.accent || "#ffd400");
    $("st-title").textContent = info.name.replace(/ 00s$/i, "").toUpperCase().slice(0, 12);
    $("plate").textContent = "3210";
    $("foot").textContent = info.messages.moderated ? "Messages are checked by the studio before they go on air." : "";
    ed.max = info.messages.max_chars;
    if (screen === "boot" || screen === "nosignal") screen = "home";
    render();
  }

  function menuSelect() {
    const id = menuItems()[menuIdx][0];
    if (id === "vote") { location.href = "/v/" + encodeURIComponent(info.vote.open_token); return; }
    if (id === "name") { afterName = "menu"; openEditor("name", nick, info.messages.nick_max, "Abc"); return; }
    if (id === "about") { go("about"); return; }
    const target = { write: "compose", song: "songq", artist: "artistq" }[id];
    if (!nick) { afterName = target; openEditor("name", "", info.messages.nick_max, "Abc"); return; }
    startEditor(target);
  }
  function startEditor(target) {
    if (target === "compose") openEditor("compose", "", info.messages.max_chars, "Abc");
    else if (target === "songq") openEditor("songq", "", 40, "Abc");
    else if (target === "artistq") openEditor("artistq", "", 60, "Abc");
    else go(target);
  }

  async function ok() {
    if (screen === "nosignal") { screen = "boot"; render(); loadInfo(); return; }
    if (screen === "home") { menuIdx = 0; go("menu"); return; }
    if (screen === "menu") { menuSelect(); return; }
    if (screen === "name") {
      commitPending();
      const v = ed.text.trim();
      if (!v) return;
      nick = v;
      try { localStorage.setItem("nick", nick); } catch (e) { /* ignore */ }
      if (afterName === "menu") go("menu"); else startEditor(afterName);
      return;
    }
    if (screen === "compose") {
      commitPending();
      if (ed.text.trim().length < 2) return;
      go("sending");
      try {
        const j = await post("/channels/" + encodeURIComponent(slug) + "/messages", { nick: nick, message: ed.text });
        note = j.message || "";
        go("sent");
      } catch (e) { fail(e); }
      return;
    }
    if (screen === "songq") {
      commitPending();
      if (ed.text.trim().length < 2) return;
      try {
        const r = await fetch(API + "/channels/" + encodeURIComponent(slug) + "/tracks?q=" + encodeURIComponent(ed.text), { credentials: "same-origin" });
        const j = await r.json();
        if (!r.ok) throw new Error(j.error || "Search failed");
        results = j.tracks || []; resIdx = 0; go("songres");
      } catch (e) { fail(e); }
      return;
    }
    if (screen === "songres") {
      if (!results.length) { go("songq"); return; }
      go("sending");
      try {
        const j = await post("/channels/" + encodeURIComponent(slug) + "/requests/song", { item_id: results[resIdx].id, nick: nick });
        note = j.message || ""; go("reqdone");
      } catch (e) { fail(e); }
      return;
    }
    if (screen === "artistq") {
      commitPending();
      if (ed.text.trim().length < 2) return;
      go("sending");
      try {
        const j = await post("/channels/" + encodeURIComponent(slug) + "/requests/artist", { artist: ed.text, nick: nick });
        note = j.message || ""; go("reqdone");
      } catch (e) { fail(e); }
      return;
    }
    if (["sent", "reqdone", "error", "about"].includes(screen)) { go(screen === "error" ? "menu" : "home"); }
  }
  function back() {
    if (isEditor()) {
      if (ed.text.length) { backspace(); return; }
      go(screen === "name" ? "menu" : "menu"); return;
    }
    if (screen === "songres") { go("songq"); return; }
    if (screen === "menu") { go("home"); return; }
    if (["sent", "reqdone", "error", "about"].includes(screen)) go("home");
  }
  function move(d) {
    if (screen === "menu") { const n = menuItems().length; menuIdx = (menuIdx + d + n) % n; render(); }
    else if (screen === "songres" && results.length) { resIdx = (resIdx + d + results.length) % results.length; render(); }
  }

  // ---------------------------------------------------------------- hardware: the on-screen keys and a real keyboard
  function press(btn, fn, hold) {
    let t = null, held = false;
    btn.addEventListener("pointerdown", () => {
      btn.classList.add("down"); held = false;
      if (hold) t = setTimeout(() => { held = true; hold(); }, 650);
    });
    const up = () => { btn.classList.remove("down"); clearTimeout(t); };
    btn.addEventListener("pointerup", () => { const h = held; up(); if (!h) fn(); });
    btn.addEventListener("pointerleave", up);
    btn.addEventListener("pointercancel", up);
    btn.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); e.stopPropagation(); fn(); } });
  }
  const pad = $("pad");
  KEYS.forEach(([k, letters]) => {
    const b = el("button", "key");
    b.type = "button";
    b.setAttribute("aria-label", k === "#" ? "Hash, change letter case" : "Key " + k + (letters ? " " + letters : ""));
    b.appendChild(el("b", "", k));
    b.appendChild(el("small", "", k === "#" ? "Abc" : k === "0" ? "space" : k === "1" ? ".,?!" : k === "*" ? "" : letters.slice(0, -1).toUpperCase()));
    press(b, () => pressKey(k));
    pad.appendChild(b);
  });
  press($("k-ok"), ok);
  press($("k-c"), back, () => { if (isEditor()) { commitPending(); ed.text = ""; render(); } });
  press($("k-up"), () => move(-1));
  press($("k-down"), () => move(1));

  lcd.addEventListener("click", () => { if (isEditor()) { native.value = ed.text; native.focus(); } });
  native.addEventListener("input", () => { setBuffer(native.value); native.value = ed.text; });
  native.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); ok(); }
    else if (e.key === "Escape") { e.preventDefault(); native.blur(); }
  });
  window.addEventListener("keydown", (e) => {
    if (e.target === native || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target instanceof HTMLButtonElement && (e.key === "Enter" || e.key === " ")) return;
    if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
    else if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
    else if (e.key === "Enter") { e.preventDefault(); ok(); }
    else if (e.key === "Escape") { e.preventDefault(); back(); }
    else if (isEditor() && e.key === "Backspace") { e.preventDefault(); backspace(); }
    else if (isEditor() && e.key.length === 1) { e.preventDefault(); commitPending(); typeChar(e.key); render(); }
  });

  render();
  loadInfo();
})();
