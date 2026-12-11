// deal workspace: sidebar steps, the source inspector, toasts with undo, and small form helpers
(() => {
  const app = window.FINDASH || {};
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const escape = (text) => String(text ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const money = (value) => (value == null ? "" : (value < 0 ? "-$" : "$") + Math.abs(value).toLocaleString("en-US", { maximumFractionDigits: 2 }));

  // ---- steps in the sidebar; the url hash keeps the step across form posts ----
  const tabs = $$('[role="tab"][data-tab]');
  function showTab(name, { focus = false, scroll = true } = {}) {
    const tab = tabs.find((t) => t.dataset.tab === name) || tabs[0];
    if (!tab) return;
    for (const other of tabs) {
      const active = other === tab;
      other.setAttribute("aria-selected", String(active));
      other.tabIndex = active ? 0 : -1;
      document.getElementById(other.dataset.tab).hidden = !active;
    }
    if (focus) tab.focus();
    const url = new URL(location.href);
    url.hash = tab.dataset.tab;
    history.replaceState(null, "", url);
    if (scroll) window.scrollTo({ top: 0 });
  }
  for (const tab of tabs) {
    tab.addEventListener("click", () => showTab(tab.dataset.tab));
    tab.addEventListener("keydown", (event) => {
      const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const index = (tabs.indexOf(tab) + step + tabs.length) % tabs.length;
      showTab(tabs[index].dataset.tab, { focus: true });
    });
  }
  for (const button of $$("[data-go]")) {
    button.addEventListener("click", () => showTab(button.dataset.go));
  }

  // links to an issue open the step that holds it and briefly highlight it
  function goToFlag(id) {
    const row = document.getElementById(`flag-${id}`);
    if (!row) return;
    const panel = row.closest('[role="tabpanel"]');
    if (panel) showTab(panel.id, { scroll: false });
    row.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "center" });
    row.classList.remove("highlight");
    void row.offsetWidth;
    row.classList.add("highlight");
  }
  document.addEventListener("click", (event) => {
    const link = event.target.closest("[data-flag]");
    if (link) {
      event.preventDefault();
      goToFlag(link.dataset.flag);
    }
  });
  for (const link of $$("[data-scroll]")) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      document.querySelector(link.getAttribute("href"))?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }
  if (tabs.length) {
    const hash = location.hash.slice(1);
    if (hash.startsWith("flag-")) goToFlag(hash.slice(5));
    else showTab(tabs.some((t) => t.dataset.tab === hash) ? hash : tabs[0].dataset.tab);
    // the browser also jumps to the panel named in the hash once the page loads; start at the top instead
    window.addEventListener("load", () => { if (!location.hash.startsWith("#flag-")) window.scrollTo(0, 0); });
  }

  // ---- toast with undo, from the notice the server sends after each change ----
  const toast = $("#toast");
  let toastTimer;
  function showToast(text, undo) {
    if (!toast) return;
    $("#toast-text").textContent = text;
    const form = $("#toast-undo");
    form.hidden = true;
    for (const input of $$("input", form)) input.remove();
    toast.classList.toggle("with-undo", Boolean(undo));
    if (undo && typeof undo.url === "string" && undo.url.startsWith("/deals/")) {
      form.action = undo.url;
      for (const [name, value] of Object.entries(undo.fields || {})) {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = name;
        input.value = value ?? "";
        form.append(input);
      }
      form.hidden = false;
    }
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, undo ? 8000 : 4000);
  }
  toast?.addEventListener("mouseenter", () => clearTimeout(toastTimer));
  toast?.addEventListener("mouseleave", () => { toastTimer = setTimeout(() => { toast.hidden = true; }, 3000); });
  {
    const url = new URL(location.href);
    const notice = url.searchParams.get("notice");
    if (notice) {
      let undo = null;
      try { undo = JSON.parse(url.searchParams.get("undo") || "null"); } catch { undo = null; }
      showToast(notice, undo);
      url.searchParams.delete("notice");
      url.searchParams.delete("undo");
      history.replaceState(null, "", url);
    }
  }

  // ---- source inspector ----
  const panel = $("#source-panel");
  const scrim = $("#scrim");
  const body = $("#source-body");
  let opener = null;

  function openPanel(heading, trigger) {
    opener = trigger;
    $("#source-title").textContent = heading;
    body.innerHTML = "";
    panel.hidden = false;
    scrim.hidden = false;
    $("[data-close-panel]", panel).focus();
  }
  function closePanel() {
    if (!panel || panel.hidden) return;
    panel.hidden = true;
    scrim.hidden = true;
    opener?.focus();
  }
  $("[data-close-panel]")?.addEventListener("click", closePanel);
  scrim?.addEventListener("click", closePanel);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closePanel();
    // keep keyboard focus inside the open inspector
    if (event.key === "Tab" && panel && !panel.hidden) {
      const items = $$("button, a[href], [tabindex]:not([tabindex='-1'])", panel).filter((el) => el.offsetParent);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });

  function columnName(index) {
    let name = "";
    for (let n = index; n > 0; n = Math.floor((n - 1) / 26)) name = String.fromCharCode(65 + ((n - 1) % 26)) + name;
    return name;
  }

  async function sheetGrid(fileId, sheet, hits) {
    const response = await fetch(`${app.sheetUrl}?file_id=${fileId}&sheet=${encodeURIComponent(sheet)}`);
    if (!response.ok) throw new Error("FinDash couldn't load this sheet. Reload the page and try again.");
    const data = await response.json();
    const rows = new Map();
    let maxCol = 1;
    let maxRow = 0;
    for (const cell of data.cells) {
      if (!rows.has(cell.row)) rows.set(cell.row, new Map());
      rows.get(cell.row).set(cell.col, cell);
      maxCol = Math.max(maxCol, cell.col);
      maxRow = Math.max(maxRow, cell.row);
    }
    const hitRows = new Set(Array.from(hits).map((ref) => Number(ref.replace(/^[A-Z]+/, ""))));
    let html = '<div class="sheet-wrap"><table class="sheet-grid"><thead><tr><th></th>';
    for (let c = 1; c <= maxCol; c += 1) html += `<th>${columnName(c)}</th>`;
    html += "</tr></thead><tbody>";
    for (let r = 1; r <= maxRow; r += 1) {
      const cells = rows.get(r) || new Map();
      html += `<tr class="${hitRows.has(r) ? "hit-row" : ""}"><th>${r}</th>`;
      for (let c = 1; c <= maxCol; c += 1) {
        const ref = `${columnName(c)}${r}`;
        const cell = cells.get(c);
        const raw = cell ? cell.value : "";
        const shown = raw !== "" && Number.isFinite(Number(raw)) ? Number(raw).toLocaleString("en-US") : raw;
        html += `<td class="${hits.has(ref) ? "hit" : ""}" title="${ref}">${escape(shown)}</td>`;
      }
      html += "</tr>";
    }
    return `${html}</tbody></table></div>`;
  }

  // mark the quote in the page text even when the pdf broke it across lines
  function highlight(text, quote) {
    if (!quote) return escape(text);
    const words = quote.split(/\s+/).filter(Boolean).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    const match = new RegExp(words.join("\\s+"), "i").exec(text);
    if (!match) return escape(text);
    return escape(text.slice(0, match.index)) + `<mark>${escape(match[0])}</mark>` + escape(text.slice(match.index + match[0].length));
  }

  async function showSources(ids, refs, heading, trigger) {
    openPanel(heading || "Source", trigger);
    const cells = ids.map((id) => app.cells[id]).filter(Boolean);
    const blanks = refs.filter((ref) => ref.type === "blank");
    const pages = refs.filter((ref) => ref.type === "page");
    if (!cells.length && !blanks.length && !pages.length) {
      body.innerHTML = '<p class="empty">This item has no source cells.</p>';
      return;
    }
    let html = "";
    if (cells.length) {
      const total = cells.reduce((sum, cell) => sum + (cell.value || 0), 0);
      let summary = "From 1 cell";
      if (cells.length > 1) {
        summary = trigger.hasAttribute("data-source-references")
          ? `From ${cells.length} cells` : `Adds up ${cells.length} cells to ${money(total)}`;
      }
      html += `<p class="source-sum">${summary}</p><ul class="source-list">`;
      for (const cell of cells) {
        html += `<li><span class="ref">${escape(cell.sheet)}, cell ${escape(cell.cell)}</span><span>${escape(cell.label)}, ${escape(cell.period)}: <span class="val">${money(cell.value)}</span></span><span class="source-sum">${escape(cell.file)}</span></li>`;
      }
      html += "</ul>";
    }
    for (const blank of blanks) {
      html += `<ul class="source-list"><li><span class="ref">${escape(blank.sheet)}, cell ${escape(blank.cell_ref)} is empty</span><span>${escape(blank.label)}, ${escape(blank.period)}</span></li></ul>`;
    }
    body.innerHTML = html;

    const first = cells[0] || blanks[0];
    if (first) {
      const fileId = first.file_id;
      const sheet = first.sheet;
      const hits = new Set([
        ...cells.filter((c) => c.file_id === fileId && c.sheet === sheet).map((c) => c.cell),
        ...blanks.filter((b) => b.file_id === fileId && b.sheet === sheet).map((b) => b.cell_ref),
      ]);
      body.insertAdjacentHTML("beforeend", `<h3>The original sheet: ${escape(sheet)}</h3><div id="grid-slot"><p class="source-sum">Loading the sheet</p></div>`);
      try {
        $("#grid-slot").innerHTML = await sheetGrid(fileId, sheet, hits);
        $("#grid-slot td.hit")?.scrollIntoView({ block: "center", inline: "center" });
      } catch (error) {
        $("#grid-slot").innerHTML = `<p class="callout danger">${escape(error.message)}</p>`;
      }
    }
    for (const page of pages) {
      body.insertAdjacentHTML("beforeend", `<h3>Pitch deck, page ${page.page}</h3><div class="page-slot"><p class="source-sum">Loading the page</p></div>`);
      const slot = $$(".page-slot", body).at(-1);
      try {
        const response = await fetch(`${app.pageUrl}?file_id=${page.file_id}&page=${page.page}`);
        if (!response.ok) throw new Error("FinDash couldn't load this page. Reload the page and try again.");
        const data = await response.json();
        slot.innerHTML = `<p class="source-sum">${escape(data.file)}</p><div class="page-text">${highlight(data.text, page.quote)}</div>`;
        slot.querySelector("mark")?.scrollIntoView({ block: "center" });
      } catch (error) {
        slot.innerHTML = `<p class="callout danger">${escape(error.message)}</p>`;
      }
    }
  }

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-cells], [data-refs]");
    if (!trigger || !panel) return;
    let ids = trigger.dataset.cells ? JSON.parse(trigger.dataset.cells) : [];
    const refs = trigger.dataset.refs ? JSON.parse(trigger.dataset.refs) : [];
    ids = ids.concat(refs.filter((r) => r.type === "cell").map((r) => r.id));
    showSources(ids, refs, trigger.dataset.title || "Source", trigger);
  });

  // ---- forms ----
  const insightsForm = $("#insights-form");
  if (insightsForm) {
    const question = $("#insights-question");
    const result = $("#insights-answer");
    const status = $("#insights-status");
    const error = $("#insights-error");
    const submit = $("[type=submit]", insightsForm);
    const examples = $$("[data-insights-example]", insightsForm);
    for (const example of examples) {
      example.addEventListener("click", () => {
        question.value = example.dataset.insightsExample;
        question.focus();
      });
    }
    insightsForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!submit || submit.disabled) return;
      submit.disabled = true;
      question.readOnly = true;
      for (const example of examples) example.disabled = true;
      const label = submit.textContent;
      submit.textContent = "Wait for OpenAI…";
      status.textContent = "FinDash sent your question.";
      error.hidden = true;
      result.replaceChildren();
      result.setAttribute("aria-busy", "true");
      try {
        const response = await fetch(insightsForm.action, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ question: question.value }),
        });
        if (!response.ok) {
          const data = response.headers.get("content-type")?.includes("application/json") ? await response.json() : {};
          error.textContent = data.error || "FinDash could not load the answer. Try again.";
          error.hidden = false;
          return;
        }
        result.innerHTML = await response.text();
        status.textContent = "Your answer is ready.";
      } catch {
        error.textContent = "FinDash could not load the answer. Try again.";
        error.hidden = false;
      } finally {
        if (!error.hidden) status.textContent = "";
        result.removeAttribute("aria-busy");
        submit.textContent = label;
        submit.disabled = false;
        question.readOnly = false;
        for (const example of examples) example.disabled = false;
      }
    });
  }

  const hud = $("#hud");
  for (const select of $$("select[data-autosubmit]")) {
    select.addEventListener("change", () => select.form.requestSubmit());
  }
  for (const form of $$("form")) {
    if (form === insightsForm) continue;
    form.addEventListener("submit", (event) => {
      // keep the clicked button's name and value, which a disabled button would drop
      const submitter = event.submitter;
      if (submitter?.name) {
        const copy = document.createElement("input");
        copy.type = "hidden";
        copy.name = submitter.name;
        copy.value = submitter.value;
        form.append(copy);
      }
      setTimeout(() => { for (const button of $$("button", form)) button.disabled = true; }, 0);
      if (form.dataset.busy && hud) {
        $("#hud-text").textContent = form.dataset.busy;
        hud.hidden = false;
      }
    });
  }
  // the page can come back from the browser cache after Back; hide the busy indicator then
  window.addEventListener("pageshow", () => { if (hud) hud.hidden = true; });

  // drop zones show the chosen file and accept dragged files
  for (const zone of $$("[data-drop]")) {
    const input = $("input[type=file]", zone);
    const name = $("[data-file-name]", zone);
    const hint = $("[data-file-hint]", zone);
    const original = [name.textContent, hint.textContent];
    const update = () => {
      const file = input.files[0];
      zone.classList.toggle("has-file", Boolean(file));
      name.textContent = file ? file.name : original[0];
      hint.textContent = file ? `${(file.size / 1024).toFixed(0)} KB. Click to choose a different file.` : original[1];
    };
    input.addEventListener("change", update);
    zone.addEventListener("dragover", (event) => { event.preventDefault(); zone.classList.add("dragging"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("dragging"));
    zone.addEventListener("drop", (event) => {
      event.preventDefault();
      zone.classList.remove("dragging");
      if (event.dataTransfer.files.length) {
        input.files = event.dataTransfer.files;
        update();
      }
    });
  }

  // questions edit in place: Save appears once the text changes; Command or Control + Return saves
  for (const area of $$("textarea[data-autosize]")) {
    const fit = () => { area.style.height = "auto"; area.style.height = `${area.scrollHeight + 2}px`; };
    const save = $("[data-save]", area.form);
    const original = area.value;
    fit();
    area.addEventListener("input", () => { fit(); save.hidden = area.value.trim() === original.trim(); });
    area.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !save.hidden) area.form.requestSubmit(save);
    });
  }

  for (const button of $$("[data-copy]")) {
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText($(button.dataset.copy).value);
        showToast("Questions copied to the clipboard.");
      } catch {
        showToast("Couldn't copy. Select the questions and copy them by hand.");
      }
    });
  }
})();
