"use strict";

const byId = (id) => document.getElementById(id);
const names = { codex: "Codex", antigravity: "Antigravity", claude: "Claude Code" };
const promptBox = byId("prompt");
const dialog = byId("settings");
const drafts = new Map();

const markdown = window.markdownit({ html: false, linkify: false }).disable("image");
markdown.renderer.rules.link_open = () => "<span>";
markdown.renderer.rules.link_close = () => "</span>";

let api;
let snapshot;
let chatId = "";
let revision = -1;
let readNumber = 0;
let switching = false;
let submitting = false;
let noticeTimer;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function notify(message) {
  const target = dialog.open ? byId("form-error") : byId("toast");
  target.textContent = message;
  target.hidden = false;
  if (dialog.open) return;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => {
    target.hidden = true;
  }, 6000);
}

async function handle(action) {
  try {
    await action();
  } catch (error) {
    notify(String(error.message || error).split("\n")[0]);
  }
}

function button(label, className, action) {
  const control = element("button", className, label);
  control.type = "button";
  control.onclick = () => handle(action);
  return control;
}

function memberName(id, route) {
  return id === "claude" && route === "antigravity" ? "Claude via Antigravity" : names[id];
}

function members() {
  return Object.entries(names).map(([id, name]) => ({ id, name, status: snapshot.status[id] }));
}

function needsConnection() {
  return members().some((member) => ["Sign in", "Missing", "Checking"].includes(member.status));
}

function percentLabel(value) {
  if (value > 0 && value < 1) return "<1%";
  if (value > 99 && value < 100) return ">99%";
  return Math.round(value) + "%";
}

function drawUsage(meter, member) {
  const connected = member.status === "Ready";
  const windows = connected ? snapshot.usage[member.id] : [];
  const percent = windows.length ? Math.min(...windows.map((item) => item.remaining)) : null;
  meter.dataset.connection = connected
    ? "connected"
    : ["Missing", "Sign in"].includes(member.status)
      ? "offline"
      : "unknown";
  meter.classList.toggle("measured", percent !== null);
  meter.style.setProperty("--remaining", (percent ?? 0) + "%");
  const lines = [member.name + " · " + (connected ? "Connected" : member.status)];
  if (connected && !windows.length) lines.push("Remaining usage unavailable");
  for (const item of windows) {
    let line = item.label + " · " + percentLabel(item.remaining) + " remaining";
    if (item.reset) {
      const reset = new Date(typeof item.reset === "number" ? 1000 * item.reset : item.reset);
      if (Number.isFinite(+reset))
        line +=
          " · resets " +
          reset.toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" });
    }
    lines.push(line);
  }
  if (snapshot.checked_at)
    lines.push(
      "Checked " +
        new Date(snapshot.checked_at * 1000).toLocaleTimeString([], {
          hour: "numeric",
          minute: "2-digit",
        }),
    );
  meter.parentElement.title = lines.join("\n");
  meter.parentElement.setAttribute("aria-description", lines.join(". "));
  return percent !== null ? percentLabel(percent) : member.status;
}

function drawMembers(roster, turn) {
  const list = byId("recipients");
  for (const [index, member] of roster.entries()) {
    let row = list.children[index];
    if (!row) {
      row = element("li", "member-row");
      const pick = button("", "member-picker", () => openConnections(member.id));
      const meter = element("span", "usage-meter");
      meter.setAttribute("aria-hidden", "true");
      pick.append(meter, element("span", "member-name"), element("small", "member-model"));
      row.append(pick, element("span", "member-state"));
      list.append(row);
    }
    const state = turn?.seats[member.id] ?? member.status;
    const pick = row.firstChild;
    const quota = drawUsage(pick.firstChild, member);
    pick.children[1].textContent = member.name;
    pick.lastChild.textContent = modelSummary(member.id, snapshot.settings);
    pick.setAttribute("aria-label", "Configure " + member.name);
    row.lastChild.textContent = turn ? state : quota;
    row.lastChild.title = pick.title;
    row.dataset.state = state;
  }
}

function drawHistory() {
  const history = byId("history");
  const chats = snapshot.chats;
  if (!chats.length) {
    if (!history.firstChild) history.append(element("p", "history-empty", "No discussions yet"));
    return;
  }
  for (const [index, chat] of chats.entries()) {
    let item = history.children[index];
    if (item?.dataset.id !== chat.id) {
      const link = button(chat.title, "chat-link", () => switchChat(chat.id));
      link.dataset.id = chat.id;
      link.title = chat.title;
      if (item) item.replaceWith(link);
      else history.append(link);
      item = link;
    }
    if (chat.id === chatId) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  while (history.children.length > chats.length) history.lastChild.remove();
}

function byline(author, detail = "") {
  const row = element("div", "byline");
  row.append(element("strong", "", author));
  if (detail) row.append(element("span", "meta", detail));
  return row;
}

function fileReview(turnId, file, index) {
  const review = element("details", "file-review");
  const diff = element("pre", "diff");
  review.ontoggle = () => {
    if (!review.open || diff.hasChildNodes()) return;
    const lines = document.createDocumentFragment();
    let inHunk = false;
    for (const line of (file.diff || "(Empty file)").split(/(?<=\n)/)) {
      const range = line.startsWith("@@");
      if (range) inHunk = true;
      let style = "";
      if (range || !inHunk) style = "diff-range";
      else if (line.startsWith("+")) style = "diff-added";
      else if (line.startsWith("-")) style = "diff-removed";
      lines.append(element("span", style, line));
    }
    diff.append(lines);
  };
  review.append(
    element("summary", "", file.path + (file.applied ? " · Applied" : " · Review change")),
    diff,
  );
  if (!file.applied) {
    review.append(
      button("Apply this file", "secondary", async () => {
        await api.apply_file(turnId, index);
        await sync();
      }),
    );
  }
  return review;
}

function finalResponse(turn) {
  const response = element("section", "response");
  const writer = Object.keys(turn.seats).find((id) => turn.seats[id] === "Summarized");
  const detail =
    turn.phase === "Agreed"
      ? "3 of 3 approved · Round " + turn.round
      : "3 replies · Summarized by " + memberName(writer, turn.route);
  response.append(byline("Council", detail));
  const body = element("div", "md");
  body.innerHTML = markdown.render(turn.answer);
  response.append(body);
  turn.files.forEach((file, index) => response.append(fileReview(turn.id, file, index)));
  response.append(
    button("Copy answer", "text-button", async () => {
      await api.copy_text(turn.answer);
      notify("Answer copied");
    }),
  );
  return response;
}

function discussionStatus(turn) {
  const response = element("section", "response");
  response.append(byline(turn.phase, turn.round ? "Round " + turn.round : ""));
  if (turn.phase === "Voting" || turn.phase === "Proposing") {
    const voting = turn.phase === "Voting";
    const completed = Object.values(turn.seats).filter(
      (state) => state === (voting ? "Approved" : "Proposed"),
    ).length;
    const text = completed + (voting ? " of 3 approved" : " of 3 proposals received");
    const line = element("div", "turn-progress");
    const progress = element("progress");
    progress.max = 3;
    progress.value = completed;
    progress.setAttribute("aria-label", text);
    line.append(progress, element("span", "meta", text));
    response.append(line);
  } else if (turn.phase === "Drafting" || turn.phase === "Synthesizing") {
    const synthesis = turn.phase === "Synthesizing";
    const editor = Object.keys(turn.seats).find(
      (id) => turn.seats[id] === (synthesis ? "Summarizing" : "Drafting"),
    );
    if (editor)
      response.append(
        element(
          "p",
          "notice",
          memberName(editor, turn.route) +
            (synthesis ? " is combining the three replies." : " is drafting the shared answer."),
        ),
      );
  } else if (turn.phase !== "Starting") {
    const ballots = element("dl", "ballots");
    for (const id of Object.keys(names)) {
      ballots.append(
        element("dt", "", memberName(id, turn.route)),
        element("dd", "", turn.seats[id]),
      );
    }
    response.append(ballots);
  }
  if (turn.message) {
    response.append(
      element("p", "notice", turn.message),
      button("Edit prompt", "text-button", () => {
        promptBox.value = turn.prompt;
        updateInput();
        promptBox.focus();
        if (turn.attached.length) notify("Reattach any files you want to include.");
      }),
    );
  }
  return response;
}

function renderTurn(turn) {
  const article = element("article", "turn");
  article.append(byline("You"), element("p", "request", turn.prompt));
  if (turn.attached.length) article.append(element("p", "file-list", turn.attached.join(" · ")));
  article.append(
    ["Agreed", "Synthesized"].includes(turn.phase) ? finalResponse(turn) : discussionStatus(turn),
  );
  return article;
}

function drawThread() {
  const thread = byId("thread");
  const scroll = byId("scroll");
  const follow = scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 90;
  if (thread.dataset.chat !== chatId) {
    thread.replaceChildren();
    thread.dataset.chat = chatId;
  }
  let changed = false;
  for (const [index, turn] of snapshot.turns.entries()) {
    // Final answer text is immutable. File application flags can still change.
    const state = JSON.stringify([
      turn.phase,
      turn.round,
      turn.seats,
      turn.files.map((file) => file.applied),
    ]);
    const previous = thread.children[index];
    if (previous?.dataset.id === turn.id && previous.dataset.state === state) continue;
    const article = renderTurn(turn);
    article.dataset.id = turn.id;
    article.dataset.state = state;
    if (previous) previous.replaceWith(article);
    else thread.append(article);
    changed = true;
  }
  if (changed && follow)
    requestAnimationFrame(() => {
      scroll.scrollTop = scroll.scrollHeight;
    });
}

function drawSend() {
  const control = byId("send");
  if (!snapshot) return;
  const running =
    snapshot.active?.chat === chatId
      ? snapshot.turns.find((turn) => turn.id === snapshot.active.turn)
      : null;
  const goal = /^\s*\/goal(?:\s|$)/i.test(running?.prompt ?? promptBox.value);
  const rounds = snapshot.settings.rounds;
  byId("composer-note").textContent = goal
    ? "Unanimous vote · " + rounds + (rounds === 1 ? " voting round max" : " voting rounds max")
    : names[snapshot.settings.summary_provider] + " summarizes · /goal for unanimous voting";
  const active = snapshot.active;
  const setup = needsConnection();
  control.disabled = submitting || (!active && !setup && !promptBox.value.trim());
  if (active) control.textContent = active.chat === chatId ? "Stop" : "View discussion";
  else if (setup) control.textContent = "Check connections";
  else control.textContent = "Send";
}

function draw() {
  const empty = snapshot.turns.length === 0;
  const chat = snapshot.chats.find((item) => item.id === chatId);
  byId("workspace").classList.toggle("empty", empty);
  byId("introduction").hidden = !empty;
  byId("scroll").hidden = empty;
  byId("chat-title").textContent = chat?.title || "New discussion";

  const roster = members();
  const activeTurn =
    snapshot.active?.chat === chatId
      ? snapshot.turns.find((turn) => turn.id === snapshot.active.turn)
      : null;
  drawMembers(roster, activeTurn);
  const connected = roster.filter((member) => member.status === "Ready").length;
  const count = byId("connection-count");
  count.textContent = snapshot.checking ? "Checking…" : connected + " of 3 ready";
  count.classList.toggle("ready", connected === 3);

  const project = snapshot.project;
  byId("project-name").textContent = project
    ? project.split(/[\\/]/).filter(Boolean).pop() || project
    : "Open folder";
  byId("project").title = project || "Choose a project folder";

  const attachments = snapshot.attached.map((name, index) => {
    const remove = button(name + " ×", "attachment", () => api.remove_attachment(index));
    remove.setAttribute("aria-label", "Remove " + name);
    return remove;
  });
  byId("attachments").replaceChildren(...attachments);
  for (const id of ["attach", "project", "save"]) byId(id).disabled = Boolean(snapshot.active);
  drawHistory();
  drawThread();
  drawSend();
  if (dialog.open) {
    if (byId("model-rows").dataset.locked !== String(!!snapshot.active)) drawModelRows();
    else drawConnections();
  }
}

async function sync(force = false) {
  if (switching) return;
  const request = ++readNumber;
  const selected = chatId;
  const next = await api.state(selected, force ? -1 : revision);
  if (!next || request !== readNumber || selected !== chatId || switching) return;
  snapshot = next;
  if (next.models) catalogs = next.models;
  revision = next.rev;
  draw();
}

async function switchChat(id) {
  if (switching || submitting) return;
  switching = true;
  drafts.set(chatId, promptBox.value);
  try {
    await api.select_chat(id);
    chatId = id;
    revision = -1;
    promptBox.value = drafts.get(id) || "";
  } finally {
    switching = false;
  }
  await sync(true);
  updateInput();
  byId("scroll").scrollTop = byId("scroll").scrollHeight;
  promptBox.focus();
}

async function send() {
  if (!snapshot || switching || submitting) return;
  if (snapshot.active) {
    if (snapshot.active.chat === chatId) await api.stop();
    else await switchChat(snapshot.active.chat);
    return;
  }
  if (needsConnection()) {
    openConnections();
    return;
  }
  const prompt = promptBox.value.trim();
  if (!prompt) return;
  submitting = true;
  drawSend();
  try {
    const id = await api.submit(chatId, prompt);
    drafts.delete(chatId);
    chatId = id;
    revision = -1;
    promptBox.value = "";
    await sync(true);
    updateInput();
    byId("scroll").scrollTop = byId("scroll").scrollHeight;
  } finally {
    submitting = false;
    drawSend();
  }
}

function updateInput() {
  promptBox.style.height = "auto";
  if (promptBox.value) promptBox.style.height = Math.min(170, promptBox.scrollHeight) + "px";
  drawSend();
}

promptBox.addEventListener("input", updateInput);
promptBox.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    if (!snapshot?.active) handle(send);
  }
});
document.addEventListener("keydown", (event) => {
  if (api && event.ctrlKey && event.key.toLowerCase() === "n" && !dialog.open) {
    event.preventDefault();
    handle(() => switchChat(""));
  }
});
byId("composer").onsubmit = (event) => {
  event.preventDefault();
  handle(send);
};
byId("new").onclick = () => handle(() => switchChat(""));
byId("connections").onclick = () => handle(() => openConnections());
byId("close").onclick = () => dialog.close();
byId("refresh").onclick = () => handle(() => Promise.all([api.refresh(), loadModels(true)]));
byId("project").onclick = () => handle(() => api.choose_project());
byId("attach").onclick = () => handle(() => api.attach());
byId("settings-form").onsubmit = (event) => {
  event.preventDefault();
  handle(async () => {
    await api.configure({ ...draftSettings, rounds: Number(byId("rounds").value) });
    await sync(true);
    dialog.close();
  });
};

async function boot() {
  if (api || !window.pywebview?.api) return;
  api = window.pywebview.api;
  await sync(true);
  promptBox.focus();
  let seen = revision;
  while (true) {
    seen = await api.wait_for_change(seen);
    if (seen === null) return;
    await sync();
  }
}

window.addEventListener("pywebviewready", () => handle(boot));
handle(boot);
