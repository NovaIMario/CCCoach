// Duels: the lobby (/duels) and a duel room (/duels/CODE).
// Everything from Codeforces or other players goes in with textContent, never innerHTML.
(() => {
  "use strict";

  // ---------- shared ----------

  // The identity token is kept per tab (sessionStorage) and sent as a header, so two tabs of one
  // browser can be two different players. The cookie is the fallback for a fresh tab.
  const TOKEN_KEY = "duelToken";
  const getToken = () => { try { return sessionStorage.getItem(TOKEN_KEY); } catch { return null; } };
  const setToken = (t) => { try { t ? sessionStorage.setItem(TOKEN_KEY, t) : sessionStorage.removeItem(TOKEN_KEY); } catch { /* private mode */ } };

  async function api(method, url, body) {
    const headers = { Accept: "application/json" };
    const t = getToken();
    if (t) headers["X-Duel-Token"] = t;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const r = await fetch(url, { method, headers, credentials: "same-origin",
                                 body: body === undefined ? undefined : JSON.stringify(body) });
    let data = null;
    try { data = await r.json(); } catch { /* empty body */ }
    if (!r.ok) {
      const d = data && data.detail;
      const err = new Error(typeof d === "string" ? d : `Request failed (HTTP ${r.status})`);
      err.status = r.status;
      throw err;
    }
    return data;
  }

  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false)
      e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    return e;
  }

  const $ = (id) => document.getElementById(id);
  function ratingClass(r) {
    if (r === null || r === undefined) return "r-none";
    if (r < 1200) return "r-gray"; if (r < 1400) return "r-green"; if (r < 1600) return "r-cyan";
    if (r < 1900) return "r-blue"; if (r < 2100) return "r-purple"; if (r < 2400) return "r-orange";
    return "r-red";
  }
  const mmss = (s) => { s = Math.max(0, Math.floor(s)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; };
  const safeImg = (url) => (typeof url === "string" && url.startsWith("https://")) ? url : "";
  const cookie = (name) => (document.cookie.split("; ").find((c) => c.startsWith(name + "=")) || "").split("=")[1] || "";

  async function loadMe() {
    const data = await api("GET", "/api/duels/me");
    if (data.token) setToken(data.token);   // pin this tab to the identity it opened with
    return data;
  }

  // ---------- lobby ----------

  function lobby(root) {
    let me = null, verifyTimer = null, queueTimer = null;
    const showError = (msg) => { $("lobby-error").textContent = msg || ""; };

    function renderMe(data) {
      me = data.player;
      $("me-error").textContent = "";
      $("me-form").hidden = !!me;
      $("me-view").hidden = !me;
      if (!me) {
        $("me-handle").value = decodeURIComponent(cookie("duel_handle"));
        $("my-history").replaceChildren(el("p", { class: "muted small", text: "Enter your handle to see your duels." }));
        return;
      }
      const img = safeImg(me.avatar);
      $("me-avatar").hidden = !img;
      if (img) $("me-avatar").src = img;
      $("me-name").textContent = me.handle;
      $("me-name").className = ratingClass(me.rating);
      $("me-rating").textContent = me.rating ? `rating ${me.rating} (${me.rank})` : "unrated";
      $("me-duel").textContent = me.duel_rating;
      $("me-verified").hidden = !me.verified;
      $("verify-start").hidden = me.verified || !!data.verify;
      showVerify(me.verified ? null : data.verify);
      loadHistory();
    }

    function showVerify(v) {
      clearInterval(verifyTimer);
      $("verify-box").hidden = !v;
      if (!v) return;
      $("verify-problem").textContent = `${v.contest_id}${v.index}. ${v.name}`;
      $("verify-problem").href = v.problem_url;
      $("verify-submit").href = v.url;
      const tick = () => {
        const left = v.deadline - Date.now() / 1000;
        $("verify-left").textContent = left > 0 ? mmss(left) : "0:00 (time's up: start again)";
        if (left <= 0) { clearInterval(verifyTimer); $("verify-start").hidden = false; }
      };
      tick();
      verifyTimer = setInterval(tick, 500);
    }

    async function loadHistory() {
      if (!me) return;
      try {
        const data = await api("GET", `/api/duels/history?handle=${encodeURIComponent(me.handle)}&limit=15`);
        const box = $("my-history");
        if (!data.results.length) { box.replaceChildren(el("p", { class: "muted small", text: "No duels yet." })); return; }
        box.replaceChildren(historyList(data.results, me.handle));
      } catch (e) { /* history is a nice-to-have */ }
    }

    function historyList(rows, handle) {
      return el("ul", { class: "history" }, rows.map((r) => {
        const i = r.players.findIndex((h) => h.toLowerCase() === handle.toLowerCase());
        const opp = r.players[1 - i];
        const outcome = r.winner === null ? "Draw" : (r.winner.toLowerCase() === handle.toLowerCase() ? "Won" : "Lost");
        const delta = r.rated && r.ratings_after ? r.ratings_after[i] - r.ratings_before[i] : null;
        return el("li", {},
          el("span", {}, el("b", { class: outcome === "Won" ? "win-text" : outcome === "Lost" ? "loss-text" : "", text: outcome }),
             ` vs ${opp} `, el("span", { class: "muted", text: `${r.score[i]}–${r.score[1 - i]}` }),
             delta !== null ? el("span", { class: "small " + (delta >= 0 ? "win-text" : "loss-text"), text: ` ${delta >= 0 ? "+" : ""}${delta}` }) : null),
          el("span", { class: "muted small", text: r.ago }));
      }));
    }

    $("me-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = ev.submitter || $("me-form").querySelector("button");
      btn.disabled = true;
      $("me-error").textContent = "";
      try {
        const data = await api("POST", "/api/duels/me", { handle: $("me-handle").value.trim() });
        setToken(data.token);
        renderMe(data);
      } catch (e) { $("me-error").textContent = e.message; }
      btn.disabled = false;
    });

    $("me-change").addEventListener("click", async () => {
      stopQueue();
      try { await api("DELETE", "/api/duels/me"); } catch { /* ignore */ }
      setToken(null);
      renderMe({ player: null });
    });

    $("verify-start").addEventListener("click", async () => {
      try {
        const data = await api("POST", "/api/duels/verify");
        if (data.verified) return renderMe(await loadMe());
        $("verify-start").hidden = true;
        $("verify-msg").textContent = "";
        showVerify(data.verify);
      } catch (e) { $("me-error").textContent = e.message; }
    });

    $("verify-check").addEventListener("click", async () => {
      const btn = $("verify-check");
      btn.disabled = true;
      $("verify-msg").textContent = "Checking…";
      try {
        const data = await api("POST", "/api/duels/verify/check");
        if (data.verified) renderMe(await loadMe());
        else $("verify-msg").textContent = data.message || "Not yet.";
      } catch (e) { $("verify-msg").textContent = e.message; }
      btn.disabled = false;
    });

    $("create-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      showError("");
      if (!me) return showError("Enter your Codeforces handle first.");
      const f = ev.target;
      try {
        const data = await api("POST", "/api/duels", { n: +f.n.value, minutes: +f.minutes.value, hide_ratings: f.hide_ratings.checked });
        location.href = data.url;
      } catch (e) { showError(e.message); }
    });

    $("join-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      showError("");
      const raw = $("join-code").value.trim();
      const code = (raw.match(/([A-Za-z0-9]{4,8})\/?$/) || [])[1];
      if (!code) return showError("Enter a room code or paste the room link.");
      if (!me) return showError("Enter your Codeforces handle first.");
      try {
        await api("POST", `/api/duels/${code.toUpperCase()}/join`);
        location.href = `/duels/${code.toUpperCase()}`;
      } catch (e) { showError(e.message); }
    });

    function stopQueue() {
      clearInterval(queueTimer);
      queueTimer = null;
      $("queue-btn").textContent = "Find opponent";
      $("queue-msg").textContent = "";
    }

    async function pollQueue() {
      try {
        const s = await api("GET", "/api/duels/queue");
        if (s.status === "matched") { stopQueue(); location.href = `/duels/${s.code}`; return; }
        if (s.status === "idle") { stopQueue(); return; }
        $("queue-msg").textContent = `Searching ${mmss(s.waited)} · ratings ${s.lo}–${s.hi} · ${s.in_queue} in queue`;
      } catch (e) { stopQueue(); showError(e.message); }
    }

    $("queue-btn").addEventListener("click", async () => {
      showError("");
      if (queueTimer) {
        stopQueue();
        try { await api("DELETE", "/api/duels/queue"); } catch { /* ignore */ }
        return;
      }
      if (!me) return showError("Enter your Codeforces handle first.");
      try {
        await api("POST", "/api/duels/queue");
        $("queue-btn").textContent = "Cancel";
        queueTimer = setInterval(pollQueue, 2000);
        pollQueue();
      } catch (e) { showError(e.message); }
    });

    loadMe().then(renderMe).catch((e) => { renderMe({ player: null }); $("me-error").textContent = e.message; });
  }

  // ---------- duel room ----------

  // why it ended, for whoever is looking: the winner, the loser (mine = false) or somebody watching (mine = null)
  function reason(s, mine) {
    const r = s.result;
    const loser = r.players.find((h) => h !== r.winner);
    if (r.reason === "resign") return mine === null ? `${loser} resigned` : mine ? "your opponent resigned" : "you resigned";
    if (r.reason === "abandon") return mine === null ? `${loser} left` : mine ? "your opponent left" : "you were away too long";
    if (r.reason === "solved") return s.n === 1 ? "solved first" : "first to 2 problems";
    return "time ran out";
  }

  function room(root) {
    const code = root.dataset.code;
    let state = null, offset = 0, ws = null, wsDelay = 1000, pollTimer = null, pingTimer = null, me = null, busy = false;
    let confirming = false, gone = false, stageHtml = null, flashTimer = null;
    const now = () => Date.now() / 1000 + offset;

    $("share-link").value = `${location.origin}/duels/${code}`;
    $("share-copy").addEventListener("click", async () => {
      try { await navigator.clipboard.writeText($("share-link").value); $("share-copy").textContent = "Copied"; }
      catch { $("share-link").select(); }
    });

    function apply(s) {
      if (!s || gone) return;
      offset = s.server_now - Date.now() / 1000;
      state = s;
      render();
    }

    async function act(action) {
      if (busy) return;
      busy = true;
      try { apply(await api("POST", `/api/duels/${code}/${action}`)); }
      catch (e) { flash(e.message); }
      busy = false;
    }

    function flash(msg) {
      $("action-error").textContent = msg;
      clearTimeout(flashTimer);
      flashTimer = setTimeout(() => { $("action-error").textContent = ""; }, 6000);
    }

    // the server no longer knows this room: rooms live in its memory, so a restart ends them
    function roomGone() {
      if (gone) return;
      gone = true;
      state = null;
      stopPolling();
      $("share").hidden = true;
      $("conn").textContent = "";
      $("stage").replaceChildren(el("p", { text: "This duel no longer exists. It expired, or the server restarted; nothing was recorded for a duel cut short." }),
                                 el("p", {}, el("a", { href: "/duels", text: "Back to the lobby" })));
    }

    // --- connection: WebSocket, with polling while it's down ---
    function connect() {
      if (gone) return;
      const url = `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/duels/${code}`;
      try { ws = new WebSocket(url); } catch { return startPolling(); }
      ws.onopen = () => {
        ws.send(JSON.stringify({ type: "hello", token: getToken() }));
        wsDelay = 1000;
        stopPolling();
        $("conn").textContent = "Live";
        clearInterval(pingTimer);
        pingTimer = setInterval(() => { if (ws.readyState === 1) ws.send(JSON.stringify({ type: "ping" })); }, 20000);
      };
      ws.onmessage = (m) => {
        try { const msg = JSON.parse(m.data); if (msg.type === "state") apply(msg.state); } catch { /* ignore */ }
      };
      ws.onclose = (ev) => {
        clearInterval(pingTimer);
        if (ev.code === 4404 || gone) { roomGone(); return; }
        $("conn").textContent = "Live connection lost: updating every few seconds and reconnecting…";
        startPolling();
        setTimeout(connect, wsDelay);
        wsDelay = Math.min(30000, wsDelay * 2);
      };
    }
    // The browser may keep a page alive for its Back button, socket and all, and its player would look present for
    // minutes. Coming back is covered: the timers wake up and onclose reconnects.
    window.addEventListener("pagehide", () => { if (ws) ws.close(); });

    async function pollOnce() {
      try { apply(await api("GET", `/api/duels/${code}`)); }
      catch (e) { if (e.status === 404) roomGone(); else if (!gone) $("conn").textContent = "Can't reach CCCoach. Trying again…"; }
    }
    function startPolling() { if (!pollTimer) { pollTimer = setInterval(pollOnce, 3000); pollOnce(); } }
    function stopPolling() { clearInterval(pollTimer); pollTimer = null; }

    // --- drawing ---
    function seat(i) {
      const box = $(`seat-${i}`);
      const p = state.players[i];
      if (!p) { box.replaceChildren(el("div", { class: "muted", text: "Waiting for an opponent…" })); box.className = "duelist-card empty"; return; }
      box.className = "duelist-card" + (state.me === i ? " you" : "") + (state.result && state.result.winner === p.handle ? " winner" : "");
      const img = safeImg(p.avatar);
      let status = "";
      if (state.status === "waiting" && state.players.length === 2) status = p.ready ? "Ready" : "Not ready";
      if (!["finished", "cancelled"].includes(state.status)) {
        if (!p.connected && p.away_since) status = `Away ${mmss(now() - p.away_since)}`;
        else if (!status) status = "Here";
      }
      const showScore = ["running", "judging", "finished"].includes(state.status);
      box.replaceChildren(...[
        img ? el("img", { class: "avatar", src: img, alt: "" }) : el("div", { class: "avatar blank" }),
        el("div", { class: "who" },
          el("div", {}, el("a", { class: ratingClass(p.rating), href: `https://codeforces.com/profile/${encodeURIComponent(p.handle)}`,
                                  target: "_blank", rel: "noopener", text: p.handle }),
             state.me === i ? el("span", { class: "muted small", text: " (you)" }) : null,
             p.verified ? el("span", { class: "badge ok", title: "Owns this Codeforces account", text: "verified" }) : null),
          el("div", { class: "muted small", text: `${p.rating ? "CF " + p.rating : "unrated"} · duel ${p.duel_rating}` }),
          el("div", { class: "small seat-status" + (status.startsWith("Away") ? " loss-text" : status === "Ready" ? " win-text" : ""), text: status })),
        showScore ? el("div", { class: "score", text: String(p.solved) }) : null].filter(Boolean));
    }

    function meta() {
      const s = state;
      const pills = [s.n === 1 ? "1 problem" : "Best of 3", `${s.minutes} min`];
      if (s.hide_ratings) pills.push("ratings hidden");
      if (s.quick) pills.push("quick match");
      pills.push(s.rated ? "rated" : "unrated");
      const kids = pills.map((t) => el("span", { class: "pill", text: t }));
      if (s.band) kids.push(el("span", { class: "small muted", text: `Problems rated ${s.band.lo}–${s.band.hi} (target ${s.band.target})` }));
      $("room-meta").replaceChildren(...kids);
    }

    function stage() {
      const s = state, mine = s.me !== null, box = $("stage");
      const kids = [];
      if (!["countdown", "running", "judging"].includes(s.status)) confirming = false;
      const ask = (yes) => () => { confirming = yes; stage(); };
      const resign = () => confirming
        ? [el("span", { class: "small", text: "Resign? Your opponent wins." }), btn("Yes, resign", "resign", "sm"),
           el("button", { class: "ghost sm", type: "button", text: "Keep playing", onclick: ask(false) })]
        : [el("button", { class: "ghost sm", type: "button", text: "Resign", onclick: ask(true) })];
      const btn = (text, action, cls) => el("button", { class: cls || "", type: "button", text, onclick: () => act(action) });
      if (s.error) kids.push(el("p", { class: "error", text: s.error }));
      if (s.status === "waiting") {
        if (s.players.length < 2) {
          if (mine) kids.push(el("p", { text: "Waiting for your opponent to join. Send them the link above." }), btn("Close room", "leave", "ghost"));
          else if (me) kids.push(el("p", { text: `${s.players[0].handle} is waiting for an opponent.` }), btn(`Join as ${me.handle}`, "join"));
          else kids.push(el("p", {}, "To join, ", el("a", { href: `/duels?join=${code}`, text: "enter your Codeforces handle" }), " first."));
        } else if (mine) {
          const ready = s.players[s.me].ready;
          kids.push(el("p", { text: ready ? "Waiting for your opponent to press Ready…" : "Press Ready when you are. The problems appear 5 seconds after you're both ready." }),
                    el("div", { class: "paste-row" }, ready ? btn("Not ready", "unready", "ghost") : btn("Ready", "ready"),
                       btn(s.me === 0 ? "Close room" : "Leave", "leave", "ghost")));
          if (!s.rated) kids.push(el("p", { class: "muted small", text: "Unrated: duel ratings change only when both players have verified their handle in the lobby." }));
        } else kids.push(el("p", { class: "muted", text: "Waiting for both players to be ready." }));
      } else if (s.status === "preparing") {
        kids.push(el("p", { class: "big-note", text: "Picking problems neither of you has tried…" }));
      } else if (s.status === "countdown") {
        kids.push(el("div", { class: "countdown", id: "clock" }),
                  el("p", { class: "muted", text: "Get ready: open Codeforces and log in." }));
        if (mine) kids.push(el("div", { class: "paste-row" }, resign()));
      } else if (s.status === "running" || s.status === "judging") {
        kids.push(el("div", { class: "timer", id: "clock", text: s.status === "judging" ? "Time's up" : null }));
        kids.push(el("p", { class: "muted small", text: s.status === "judging"
          ? "Waiting for the last verdicts on submissions made in time…"
          : `Submit on Codeforces. ${s.n === 1 ? "First accepted solution wins." : "First to 2 problems wins; otherwise most solved when time runs out."}` }));
        if (mine) {
          const row = el("div", { class: "paste-row" }, resign());
          const opp = s.players[1 - s.me];
          if (opp && !opp.connected && opp.away_since) {
            const away = now() - opp.away_since;
            if (away >= s.away_claim) row.append(btn("Claim the win", "claim", "sm"));
            else row.append(el("span", { class: "small muted", text: `${opp.handle} is away; you can claim the win after ${mmss(s.away_claim)}.` }));
          }
          kids.push(row);
        }
      } else if (s.status === "finished" && s.result) {
        const r = s.result;
        const won = mine ? s.players[s.me].handle === r.winner : null;
        const title = r.winner === null ? "Draw" : won ? "You won!" : `${r.winner} wins`;
        const score = r.winner === null || r.winner === r.players[0] ? r.score : [...r.score].reverse();   // the winner's first
        kids.push(el("div", { class: "result-banner" + (r.winner && won ? " won" : "") },
          el("div", { class: "big", text: title }),
          el("div", { class: "muted", text: `${score.join("–")} · ${reason(s, won)}` })));
        if (r.rated && r.ratings_after) {
          kids.push(el("p", { class: "small" }, r.players.map((h, i) => {
            const d = r.ratings_after[i] - r.ratings_before[i];
            return el("span", { class: "delta" }, `${h}: ${r.ratings_before[i]} → ${r.ratings_after[i]} `,
                      el("b", { class: d >= 0 ? "win-text" : "loss-text", text: `(${d >= 0 ? "+" : ""}${d})` }));
          })));
        } else kids.push(el("p", { class: "muted small", text: "Unrated duel (both handles must be verified to change duel ratings)." }));
        kids.push(el("p", {}, el("a", { href: "/duels", text: "Back to the lobby" })));
      } else if (s.status === "cancelled") {
        kids.push(el("p", { text: "This room was closed." }), el("a", { href: "/duels", text: "Back to the lobby" }));
      }
      // Only when something changed: replacing a button under the mouse loses the click, and keyboard focus.
      const next = el("div", {}, kids), html = next.innerHTML;
      if (html !== stageHtml) { stageHtml = html; box.replaceChildren(...next.childNodes); }
      tickClock();
    }

    let problemsHtml = null;
    function problems() {
      const next = el("div", {}, state.problems.map((p) => {
        let status;
        if (p.winner) status = el("span", { class: "win-text", text: `Solved first by ${p.winner}${p.final ? "" : " (confirming…)"}` });
        else status = el("span", { class: "muted", text: state.status === "finished" ? "Unsolved" : "Open" });
        return el("div", { class: "card duel-problem" + (p.winner ? " taken" : "") },
          el("div", { class: "card-top" },
            el("span", {}, state.n > 1 ? `${p.label}. ` : "", p.name),
            el("span", { class: "rating " + ratingClass(p.rating), text: p.rating ? String(p.rating) : "rating hidden" })),
          el("div", { class: "muted small", text: `Codeforces ${p.contest_id}${p.index}` }),
          el("div", { class: "links" },
            el("a", { href: p.url, target: "_blank", rel: "noopener", text: "Problem" }),
            el("a", { href: p.submit_url, target: "_blank", rel: "noopener", text: "Submit" }),
            el("a", { href: p.solve_url, target: "_blank", rel: "noopener", text: "Code it in CCCoach" })),
          status);
      }));
      const html = next.innerHTML;
      if (html !== problemsHtml) { problemsHtml = html; $("problems").replaceChildren(...next.childNodes); }
    }

    function events() {
      const fmt = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      const list = [...state.events].reverse();
      $("events").replaceChildren(...(list.length ? list.map((e) =>
        el("li", { class: `ev ${e.kind}` }, el("span", { class: "muted small t", text: fmt(e.t) }), el("span", { text: e.text })))
        : [el("li", { class: "muted small", text: "Nothing yet." })]));
    }

    function render() {
      if (!state) return;
      $("share").hidden = !(state.status === "waiting" && state.players.length < 2 && state.me !== null);
      meta();
      seat(0); seat(1);
      stage();
      problems();
      events();
    }

    // Clocks tick locally from the server's timestamps; redraw the stage when it's time-dependent.
    function tickClock() {
      if (!state) return;
      const c = $("clock");
      if (state.status === "countdown" && c) c.textContent = String(Math.max(1, Math.ceil(state.start_at - now())));
      else if (state.status === "running" && c) {
        c.textContent = mmss(state.end_at - now());
        c.classList.toggle("low", state.end_at - now() < 60);
      }
    }
    setInterval(tickClock, 250);
    setInterval(() => { if (state && !["finished", "cancelled"].includes(state.status)) { seat(0); seat(1); if (state.status === "running") stage(); } }, 5000);

    loadMe().then((d) => { me = d.player; if (state) render(); }).catch(() => {});
    connect();
  }

  const lobbyRoot = $("lobby"), roomRoot = $("room");
  if (lobbyRoot) lobby(lobbyRoot);
  if (roomRoot) room(roomRoot);
})();
