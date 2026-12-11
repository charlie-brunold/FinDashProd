const uploadForm = document.querySelector("#upload-form");
const fileInput = document.querySelector("#workbooks");
const workspace = {
  files: [],
  settings: {},
  context: "",
};
let busy = false;

document.documentElement.classList.add("has-js");

function setStatus(element, message, isError = false) {
  if (!element) return;
  element.textContent = message;
  element.classList.toggle("error", isError);
  element.hidden = !message;
}

// keep the uploaded files in the browser and send them with each action
async function post(action, files, fields) {
  const body = new FormData();
  body.append("action", action);
  for (const file of files) body.append("workbook", file);
  for (const [name, value] of Object.entries(fields)) body.append(name, value);

  const response = await fetch(uploadForm.getAttribute("action"), { method: "POST", body });
  if (!response.ok) {
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    const message = page.querySelector("#review-status")?.textContent.trim();
    throw new Error(message || "FinDash could not complete this request. Try again.");
  }
  return response;
}

async function request(action, files, fields) {
  const response = await post(action, files, fields);
  return new DOMParser().parseFromString(await response.text(), "text/html");
}

// prevent another action from replacing the workspace while a request is pending
async function perform(status, pending, operation) {
  if (busy) return;
  busy = true;
  document.querySelector("main").setAttribute("aria-busy", "true");
  setStatus(status, pending);

  try {
    await operation();
    setStatus(status, "");
  } catch (error) {
    setStatus(status, error.message || "FinDash could not complete this request.", true);
  } finally {
    busy = false;
    document.querySelector("main").removeAttribute("aria-busy");
  }
}

function selectTab(tab, focus = false) {
  if (!tab) return;
  for (const button of tab.closest(".tabs").querySelectorAll('[role="tab"]')) {
    const active = button === tab;
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
    document.getElementById(button.getAttribute("aria-controls")).hidden = !active;
  }
  if (focus) tab.focus();
}

async function runReview(files, settings, updateSettings = false) {
  if (!files.length || busy) return;
  const status = document.querySelector(updateSettings ? "#settings-status" : "#review-status");
  const pending = updateSettings
    ? "Applying review settings…"
    : (files.length === 1 ? `Reviewing ${files[0].name}…` : `Reviewing ${files.length} files…`);

  await perform(status, pending, async () => {
    const page = await request("audit", files, settings);
    const results = page.querySelector("#results");
    if (!results?.querySelector(".review-heading")) {
      throw new Error("FinDash could not display the review. Try again.");
    }

    // keep the conversation when settings change for the same uploaded files
    const selected = updateSettings
      ? document.querySelector('[role="tab"][aria-selected="true"]')?.id
      : "findings-tab";
    const thread = updateSettings ? document.querySelector("#chat-thread") : null;
    const settingsOpen = updateSettings && document.querySelector("#review-settings").open;
    if (thread?.children.length) {
      results.querySelector("#chat-thread").replaceWith(thread);
      results.querySelector("#chat-welcome").hidden = true;
    }

    document.querySelector("#results").replaceWith(results);
    document.body.classList.add("has-review");
    workspace.files = files;
    workspace.settings = settings;
    workspace.context = "";
    selectTab(document.getElementById(selected));
    if (updateSettings) {
      document.querySelector("#review-settings").open = settingsOpen;
      setStatus(document.querySelector("#settings-status"), "Review settings applied.");
    } else {
      document.querySelector("#findings-tab").focus({ preventScroll: true });
      window.scrollTo({ top: 0 });
    }
  });
}

fileInput.addEventListener("change", () => {
  const files = Array.from(fileInput.files);
  fileInput.value = "";
  void runReview(files, {});
});

function isFileDrag(event) {
  return Array.from(event.dataTransfer?.types || []).includes("Files");
}

// accept a new set of files from the drop area or the open workspace
document.addEventListener("dragover", (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = busy ? "none" : "copy";
  document.body.classList.toggle("drop-active", !busy);
});

document.addEventListener("dragleave", (event) => {
  if (!event.relatedTarget) document.body.classList.remove("drop-active");
});

document.addEventListener("drop", (event) => {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  document.body.classList.remove("drop-active");
  void runReview(Array.from(event.dataTransfer.files), {});
});

async function ask(form) {
  const input = form.querySelector("#question");
  const question = input.value.trim();
  if (!question || busy || !workspace.files.length) return;

  const status = document.querySelector("#chat-status");
  await perform(status, "Checking your files…", async () => {
    const page = await request("ask", workspace.files, {
      ...workspace.settings,
      question,
      previous_scope: workspace.context,
      use_model: new FormData(form).get("use_model") || "",
    });

    const turn = page.querySelector(".turn");
    if (!turn) throw new Error("FinDash could not display an answer. Try again.");
    document.querySelector("#chat-welcome").hidden = true;
    document.querySelector("#chat-thread").append(turn);
    if (turn.dataset.scope) workspace.context = turn.dataset.scope;
    if (input.value.trim() === question) input.value = "";
    turn.scrollIntoView({ block: "nearest" });
  });
}

async function makeDraft(button) {
  const status = document.querySelector("#draft-status");
  const viaModel = button.dataset.draft === "draft_openai";
  await perform(status, viaModel ? "Waiting for OpenAI…" : "Preparing the draft…", async () => {
    const page = await request(button.dataset.draft, workspace.files, workspace.settings);
    const draft = page.querySelector("#draft-result");
    if (!draft) throw new Error("FinDash could not display the draft. Try again.");
    document.querySelector("#draft-output").replaceChildren(draft);
  });
}

// export the text from the editor so changes are included
async function exportDraft(action) {
  const field = document.querySelector("#client-draft");
  const status = document.querySelector("#export-status");
  if (action === "copy") {
    try {
      await navigator.clipboard.writeText(field.value);
      status.textContent = "Draft copied.";
    } catch {
      field.select();
      status.textContent = "Copy the selected text from the editor.";
    }
    return;
  }

  saveFile(new Blob([field.value], { type: "text/plain;charset=utf-8" }), "findash-client-request.txt");
  status.textContent = "Draft downloaded.";
}

function saveFile(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function exportReview(button) {
  const action = button.dataset.download;
  const figures = action === "export_figures";
  const status = document.querySelector(figures ? "#figures-status" : "#findings-status");
  await perform(status, "Preparing CSV…", async () => {
    const response = await post(action, workspace.files, workspace.settings);
    saveFile(await response.blob(), figures ? "findash-standardized-figures.csv" : "findash-findings.csv");
  });
}

function filterFindings(group) {
  selectTab(document.querySelector("#findings-tab"));
  for (const button of document.querySelectorAll("[data-filter]")) {
    button.setAttribute("aria-pressed", String(button.dataset.filter === group));
  }
  let visible = false;
  for (const section of document.querySelectorAll("[data-finding-group]")) {
    section.hidden = group !== "all" && section.dataset.findingGroup !== group;
    visible ||= !section.hidden;
  }
  document.querySelector("#empty-findings").hidden = visible;
}

function selectFigure(period) {
  const control = document.querySelector("#figure-period");
  if (!Array.from(control.options).some((option) => option.value === period)) return false;
  control.value = period;
  for (const rows of document.querySelectorAll("[data-period]")) {
    rows.hidden = rows.dataset.period !== period;
  }
  return true;
}

function showFigures(period, cite, openRows = false) {
  if (!selectFigure(period)) return;
  selectTab(document.querySelector("#figures-tab"));
  const details = document.querySelector("#original-rows");
  for (const row of details.querySelectorAll(".source-highlight")) {
    row.classList.remove("source-highlight");
  }
  if (openRows) details.open = true;
  const source = cite && Array.from(details.querySelectorAll("tbody:not([hidden]) [data-cite]"))
    .find((row) => row.dataset.cite === cite);
  if (source) {
    source.classList.add("source-highlight");
    source.focus();
  } else if (openRows) {
    details.querySelector("summary").focus();
  }
}

function showQuarter(button) {
  const { quarter, quarterState } = button.dataset;
  if (quarterState === "reported") {
    showFigures(quarter);
    return;
  }
  filterFindings(quarterState);
  const section = Array.from(document.querySelectorAll("[data-finding-group]"))
    .find((group) => group.dataset.findingGroup === quarterState);
  const issue = Array.from(section?.querySelectorAll("[data-finding-period]") || [])
    .find((row) => row.dataset.findingPeriod === quarter);
  if (issue) {
    issue.open = true;
    issue.querySelector("summary").focus();
  }
}

document.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  if (button.hasAttribute("data-choose-files") && !busy) {
    fileInput.click();
  } else if (button.getAttribute("role") === "tab") {
    selectTab(button);
  } else if (button.hasAttribute("data-settings")) {
    const settings = document.querySelector("#review-settings");
    settings.open = !settings.open;
    if (settings.open) settings.querySelector("input").focus();
  } else if (button.dataset.filter || button.dataset.group) {
    filterFindings(button.dataset.filter || button.dataset.group);
  } else if (button.dataset.quarter) {
    showQuarter(button);
  } else if (button.dataset.figurePeriod) {
    showFigures(button.dataset.figurePeriod, button.dataset.sourceCite, true);
  } else if (button.hasAttribute("data-question") && !busy) {
    selectTab(document.querySelector("#ask-tab"));
    const form = document.querySelector("#chat-form");
    form.elements.question.value = button.dataset.question;
    form.elements.question.focus();
  } else if (button.hasAttribute("data-draft") && workspace.files.length) {
    void makeDraft(button);
  } else if (button.hasAttribute("data-download") && workspace.files.length) {
    void exportReview(button);
  } else if (button.hasAttribute("data-export")) {
    void exportDraft(button.dataset.export);
  }
});

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.id === "chat-form") {
    event.preventDefault();
    void ask(form);
  } else if (form.id === "settings-form") {
    event.preventDefault();
    void runReview(workspace.files, Object.fromEntries(new FormData(form)), true);
  }
});

document.addEventListener("change", (event) => {
  if (event.target.id !== "figure-period") return;
  selectFigure(event.target.value);
});

document.addEventListener("keydown", (event) => {
  const target = event.target;
  if (target.id === "question" && event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    target.form.requestSubmit();
    return;
  }

  // let the arrow keys and end keys move between the review tabs
  if (target.getAttribute("role") !== "tab") return;
  const tabs = Array.from(target.closest(".tabs").querySelectorAll('[role="tab"]'));
  const index = tabs.indexOf(target);
  const positions = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1 };
  if (!Object.hasOwn(positions, event.key)) return;
  event.preventDefault();
  selectTab(tabs[(positions[event.key] + tabs.length) % tabs.length], true);
});
