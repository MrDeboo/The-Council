"use strict";

// Antigravity encodes thinking in the executable model ID. The two direct
// providers take an independent effort flag.
const modelFields = {
  codex: ["codex_model", "codex_effort"],
  antigravity: ["gemini_model"],
  claude: ["direct_model", "direct_effort"],
};
const effortOrder = ["", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"];
let catalogs = {};
let draftSettings;
let catalogRequest = 0;
let loadingModels = false;

function selectedModel(scope, settings, [modelKey, effortKey] = modelFields[scope]) {
  const model = settings[modelKey];
  const choices = catalogs[scope] || [];
  for (const entry of choices) {
    if (effortKey && entry.id === model) return { entry, effort: settings[effortKey] };
    if (!effortKey) {
      const variant = Object.entries(entry.levels).find(([, id]) => id === model);
      if (variant) return { entry, effort: variant[0] };
    }
  }
  const effort = settings[effortKey] || "";
  return {
    entry: { id: model, label: model || "CLI default", levels: { "": model, [effort]: model } },
    effort,
  };
}

function effortLabel(level) {
  return { "": "Default", xhigh: "Extra high" }[level] ?? level[0].toUpperCase() + level.slice(1);
}

function modelSummary(scope, settings) {
  const { entry, effort } = selectedModel(scope, settings);
  return effort ? entry.label + " · " + effortLabel(effort) : entry.label;
}

function modelControls(row, scope, member, fields = modelFields[scope]) {
  const [modelKey, effortKey] = fields;
  let { entry, effort } = selectedModel(scope, draftSettings, fields);
  const choices = [...(catalogs[scope] || [])];
  if (effortKey && entry.id && !choices.some((choice) => choice.id === "")) {
    choices.unshift({ id: "", label: "CLI default", levels: { "": "" } });
  }
  if (!choices.some((choice) => choice.id === entry.id)) choices.push(entry);
  const model = element("select");
  model.id = "model-" + member.id;
  model.setAttribute("aria-label", member.name + " model");
  for (const choice of choices) model.add(new Option(choice.label, choice.id));
  model.add(new Option("Custom model ID…", "@custom"));
  model.value = entry.id;

  const custom = element("input");
  custom.hidden = true;
  custom.placeholder = "Model ID";
  custom.maxLength = 160;
  custom.setAttribute("aria-label", member.name + " custom model ID");
  custom.oninput = () => {
    draftSettings[modelKey] = custom.value.trim();
  };
  const thinking = element("select");
  thinking.id = "thinking-" + member.id;
  thinking.setAttribute("aria-label", member.name + " thinking level");

  function showLevels() {
    const levels = Object.keys(entry.levels);
    const ordered = [
      ...effortOrder.filter((level) => levels.includes(level)),
      ...levels.filter((level) => !effortOrder.includes(level)),
    ];
    if (!levels.includes(effort))
      effort = levels.includes("") ? "" : levels.includes("medium") ? "medium" : ordered[0];
    thinking.replaceChildren(
      ...ordered.map(
        (level) =>
          new Option(
            level === "" && levels.length === 1 ? "Model default" : effortLabel(level),
            level,
          ),
      ),
    );
    thinking.value = effort;
    thinking.disabled = levels.length === 1 || loadingModels || !!snapshot.active;
  }
  function storeChoice() {
    draftSettings[modelKey] = entry.levels[effort];
    if (effortKey) draftSettings[effortKey] = effort;
  }
  model.onchange = () => {
    custom.hidden = model.value !== "@custom";
    custom.required = !custom.hidden;
    if (custom.hidden) {
      entry = choices.find((choice) => choice.id === model.value);
    } else {
      custom.value = "";
      entry = { levels: { "": "" } };
      custom.focus();
    }
    showLevels();
    storeChoice();
  };
  thinking.onchange = () => {
    effort = thinking.value;
    storeChoice();
  };
  const savedEffort = effort;
  showLevels();
  if (!loadingModels && effort !== savedEffort) storeChoice();
  model.disabled = loadingModels || !!snapshot.active;
  const modelCell = element("td");
  const thinkingCell = element("td");
  modelCell.append(model, custom);
  thinkingCell.append(thinking);
  row.append(modelCell, thinkingCell);
}

function drawSummarizer() {
  const scope = draftSettings.summary_provider;
  const row = element("tr");
  const cell = element("th");
  cell.scope = "row";
  const label = element("label", "", "Summarizer");
  label.htmlFor = "summary-provider";
  const provider = element("select");
  provider.id = label.htmlFor;
  for (const [id, name] of Object.entries(names)) provider.add(new Option(name, id));
  provider.value = scope;
  provider.disabled = loadingModels || !!snapshot.active;
  provider.onchange = () => {
    const [model, effort] = modelFields[provider.value];
    draftSettings.summary_provider = provider.value;
    draftSettings.summary_model = draftSettings[model];
    draftSettings.summary_effort = draftSettings[effort] || "";
    drawSummarizer();
    byId("summary-provider").focus();
  };
  cell.append(label, provider);
  row.append(cell);
  const fields = scope === "antigravity" ? ["summary_model"] : ["summary_model", "summary_effort"];
  modelControls(row, scope, { id: "summary", name: "Summarizer" }, fields);
  byId("summary-row").replaceChildren(row);
}

function drawConnections() {
  if (!draftSettings) return;
  for (const member of members()) {
    const status = byId("status-" + member.id);
    if (!status || status.dataset.state === member.status) continue;
    status.dataset.state = member.status;
    if (member.status === "Ready" || member.status === "Checking") {
      status.replaceChildren(
        element("span", member.status === "Ready" ? "status ready" : "status", member.status),
      );
    } else {
      const label = { Missing: "Install", "Sign in": "Sign in", Unverified: "Reconnect" }[
        member.status
      ];
      status.replaceChildren(
        button(label || "Reconnect", "text-button", () => api.login(member.id)),
      );
    }
  }
  byId("refresh").disabled = loadingModels || snapshot.checking;
  byId("save").disabled = loadingModels || !!snapshot.active;
}

function drawModelRows() {
  const rows = members().map((member) => {
    const row = element("tr");
    const identity = element("th", "", member.name);
    identity.scope = "row";
    const status = element("div");
    status.id = "status-" + member.id;
    identity.append(status);
    row.append(identity);
    modelControls(row, member.id, member);
    return row;
  });
  byId("model-rows").replaceChildren(...rows);
  byId("model-rows").dataset.locked = String(!!snapshot.active);
  drawSummarizer();
  byId("rounds").disabled = !!snapshot.active;
  drawConnections();
}

async function loadModels(refresh, focusMember) {
  const request = ++catalogRequest;
  const note = byId("catalog-note");
  loadingModels = true;
  note.textContent = "Reading available models…";
  note.hidden = false;
  drawModelRows();
  try {
    const result = await api.model_options(refresh);
    if (request !== catalogRequest || !dialog.open) return;
    catalogs = result.models;
    note.hidden = !result.unavailable.length;
    if (!note.hidden)
      note.textContent =
        "Couldn’t refresh " +
        result.unavailable.map((key) => names[key]).join(", ") +
        ". Saved choices are available.";
  } catch (error) {
    if (request !== catalogRequest || !dialog.open) return;
    note.textContent = "Couldn’t read the model list. Refresh to retry.";
  } finally {
    if (request === catalogRequest && dialog.open) {
      loadingModels = false;
      drawModelRows();
      draw();
      if (focusMember) byId("model-" + focusMember)?.focus();
    }
  }
}

function openConnections(focusMember = "") {
  if (!snapshot) return;
  draftSettings = { ...snapshot.settings };
  byId("rounds").value = draftSettings.rounds;
  byId("form-error").hidden = true;
  if (!dialog.open) dialog.showModal();
  return loadModels(false, focusMember);
}
