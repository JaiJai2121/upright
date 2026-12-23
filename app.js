(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);

  // Build DOM without ever putting server or TikTok text through innerHTML.
  function el(tag, props = {}, ...kids) {
    const node = document.createElement(tag);
    for (const [key, val] of Object.entries(props)) {
      if (val == null || val === false) continue;
      if (key === "class") node.className = val;
      else if (key === "text") node.textContent = val;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), val);
      else node.setAttribute(key, val === true ? "" : val);
    }
    for (const kid of kids.flat()) if (kid != null) node.append(kid);
    return node;
  }

  const pad = (n) => String(n).padStart(2, "0");
  function clock(total) {
    const s = Math.max(0, Math.floor(total));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
    return h ? `${h}:${pad(m)}:${pad(s % 60)}` : `${m}:${pad(s % 60)}`;
  }
  function bytes(n) {
    if (n >= 1 << 30) return `${(n / (1 << 30)).toFixed(1)} GB`;
    if (n >= 1 << 20) return `${(n / (1 << 20)).toFixed(n >= 100 << 20 ? 0 : 1)} MB`;
    return `${Math.max(1, Math.round(n / 1024))} KB`;
  }
  const when = (t) =>
    new Date(t * 1000).toLocaleString(undefined, { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });

  async function api(path, { method = "GET", body } = {}) {
    const init = { method, headers: {} };
    if (method !== "GET") init.headers["X-Upright"] = "1";
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(path, init);
    } catch {
      throw new Error("Can't reach the app. Check that it's still running.");
    }
    if (res.status === 401) {
      document.body.hidden = true;
      document.querySelector("video")?.pause();
      location.replace("/login");
      throw new Error("Session ended.");
    }
    let data = null;
    try { data = await res.json(); } catch { /* not JSON */ }
    if (!res.ok) throw new Error((data && data.error) || `The app returned an error (${res.status}).`);
    return data;
  }

  // ---------- notices ----------
  function notify(message, kind = "ok") {
    const item = el("li", { class: `notice ${kind}`, role: kind === "error" ? "alert" : null },
      el("span", { text: message }),
      el("button", { class: "linkish", type: "button", text: "Dismiss", onclick: () => item.remove() }));
    $("#notices").append(item);
    if (kind !== "error") setTimeout(() => item.remove(), 8000);
  }

  // ---------- command line ----------
  const ui = { busy: false };

  async function withBusy(button, busyText, work) {
    if (ui.busy) return;
    ui.busy = true;
    const label = button.textContent;
    const all = document.querySelectorAll("#rec-form .btn");
    all.forEach((b) => (b.disabled = true));
    button.textContent = busyText;
    try {
      await work();
    } catch (err) {
      notify(err.message, "error");
    } finally {
      ui.busy = false;
      button.textContent = label;
      all.forEach((b) => (b.disabled = false));
    }
  }

  async function record(name) {
    const s = await api("/api/rec", { method: "POST", body: { username: name } });
    $("#username").value = "";
    notify(`Recording @${s.username}.`);
    await refreshStatus(true);
  }

  async function watch(name) {
    const r = await api("/api/watch", {method:"POST",body:{username:name}});
    $("#username").value = "";
    notify("@" + r.username + (r.paused ? " is paused by the owner." :
      r.added ? " added to Auto Live." : " is already on Auto Live."));
    await refreshStatus(true);
  }

  $("#rec-form").addEventListener("submit", e => {
    e.preventDefault();
    const name = $("#username").value.trim();
    if (!name) return $("#username").focus();
    withBusy($("#btn-watch"), "Adding…", () => watch(name));
  });
  $("#btn-rec").addEventListener("click", () => {
    const name = $("#username").value.trim();
    if (!name) return $("#username").focus();
    withBusy($("#btn-rec"), "Finding the live…", () => record(name));
  });

  async function manage(name, action) {
    if (action === "remove" && !confirm("Remove @" + name +
       " from Auto Live? Current and saved recordings are kept.")) return;
    try {
      await api("/api/owner/watch", {method:"POST",body:{username:name, action}});
      await refreshStatus(true);
    } catch(err) { notify(err.message, "error"); }
  }

  function renderWatches(data, limit) {
    const key = JSON.stringify(data);
    if (ui.watchKey === key) return;
    const {rows, low, interval} = data;
    $("#auto-count").textContent = rows.length + " / " + data.limit + " creators";
    $("#auto-disk").hidden = !low;
    $("#auto-help").textContent = "Checks about every " + interval + " seconds · Up to " +
      limit + " recordings at once." + (ui.owner ?
      " Pause and Remove affect future checks. Stop skips the rest of that live." :
      " Only the owner can pause or remove watches.");
    const list = $("#watchlist");
    list.replaceChildren();
    if (!rows.length) list.append(el("li",{class:"watch-empty",text:"Search a username to start your watchlist."}));
    for (const r of rows) {
      const controls = el("div",{class:"watch-actions"});
      if (ui.owner) {
        const action = r.paused ? "resume" : "pause";
        controls.append(el("button",{class:"btn btn-small",type:"button",text:r.paused ? "Resume" : "Pause",
          onclick:()=>manage(r.name,action)}),
          el("button",{class:"btn btn-small",type:"button",text:"Remove",onclick:()=>manage(r.name,"remove")}));
      }
      const status = r.state === "Recording" ? "recording" : r.paused ? "paused" : "";
      list.append(el("li",{class:"line watch-row"},
        el("div",{class:"watch-info"},el("strong",{text:"@"+r.name}),
           el("span",{class:"watch-state "+status,text:r.state}),
           r.checked ? el("small",{text:"Last check " + when(r.checked)}) : null),controls));
    }
    ui.watchKey = key;
  }

  $("#username").disabled = false;

  // ---------- active recordings ----------
  const frames = new Map(); // lowercase username -> parts of that card

  function buildFrame(s) {
    const user = s.username.toLowerCase();
    const timer = el("span", { class: "timer", text: clock(s.seconds) });
    const badge = el("div", { class: "badge", role: "img", "aria-label": "Recording" },
      el("span", { class: "dot", "aria-hidden": "true" }), timer);
    const img = el("img", { class: "shot", alt: `Latest frame from @${s.username}'s live`, hidden: true });
    const title = el("p", { class: "frame-title" });
    const fit = el("p", { class: "fit" });
    const viewers = el("p", { class: "viewers" });
    const stop = el("button", { type: "button", class: "btn btn-small", text: "Stop" });
    stop.addEventListener("click", async () => {
      stop.disabled = true;
      try { await api(`/api/stop/${encodeURIComponent(user)}`, { method: "POST" }); await refreshStatus(true); }
      catch (err) { notify(err.message, "error"); stop.disabled = false; }
    });
    const watch = el("a", { class: "linkish", href: s.watch_url, target: "_blank", rel: "noopener noreferrer", text: "Watch on TikTok" });

    const root = el("article", { class: "frame" },
      el("div", { class: "viewfinder" },
        el("div", { class: "screen" }, img, badge, el("div", { class: "who", text: `@${s.username}` })),
        el("span", { class: "marks", "aria-hidden": "true" })),
      el("div", { class: "frame-info" }, title, fit, viewers, el("div", { class: "row" }, stop, watch)));

    return { root, user, timer, badge, img, title, fit, viewers, stop, base: s.seconds, at: Date.now(), hasPreview: false };
  }

  function updateFrame(f, s) {
    f.base = s.seconds;
    f.at = Date.now();
    f.title.textContent = s.title || "";
    f.title.hidden = !s.title;
    const lay = s.layout;
    f.fit.textContent = lay.cropped ? `Cropped to 9:16 from ${lay.width}×${lay.height}` : `Vertical ${lay.width}×${lay.height}`;
    f.fit.classList.toggle("cropped", lay.cropped);
    f.viewers.textContent = s.viewers != null ? `${s.viewers.toLocaleString()} watching` : "";
    f.viewers.hidden = s.viewers == null;
    f.stop.textContent = s.stopping ? "Stopping…" : "Stop";
    f.stop.disabled = s.stopping;
    f.stop.hidden = s.automatic && !ui.owner;
    f.badge.classList.toggle("stopping", s.stopping);
    if (s.preview && !f.hasPreview) { f.hasPreview = true; loadPreview(f); }
  }

  function loadPreview(f) {
    const probe = new Image();
    probe.onload = () => { f.img.src = probe.src; f.img.hidden = false; };
    probe.src = `/api/preview/${encodeURIComponent(f.user)}?t=${Date.now()}`;
  }

  function syncActive(list, limit) {
    const seen = new Set();
    for (const s of list) {
      const key = s.username.toLowerCase();
      seen.add(key);
      let f = frames.get(key);
      if (!f) {
        f = buildFrame(s);
        frames.set(key, f);
        $("#stage").append(f.root);
      }
      updateFrame(f, s);
    }
    for (const [key, f] of frames) {
      if (!seen.has(key)) { f.root.remove(); frames.delete(key); }
    }
    $("#ghost").hidden = frames.size > 0;
    $("#slots").textContent = frames.size ? `Recording ${frames.size} of ${limit}` : "Not recording";
  }

  setInterval(() => {
    for (const f of frames.values()) f.timer.textContent = clock(f.base + (Date.now() - f.at) / 1000);
  }, 1000);

  setInterval(() => {
    if (document.hidden) return;
    for (const f of frames.values()) if (f.hasPreview) loadPreview(f);
  }, 3000);

  // ---------- status polling ----------
  const poll = { boot: null, lastEvent: 0, running: false, offline: false };

  async function refreshStatus(force = false) {
    if (poll.running || (document.hidden && !force)) return;
    poll.running = true;
    try {
      const s = await api("/api/status");
      if (poll.identity && poll.identity !== s.who) { location.reload(); return; }
      poll.identity = s.who;
      ui.owner = s.owner;
      $("#who").textContent = s.who;
      $("#panel").hidden = $("#archiveTab").hidden = !s.owner;
      if (poll.version !== s.version || poll.boot !== s.boot) {
        if (await refreshLibrary()) poll.version = s.version;
      }
      if (poll.offline) { poll.offline = false; $("#offline").hidden = true; refreshLibrary(); }
      const newest = s.events.reduce((m, e) => Math.max(m, e.id), 0);
      if (poll.boot !== s.boot) { poll.boot = s.boot; poll.lastEvent = newest; } // don't replay old events
      let libraryChanged = false;
      for (const ev of s.events) {
        if (ev.id <= poll.lastEvent) continue;
        poll.lastEvent = ev.id;
        notify(ev.message, ev.kind === "done" ? "ok" : "error");
        if (ev.file) libraryChanged = true;
      }
      syncActive(s.active, s.limit);
      renderWatches(s.auto, s.limit);
      if (libraryChanged) await refreshLibrary();
    } catch {
      poll.offline = true;
      $("#offline").hidden = false;
    } finally {
      poll.running = false;
    }
  }

  setInterval(refreshStatus, 2000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshStatus(true); });

  // ---------- library ----------
  async function refreshLibrary() {
    let result;
    try { result = await api("/api/library"); } catch { return false; }
    const items = result.items.filter(it => !!it.archived === !!ui.archive);
    $("#h-lib").textContent = ui.archive ? "Private archive" : "Recordings";
    $("#archiveTab").textContent = ui.archive ? "Back to recordings" :
      "View archive (" + result.items.filter(it => it.archived).length + ")";
    $("#storage").textContent = items.length + (items.length === 1 ? " file" : " files") +
      (ui.owner ? " · " + bytes(result.free) + " free on disk" : "");
    const list = $("#library");
    list.replaceChildren();
    if (!items.length) {
      list.append(el("li", { class: "empty", text: ui.archive ? "Archived videos stay on disk until restored." : "Finished recordings show up here." }));
      return true;
    }
    for (const it of items) {
      const url = `/files/${encodeURIComponent(it.username)}/${encodeURIComponent(it.name)}`;
      const meta = el("p", { class: "take-meta" },
        it.seconds != null ? el("span", { text: clock(it.seconds) }) : null,
        el("span", { text: bytes(it.size) }),
        el("span", { text: when(it.modified) }),
        it.playable ? null : el("span", { text: "mkv file, download to play" }));

      const actions = el("div", { class: "take-actions" },
        it.playable ? el("button", { type: "button", class: "btn btn-small", text: "Play", onclick: () => play(url, `@${it.username}`) }) : null,
        el("a", { class: "btn btn-small", href: `${url}?download=1`, download: it.name, text: "Download" }),
        ui.owner ? el("button", {
          type: "button", class: "btn btn-small", text: it.archived ? "Restore" : "Archive",
          onclick: async () => {
            if (!confirm(it.archived ? "Make this recording visible to guests again?" :
              "Hide this recording from guests? The video stays on disk.")) return;
            try {
              await api("/api/owner/archive/" + encodeURIComponent(it.username) + "/" + encodeURIComponent(it.name),
                { method:"POST", body:{archive:!it.archived} });
              await refreshLibrary();
            } catch(err) { notify(err.message,"error"); }
          }
        }) : null);

      list.append(el("li", { class: "take" },
        el("div", { class: "thumb" }, it.thumb ? el("img", { src: url.replace(/\.[^./]+$/, ".jpg"), alt: "", loading: "lazy" }) : null),
        el("div", { class: "take-main" },
          el("p", { class: "take-name", text: `@${it.username}` }),
          it.title ? el("p", { class: "take-title", text: it.title }) : null,
          meta),
        actions));
    }
    return true;
  }

  // ---------- player ----------
  const dialog = $("#player");
  function play(url, label) {
    $("#player-title").textContent = label;
    const video = $("video", dialog);
    video.src = url;
    dialog.showModal();
    video.play().catch(() => {});
  }
  dialog.addEventListener("click", (e) => { if (e.target === dialog) dialog.close(); });
  dialog.addEventListener("close", () => {
    const video = $("video", dialog);
    video.pause();
    video.removeAttribute("src");
    video.load();
  });

  $("#logout").onclick = async () => {
    try { await api("/api/logout", {method:"POST"}); location.replace("/login"); }
    catch(err) { notify(err.message,"error"); }
  };
  window.addEventListener("pageshow", e => { if (e.persisted) location.reload(); });
  $("#archiveTab").onclick = () => { ui.archive = !ui.archive; refreshLibrary(); };
  const feedback = text => $("#feedback").textContent = text;
  let lastPeople, lastHistory;
  async function panel() {
    if (!ui.owner || document.hidden) return;
    try {
      const {users,history} = await api("/api/owner");
      $("#liveCount").textContent = users.filter(u=>u.online).length + " online";
      const key = JSON.stringify(users.map(u=>[u.id,u.online,Math.floor(u.seen/60)]));
      if (key !== lastPeople) {
        lastPeople = key;
        $("#people").replaceChildren(...users.map(u=>el("li", {class:"line"},
          el("div",{}, el("strong",{text:u.label + (u.me ? " (you)" : "")}),
            el("small",{class:u.online ? "lit" : "",text:(u.online ? "Online" : "Last seen " + when(u.seen)) +
              " · Joined " + when(u.start)})),
          u.me ? null : el("button",{type:"button",class:"btn btn-small",text:"Kick",onclick:()=>kick(u.id,u.label)}))));
      }
      if (history[0]?.[0] !== lastHistory) {
        lastHistory = history[0]?.[0];
        $("#history").replaceChildren(...history.map(([at,who,action])=>el("li",{},
          el("time",{text:when(at)}),el("strong",{text:who}),el("span",{text:action}))));
      }
    } catch(err) { feedback(err.message); }
  }
  async function kick(id, label) {
    if (!confirm("Sign out " + label + "?")) return;
    try {
      const r = await api("/api/owner/kick",{method:"POST",body:{id}});
      feedback("Sessions signed out: " + r.count);
      await panel();
    } catch(err) { feedback(err.message); }
  }
  $("#kickAll").onclick = () => kick("guests","all guests");
  $("#rotate").onsubmit = async e => {
    e.preventDefault();
    const form = e.currentTarget;
    const password = form.elements.nextPass.value;
    if (password !== form.elements.repeatPass.value) return feedback("Passwords do not match.");
    if (!confirm("Change the guest password and sign out every guest?")) return;
    try {
      await api("/api/owner/password",{method:"POST",body:{password}});
      form.reset();
      feedback("Guest password changed. All guests signed out.");
      await panel();
    } catch(err) { feedback(err.message); }
  };
  $("#panel").ontoggle = () => { if ($("#panel").open) panel(); };
  setInterval(() => { if ($("#panel").open) panel(); }, 4000);
  refreshStatus(true).then(panel);
})();
