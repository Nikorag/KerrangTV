"use strict";
(async function () {
  const $ = (id) => document.getElementById(id);
  let state = {};
  try { state = await (await fetch("/api/auth/state", { credentials: "same-origin" })).json(); } catch (e) { /* offline */ }
  if (state.authenticated) { location.replace("/"); return; }
  const setup = !!state.setup_required;
  $("title").textContent = setup ? "Create the administrator" : "Control Room";
  $("lead").textContent = setup ? "No administrator exists yet." : "Sign in to manage the channels.";
  $("go").textContent = setup ? "Create account" : "Sign in";
  $("tokenRow").hidden = $("repeatRow").hidden = !setup;
  $("password").autocomplete = setup ? "new-password" : "current-password";
  $("hint").textContent = setup
    ? "The one-time setup token is printed in the server log (docker compose logs kerrang | grep -i setup). Password: at least " +
      (state.password_min_length || 10) + " characters."
    : "";
  if (setup && location.pathname !== "/setup") history.replaceState(null, "", "/setup");
  $("form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    $("err").textContent = "";
    if (setup && $("password").value !== $("repeat").value) { $("err").textContent = "The passwords do not match."; return; }
    $("go").disabled = true;
    try {
      const body = { username: $("username").value, password: $("password").value };
      if (setup) body.token = $("token").value;
      const r = await fetch(setup ? "/api/auth/setup" : "/api/auth/login", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        $("err").textContent = (j.error || "Something went wrong.") + (j.retry_after ? " (" + Math.ceil(j.retry_after / 60) + " min)" : "");
        return;
      }
      location.replace("/");
    } catch (e) {
      $("err").textContent = "Could not reach the server.";
    } finally { $("go").disabled = false; }
  });
})();
