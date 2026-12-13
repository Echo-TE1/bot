(function () {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const clientId = document.body.dataset.clientId;
  let token = null, catalog = null, state = null, busy = false, readyAt = 0, selected = null;
  const timers = {};

  function say(text) { const m = $("msg"); m.textContent = text; m.hidden = !text; }
  async function api(path, opts = {}) {
    const r = await fetch("/.proxy" + path, Object.assign({}, opts, {
      headers: Object.assign({ "Content-Type": "application/json" }, token ? { Authorization: "Bearer " + token } : {}, opts.headers || {}),
    }));
    let data = {};
    try { data = await r.json(); } catch (e) {}
    if (!r.ok) { const err = new Error(data.error || "request failed"); err.status = r.status; err.data = data; throw err; }
    return data;
  }

  async function login() {
    const sdk = new window.DiscordSDK(clientId);
    await sdk.ready();
    const { code } = await sdk.commands.authorize({ client_id: clientId, response_type: "code", state: "", prompt: "none", scope: ["identify"] });
    const res = await api("/api/token", { method: "POST", body: JSON.stringify({ code }) });
    token = res.access_token;
    await sdk.commands.authenticate({ access_token: token });
  }

  function fmt(n) { return Number(n).toLocaleString(); }
  function render() {
    if (!state) return;
    $("rank").textContent = state.rank;
    $("score").textContent = fmt(state.score);
    $("found").textContent = state.discovered + "/" + state.types;
    $("barfill").style.width = (100 * state.discovered / state.types) + "%";
    $("next").textContent = state.next ? "next rank: " + state.next.name + " in " + fmt(state.next.in) + " points" : "top rank reached! 👑";
    drawGrid();
  }

  function drawGrid() {
    const g = $("grid"); g.innerHTML = "";
    g.appendChild(document.createElement("div"));
    catalog.ripeness.forEach((r) => { const d = document.createElement("div"); d.className = "h"; d.textContent = r.label; g.appendChild(d); });
    catalog.materials.forEach((m) => {
      const n = document.createElement("div"); n.className = "rowname"; n.innerHTML = m.emoji + " <span>" + m.label + "</span>"; g.appendChild(n);
      catalog.ripeness.forEach((r) => {
        const key = r.key + "_" + m.key, have = state.counts[key] || 0;
        const c = document.createElement("button"); c.className = "cell" + (have ? "" : " no") + (selected === key ? " sel" : "");
        c.innerHTML = have ? m.emoji + "<small>×" + have + "</small>" : "?";
        c.onclick = () => { selected = key; showDetail(key); drawGrid(); };
        g.appendChild(c);
      });
    });
  }
  function showDetail(key) {
    const t = catalog.types.find((x) => x.key === key), have = state.counts[key] || 0, mat = catalog.materials.find((m) => key.endsWith("_" + m.key));
    $("detail").textContent = (have ? t.emoji + " " + t.name + "  ·  you own " + have : "??? " + t.name + "  ·  not found yet") +
      "  ·  worth " + t.value + " points  ·  " + mat.odds + "% of finds are " + mat.label.toLowerCase();
  }

  function dropBananas(emoji) {
    const fall = $("fall");
    for (let i = 0; i < 4; i++) {
      const d = document.createElement("div"); d.className = "drop"; d.textContent = i === 3 ? emoji : "🍌";
      d.style.left = (30 + Math.random() * 40) + "%"; d.style.animationDelay = (i * 0.07) + "s";
      fall.appendChild(d); setTimeout(() => d.remove(), 1400);
    }
  }
  function cooldown(seconds) {
    readyAt = Date.now() + seconds * 1000;
    clearInterval(timers.cd);
    const b = $("shake");
    const tick = () => {
      const left = Math.ceil((readyAt - Date.now()) / 1000);
      if (left > 0) { b.disabled = true; b.textContent = "Resting… " + left + "s"; }
      else { b.disabled = false; b.textContent = "Shake the tree"; clearInterval(timers.cd); }
    };
    tick(); timers.cd = setInterval(tick, 250);
  }

  async function shake() {
    if (busy || Date.now() < readyAt) return;
    busy = true;
    const tb = $("treebtn"); tb.classList.remove("shake"); void tb.offsetWidth; tb.classList.add("shake");
    try {
      const res = await api("/api/harvest", { method: "POST", body: "{}" });
      state = res.state; const f = res.found;
      dropBananas(f.emoji);
      const mat = catalog.materials.find((m) => f.key.endsWith("_" + m.key));
      const box = $("result"); box.hidden = false; box.style.borderLeftColor = mat.colour;
      box.innerHTML = "";
      const t = document.createElement("div"); t.className = "t"; t.textContent = f.emoji + " " + f.name;
      if (f.new) { const bd = document.createElement("span"); bd.className = "badge"; bd.textContent = "NEW"; t.appendChild(bd); }
      const l = document.createElement("div"); l.className = "l"; l.textContent = f.line;
      const m = document.createElement("div"); m.className = "m";
      m.textContent = "+" + f.value + " points" + (f.bonus ? " (festive bonus +" + f.bonus + ")" : "") + (f.new ? "" : "  ·  you own " + f.owned);
      box.append(t, l, m);
      if (f.season) { const s = document.createElement("div"); s.className = "m"; s.textContent = f.season; box.appendChild(s); }
      const li = document.createElement("li"); li.textContent = f.emoji + " " + f.name + "  +" + f.value;
      $("log").prepend(li); while ($("log").children.length > 6) $("log").lastChild.remove();
      say(""); render(); cooldown(catalog.cooldown);
    } catch (e) {
      if (e.status === 429) cooldown(Math.min(catalog.cooldown, 6)); else say(e.message);
    } finally { busy = false; }
  }

  document.querySelectorAll(".tab").forEach((b) => b.onclick = () => {
    document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("on", x === b));
    document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("on", p.id === b.dataset.tab));
  });
  $("shake").onclick = shake; $("treebtn").onclick = shake;

  (async function start() {
    try {
      $("shake").disabled = true; $("shake").textContent = "Loading…";
      await login();
      const res = await api("/api/state");
      catalog = res.catalog; state = res.state;
      if (res.season) { const s = $("season"); s.hidden = false; s.textContent = res.season.emoji + " " + res.season.name + " · +" + res.season.bonus + "% bananas"; }
      render(); $("shake").disabled = false; $("shake").textContent = "Shake the tree";
    } catch (e) {
      say(e.status === 403 ? e.message : "Could not start: " + String(e.message || e).replace(/\.$/, "") + ". Close the activity and open it again.");
      $("shake").textContent = "Unavailable";
    }
  })();
})();
