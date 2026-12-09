/* SEA-Cockpit: kleine Helfer für Charts und Chat (kein Framework). */
(function () {
  const C = { blau: "#313E72", tuerkis: "#67C7EF", rot: "#CF2E2E", grau: "#9aa5bf" };

  function fmtEur(v) { return v == null ? "–" : v.toLocaleString("de-DE", { style: "currency", currency: "EUR" }); }

  window.seaChart = function (canvasId, series, opts) {
    if (!window.Chart) return;
    const el = document.getElementById(canvasId);
    if (!el || !series || !series.length) return;
    const labels = series.map(d => d.date.slice(8, 10) + "." + d.date.slice(5, 7) + ".");
    const datasets = [
      { label: "Kosten (€)", data: series.map(d => d.cost), borderColor: C.blau, backgroundColor: C.blau, yAxisID: "y", tension: .25, pointRadius: 0, borderWidth: 2 },
      { label: "Klicks", data: series.map(d => d.clicks), borderColor: C.tuerkis, backgroundColor: C.tuerkis, yAxisID: "y1", tension: .25, pointRadius: 0, borderWidth: 2 },
      { label: "Conversions", data: series.map(d => d.conversions), type: "bar", backgroundColor: C.rot, yAxisID: "y1", maxBarThickness: 10 },
    ];
    if (opts && opts.marker) {
      // vertikale Markierung (z. B. Experimentstart) als Dataset
      const maxCost = Math.max(...series.map(d => d.cost || 0));
      datasets.push({ label: opts.markerLabel || "Start", data: series.map(d => d.date === opts.marker ? maxCost : null), type: "bar", backgroundColor: "rgba(207,46,46,.25)", yAxisID: "y", maxBarThickness: 4 });
    }
    new Chart(el, {
      type: "line",
      data: { labels, datasets },
      options: {
        responsive: true, interaction: { mode: "index", intersect: false },
        plugins: { legend: { position: "bottom", labels: { boxWidth: 12 } }, tooltip: { callbacks: { label: ctx => ctx.dataset.label.startsWith("Kosten") ? ctx.dataset.label + ": " + fmtEur(ctx.parsed.y) : ctx.dataset.label + ": " + ctx.parsed.y } } },
        scales: {
          x: { ticks: { maxTicksLimit: 12, color: "#6b7591" }, grid: { display: false } },
          y: { position: "left", ticks: { color: "#6b7591", callback: v => v + " €" }, grid: { color: "#eef1f7" } },
          y1: { position: "right", ticks: { color: "#6b7591" }, grid: { display: false }, beginAtZero: true },
        },
      },
    });
  };

  window.seaLoadTimeseries = function (canvasId, params) {
    const q = new URLSearchParams(params || {}).toString();
    fetch("/api/timeseries?" + q, { credentials: "same-origin" }).then(r => r.json()).then(data => {
      const empty = document.getElementById(canvasId + "-empty");
      if (empty) empty.hidden = !!(data && data.length);
      const cv = document.getElementById(canvasId);
      if (cv) cv.hidden = !(data && data.length);
      window.seaChart(canvasId, data);
    });
  };

  // Auswahlkarten (Frage + Optionen) unter einer Antwort rendern; Klick sendet die Option als Nachricht
  function renderChoices(container, cards, send) {
    (cards || []).forEach(card => {
      const box = document.createElement("div");
      box.className = "choices";
      if (card.question) { const q = document.createElement("div"); q.className = "choices-q"; q.textContent = card.question; box.appendChild(q); }
      card.options.forEach(opt => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "choice";
        b.innerHTML = "<span class='choice-label'></span>" + (opt.description ? "<span class='choice-desc'></span>" : "");
        b.querySelector(".choice-label").textContent = opt.label;
        if (opt.description) b.querySelector(".choice-desc").textContent = opt.description;
        b.addEventListener("click", () => {
          box.querySelectorAll(".choice").forEach(x => { x.disabled = true; x.classList.toggle("chosen", x === b); });
          send(card.question ? card.question + " → " + opt.label : opt.label);
        });
        box.appendChild(b);
      });
      container.appendChild(box);
    });
  }

  // Chat
  window.seaChat = function (formId, logId, thread) {
    const form = document.getElementById(formId), log = document.getElementById(logId);
    if (!form) return;
    const ta = form.querySelector("textarea"), btn = form.querySelector("button");
    function add(role, html, tools) {
      const div = document.createElement("div");
      div.className = "msg " + role;
      div.innerHTML = html;
      if (tools && tools.length) {
        const t = document.createElement("div");
        t.className = "toolcalls";
        t.textContent = "Werkzeuge: " + tools.map(x => x.name).join(", ");
        div.appendChild(t);
      }
      log.appendChild(div);
      window.scrollTo(0, document.body.scrollHeight);
      return div;
    }
    function esc(s) { return s.replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }
    const att = seaAttach(form, ta);
    const run = seaBusy(btn);
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      if (run.busy()) { if (e.submitter === btn) run.stop(); return; }
      const q = ta.value.trim(), files = att.get(), shown = att.shown();
      if (!q && !files.length) return;
      add("user", shownHtml(shown) + esc(q).replace(/\n/g, "<br>"));
      ta.value = ""; att.clear();
      const pending = add("assistant", "<span class='muted'>Analysiere …</span>");
      const job = run.start(() => { pending.innerHTML = ABORTED; });
      fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", signal: job.ctrl.signal, body: JSON.stringify({ question: q, thread, files, request_id: job.id }) })
        .then(r => r.ok ? r.json() : r.json().then(d => Promise.reject(new Error(d.detail || r.status))))
        .then(d => { if (d.cancelled) { pending.innerHTML = ABORTED; return; } pending.innerHTML = d.answer_html || esc(d.answer || ""); if (d.tool_calls && d.tool_calls.length) { const t = document.createElement("div"); t.className = "toolcalls"; t.textContent = "Werkzeuge: " + d.tool_calls.map(x => x.name).join(", "); pending.appendChild(t); } renderChoices(pending, d.choices, q2 => { ta.value = q2; form.requestSubmit(); }); if (window.seaChatSideRefresh) window.seaChatSideRefresh(); })
        .catch(err => { if (err.name === "AbortError") { pending.innerHTML = ABORTED; return; } pending.innerHTML = "<span class='err'>Fehler: " + esc(String(err)) + "</span>"; })
        .finally(() => { run.done(); ta.focus(); });
    });
    ta.addEventListener("keydown", function (e) { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") form.requestSubmit(); });
  };

  // Senden-Button wird während einer Antwort zum Stopp-Button. Abbruch: Anfrage im Browser abbrechen und dem Server
  // melden, damit er die Antwort verwirft (läuft ein Modellaufruf gerade, endet er noch, wird aber nicht gespeichert).
  function seaBusy(btn) {
    let state = null;
    const label = btn.textContent;
    return {
      busy: () => !!state,
      start(onStop) {
        const id = (window.crypto && crypto.randomUUID) ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2);
        state = { id, ctrl: new AbortController(), onStop };
        btn.classList.add("stop"); btn.textContent = "Stopp"; btn.title = "Antwort abbrechen"; btn.disabled = false;
        return state;
      },
      stop() {
        if (!state) return;
        const s = state;
        fetch("/api/chat/cancel", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify({ request_id: s.id }) }).catch(() => {});
        s.ctrl.abort();
        if (s.onStop) s.onStop();
      },
      done() { state = null; btn.classList.remove("stop"); btn.textContent = label; btn.title = ""; btn.disabled = false; },
    };
  }
  const ABORTED = "<span class='muted'>Abgebrochen.</span>";

  // Anhänge im Chat: Screenshots (Strg+V, Ziehen, Button; im Browser verkleinert) sowie Excel, CSV und PDF.
  const FILE_ACCEPT = "image/png,image/jpeg,image/webp,image/gif,application/pdf,.pdf,.xlsx,.xlsm,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,.csv,text/csv";
  const FILE_MAX = { image: 4.5e6, pdf: 20e6, excel: 10e6, csv: 5e6 };
  function fileKind(f) {
    const n = (f.name || "").toLowerCase();
    if (f.type && f.type.startsWith("image/")) return "image";
    if (f.type === "application/pdf" || n.endsWith(".pdf")) return "pdf";
    if (n.endsWith(".xlsx") || n.endsWith(".xlsm")) return "excel";
    if (n.endsWith(".csv")) return "csv";
    if (n.endsWith(".xls")) return "xls";
    return null;
  }
  const KIND_LABEL = { pdf: "PDF", excel: "Excel", csv: "CSV" };
  function seaAttach(form, ta) {
    const MAX = 4, EDGE = 1600;
    let items = [];
    const strip = document.createElement("div");
    strip.className = "attach-strip";
    form.parentNode.insertBefore(strip, form);
    const file = document.createElement("input");
    file.type = "file"; file.accept = FILE_ACCEPT; file.multiple = true; file.hidden = true;
    const pick = document.createElement("button");
    pick.type = "button"; pick.className = "btn ghost attach-btn"; pick.title = "Screenshot, Excel, CSV oder PDF anhängen (Bilder auch mit Strg+V)"; pick.textContent = "Datei";
    form.insertBefore(pick, form.querySelector("button[type=submit]"));
    form.appendChild(file);
    function render() {
      strip.innerHTML = "";
      items.forEach((it, i) => {
        const w = document.createElement("div"); w.className = "attach-item" + (it.kind === "image" ? "" : " doc");
        if (it.kind === "image") {
          const img = document.createElement("img"); img.src = it.data; img.alt = "Screenshot " + (i + 1); w.appendChild(img);
        } else {
          const chip = document.createElement("span"); chip.className = "file-chip"; chip.textContent = KIND_LABEL[it.kind] + " · " + it.name; w.appendChild(chip);
        }
        const x = document.createElement("button"); x.type = "button"; x.textContent = "×"; x.title = "Entfernen";
        x.addEventListener("click", () => { items.splice(i, 1); render(); });
        w.appendChild(x); strip.appendChild(w);
      });
      strip.hidden = !items.length;
    }
    function shrink(blob) {
      return new Promise((resolve, reject) => {
        const url = URL.createObjectURL(blob), img = new Image();
        img.onload = () => {
          const k = Math.min(1, EDGE / Math.max(img.width, img.height));
          const c = document.createElement("canvas");
          c.width = Math.round(img.width * k); c.height = Math.round(img.height * k);
          c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
          URL.revokeObjectURL(url);
          let data = c.toDataURL("image/png");
          if (data.length > 4000000) data = c.toDataURL("image/jpeg", 0.88);  // Fotos/große Bilder kleiner als JPEG
          resolve(data);
        };
        img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("Bild nicht lesbar")); };
        img.src = url;
      });
    }
    function readRaw(f) {
      return new Promise((resolve, reject) => { const r = new FileReader(); r.onload = () => resolve(r.result); r.onerror = () => reject(r.error); r.readAsDataURL(f); });
    }
    function addFiles(files) {
      [...files].forEach(f => {
        const kind = fileKind(f);
        if (!kind) { alert("„" + f.name + "“: unterstützt sind Bilder, Excel (.xlsx), CSV und PDF."); return; }
        if (kind === "xls") { alert("„" + f.name + "“ ist eine alte Excel-Datei. Bitte als .xlsx speichern."); return; }
        if (kind !== "image" && f.size > FILE_MAX[kind]) { alert("„" + f.name + "“ ist zu groß (max. " + Math.round(FILE_MAX[kind] / 1e6) + " MB)."); return; }
        if (items.length >= MAX) { alert("Höchstens " + MAX + " Anhänge je Nachricht."); return; }
        const job = kind === "image" ? shrink(f) : readRaw(f);
        job.then(data => { if (items.length < MAX) { items.push({ data, name: f.name || "Screenshot", kind }); render(); } })
           .catch(() => alert("„" + f.name + "“ konnte nicht gelesen werden"));
      });
    }
    pick.addEventListener("click", () => file.click());
    file.addEventListener("change", () => { addFiles(file.files); file.value = ""; });
    ta.addEventListener("paste", e => {
      const files = [...(e.clipboardData ? e.clipboardData.items : [])].filter(i => i.kind === "file").map(i => i.getAsFile()).filter(Boolean);
      if (files.length) { e.preventDefault(); addFiles(files); }
    });
    form.addEventListener("dragover", e => { e.preventDefault(); form.classList.add("drop"); });
    form.addEventListener("dragleave", () => form.classList.remove("drop"));
    form.addEventListener("drop", e => { e.preventDefault(); form.classList.remove("drop"); addFiles(e.dataTransfer.files); });
    render();
    return {
      get: () => items.map(it => ({ data: it.data, name: it.name })),
      shown: () => items.map(it => ({ kind: it.kind, src: it.data, name: it.name })),
      clear: () => { items = []; render(); }, count: () => items.length,
    };
  }
  document.addEventListener("click", e => { const im = e.target.closest("img.msg-img"); if (im && !im.src.startsWith("data:")) window.open(im.src, "_blank", "noopener"); });
  // Anhänge einer Nachricht: Bilder als Vorschau, Dateien als Chip (mit Link, sobald gespeichert)
  function escAtt(s) { return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }
  function attHtml(images, files) {
    const imgs = (images || []).map(src => '<img class="msg-img" src="' + src + '" alt="Screenshot">').join("");
    const docs = (files || []).map(f => {
      const label = escAtt((KIND_LABEL[f.kind] || "Datei") + " · " + f.name);
      return f.url ? '<a class="file-chip" href="' + f.url + '" download>' + label + "</a>" : '<span class="file-chip">' + label + "</span>";
    }).join("");
    return imgs + (docs ? '<div class="msg-files">' + docs + "</div>" : "");
  }
  function shownHtml(list) {
    return attHtml(list.filter(x => x.kind === "image").map(x => x.src), list.filter(x => x.kind !== "image"));
  }


  // Großansicht: Seitenleiste mit bisherigen Gesprächen; „Chat verkleinern“ übergibt das Gespräch ans Panel und springt zurück.
  window.seaChatSide = function (thread, back) {
    const nav = document.getElementById("chat-threads");
    if (!nav) return;
    const escS = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
    const from = "&from=" + encodeURIComponent(back || "/");
    function render(groups) {
      nav.innerHTML = groups.length ? groups.map(g => '<div class="thread-group"><div class="thread-label">' + escS(g.label) + "</div>" +
        g.threads.map(t => '<div class="thread-item' + (t.thread === thread ? " active" : "") + '" data-thread="' + escS(t.thread) + '"><a href="/chat?thread=' + encodeURIComponent(t.thread) + from + '" title="' + escS(t.title) + '">' + escS(t.title) + '</a><button type="button" class="thread-del" title="Gespräch löschen" aria-label="Gespräch löschen">×</button></div>').join("") + "</div>").join("")
        : '<p class="small muted">Noch keine Gespräche.</p>';
    }
    window.seaChatSideRefresh = function () {
      fetch("/api/chat/threads", { credentials: "same-origin" }).then(r => r.json()).then(d => render(d.groups || [])).catch(() => {});
    };
    nav.addEventListener("click", e => {
      const del = e.target.closest(".thread-del");
      if (!del) return;
      const item = del.closest(".thread-item"), t = item.dataset.thread;
      if (!confirm("Dieses Gespräch endgültig löschen?")) return;
      fetch("/api/chat/thread/delete", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify({ thread: t }) })
        .then(r => { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(() => { if (t === thread) location.href = "/chat?" + from.slice(1); else window.seaChatSideRefresh(); })
        .catch(() => alert("Löschen fehlgeschlagen"));
    });
    const small = document.getElementById("chat-small");
    if (small) small.addEventListener("click", () => { try { localStorage.setItem("sea-panel-thread", thread); } catch (e) {} });
  };

  // Suchbegriffs-Triage: Entscheidung per Klick, Zeile wird markiert (kein Reload)
  window.seaTriage = function (tableId) {
    const table = document.getElementById(tableId);
    if (!table) return;
    table.addEventListener("click", e => {
      const btn = e.target.closest("button[data-decision]");
      if (!btn) return;
      const tr = btn.closest("tr"), cell = btn.closest(".triage-cell");
      const payload = { platform: tr.dataset.platform, search_term: tr.dataset.term, decision: btn.dataset.decision, negative_match: btn.dataset.match || "phrase" };
      cell.querySelectorAll("button").forEach(b => b.disabled = true);
      fetch("/api/suchbegriffe/entscheidung", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", body: JSON.stringify(payload) })
        .then(r => r.json())
        .then(d => {
          let badge = cell.querySelector(".badge");
          if (!badge) { badge = document.createElement("span"); cell.insertBefore(badge, cell.firstChild); }
          const dec = d.decision.decision;
          badge.className = "badge " + (dec === "ausschliessen" ? "kritisch" : dec === "behalten" ? "umgesetzt" : "warn");
          badge.textContent = dec + (dec === "ausschliessen" ? " (" + d.decision.negative_match + ")" : "");
          tr.classList.add("decided");
        })
        .catch(() => alert("Speichern fehlgeschlagen"))
        .finally(() => cell.querySelectorAll("button").forEach(b => b.disabled = false));
    });
  };

  // Analyst-Panel: Chat rechts auf jeder Seite, schickt die offene Seite (Pfad + Filter) als Kontext mit.
  function seaPanel() {
    const panel = document.getElementById("sea-panel");
    if (!panel) return;
    document.body.classList.add("has-panel");
    const user = panel.dataset.user;
    const log = document.getElementById("panel-log"), form = document.getElementById("panel-form");
    const ta = form.querySelector("textarea"), btn = form.querySelector("button[type=submit]");
    const ctxEl = document.getElementById("panel-ctx");
    const memToggle = document.getElementById("panel-memory");
    const store = { get: (k, d) => { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} } };
    let thread = store.get("sea-panel-thread", "panel-" + user);
    if (!thread.startsWith("panel-" + user) && !thread.startsWith(user + "-")) thread = "panel-" + user;  // auch aus der Großansicht übernommen

    function esc(s) { return String(s).replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }
    function add(role, html) {
      const div = document.createElement("div");
      div.className = "msg " + role;
      div.innerHTML = html;
      log.appendChild(div);
      log.scrollTop = log.scrollHeight;
      return div;
    }
    function pageInfo() {
      const query = {};
      new URLSearchParams(location.search).forEach((v, k) => { query[k] = v; });
      return { path: location.pathname, query };
    }
    function loadHistory() {
      fetch("/api/chat/history?thread=" + encodeURIComponent(thread), { credentials: "same-origin" })
        .then(r => r.json())
        .then(d => {
          (d.messages || []).forEach((m, i, arr) => {
            const div = add(m.role, m.role === "assistant" ? m.html : attHtml(m.images, m.files) + esc(m.text).replace(/\n/g, "<br>"));
            if (m.role === "assistant" && i === arr.length - 1) renderChoices(div, m.choices, send);  // nur die letzte Karte bleibt klickbar
          });
          log.scrollTop = log.scrollHeight;
        }).catch(() => {});
    }
    let att = null;
    const run = seaBusy(btn);
    function send(q) {
      if (run.busy()) return;
      const files = att ? att.get() : [], shown = att ? att.shown() : [];
      if (!q && !files.length) return;
      add("user", shownHtml(shown) + esc(q).replace(/\n/g, "<br>"));
      ta.value = ""; if (att) att.clear();
      const pending = add("assistant", "<span class='muted'>" + (files.length ? "Schaue mir den Anhang und die Daten an …" : "Schaue mir die Daten an …") + "</span>");
      const job = run.start(() => { pending.innerHTML = ABORTED; });
      fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" }, credentials: "same-origin", signal: job.ctrl.signal, body: JSON.stringify({ question: q, thread, page: pageInfo(), memory: memToggle ? memToggle.checked : true, files, request_id: job.id }) })
        .then(r => r.ok ? r.json() : r.json().then(d => Promise.reject(new Error(d.detail || r.status))))
        .then(d => {
          if (d.cancelled) { pending.innerHTML = ABORTED; return; }
          pending.innerHTML = d.answer_html || esc(d.answer || "");
          const meta = [];
          if (d.tool_calls && d.tool_calls.length) meta.push("Werkzeuge: " + d.tool_calls.map(x => x.name).join(", "));
          if (d.model) meta.push(d.model);
          if (meta.length) { const t = document.createElement("div"); t.className = "model"; t.textContent = meta.join(" · "); pending.appendChild(t); }
          renderChoices(pending, d.choices, send);
          log.scrollTop = log.scrollHeight;
        })
        .catch(err => { if (err.name === "AbortError") { pending.innerHTML = ABORTED; return; } pending.innerHTML = "<span class='err'>Fehler: " + esc(String(err)) + "</span>"; })
        .finally(() => { run.done(); ta.focus(); });
    }

    const title = document.querySelector("main h1");
    if (ctxEl) ctxEl.textContent = "Kontext: " + (title ? title.textContent.trim() : location.pathname);
    att = seaAttach(form, ta);
    form.addEventListener("submit", e => {
      e.preventDefault();
      if (run.busy()) { if (e.submitter === btn) run.stop(); return; }  // Strg+Enter bricht nicht versehentlich ab
      send(ta.value.trim());
    });
    ta.addEventListener("keydown", e => { if ((e.metaKey || e.ctrlKey) && e.key === "Enter") form.requestSubmit(); });
    document.getElementById("panel-chips").addEventListener("click", e => { const b = e.target.closest("button[data-q]"); if (b) send(b.dataset.q); });
    document.getElementById("panel-new").addEventListener("click", () => {
      thread = "panel-" + user + "-" + Date.now().toString(36);
      store.set("sea-panel-thread", thread);
      if (big) big.href = bigHref();
      log.innerHTML = "";
      add("assistant", "<span class='muted small'>Neues Gespräch. Der Kontext ist weiterhin die Seite, die du gerade offen hast.</span>");
    });
    const big = document.getElementById("panel-big");
    function bigHref() { return "/chat?thread=" + encodeURIComponent(thread) + "&from=" + encodeURIComponent(location.pathname + location.search); }
    if (big) big.href = bigHref();
    if (memToggle) {
      memToggle.checked = store.get("sea-panel-memory", "1") === "1";
      memToggle.addEventListener("change", () => store.set("sea-panel-memory", memToggle.checked ? "1" : "0"));
    }
    loadHistory();
  }
  document.addEventListener("DOMContentLoaded", seaPanel);
})();
