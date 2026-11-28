"use strict";

const $ = (id) => document.getElementById(id);
const state = {
  session: null, calls: [], recs: [], call: null, selection: null, view: "calls",
  queue: false, groups: new Set(), recDetails: new Set(), track: new Set(), generation: 0, load: 0,
  poll: null, noteOpen: false, checklistOpen: false, followupsOpen: false, backTo: null,
};
const audio = $("audio");
const turns = new Map();
let timing = createTiming();
let raf = 0;
let toastTimer = 0;

const DIRECTIONS = {incoming: "Входящий", outgoing: "Исходящий"};
const GOALS = {
  connection: "Новое подключение", website: "Заявка с сайта",
  renewal: "Тариф после акции", other: "Другой сценарий",
};
const ROLES = {operator: "Оператор", client: "Клиент", unknown: "Роль неизвестна"};
const CRITERIA = {
  met: "Выполнено", missed: "Пропуск", not_applicable: "Неприменимо",
  insufficient_data: "Мало данных",
};
const RESULTS = {
  applied: "Выполнено", missed: "Возможность упущена", not_applicable: "Возможности не было",
  insufficient_data: "Недостаточно данных",
};
const REVIEW_STATES = {
  pending: "К проверке", confirmed: "Подтверждено", edited: "Уточнено", rejected: "Снято",
};
const JOB_STATES = {
  new: "Ожидает обработки", transcribed: "Текст готов", transcribing: "Распознаём запись",
  analyzing: "Анализируем разговор", error: "Ошибка обработки",
};
const CHANNELS = {
  right: "Правый в стерео", left: "Левый в стерео", unknown: "Роли неизвестны",
  operator: "Вся запись — оператор", client: "Вся запись — клиент",
};
const TIMEZONE = "Europe/Moscow";
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", timeZone: TIMEZONE,
});

function node(tag, attributes = {}, ...children) {
  const element = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === false || value == null) continue;
    if (key.startsWith("on")) element.addEventListener(key.slice(2), value);
    else element.setAttribute(key, value === true ? "" : value);
  }
  element.append(...children.flat().filter((child) => child != null));
  return element;
}

function button(label, className, handler, attrs = {}) {
  return node("button", {type: "button", class: className, onclick: handler, ...attrs}, label);
}

function select(options, selected, attributes = {}) {
  const input = node("select", attributes,
    Object.entries(options).map(([value, label]) => node("option", {value}, label)));
  input.value = selected;
  return input;
}

function field(label, input) {
  input.setAttribute("aria-label", label);
  return node("label", {}, label, input);
}

function editText(name, value = "", rows = 2, required = false) {
  const box = node("textarea", {name, rows, maxlength: 1500, required});
  box.value = value;
  return box;
}

function hint(message, className = "hint") {
  return node("p", {class: className}, message);
}

function tag(label, status = "") {
  return node("span", {class: `tag ${status}`}, label);
}

function manager() {
  return state.session?.role === "manager";
}

function stamp(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function date(instant) {
  return dateFormat.format(new Date(instant));
}

function toast(message, error = false) {
  clearTimeout(toastTimer);
  $("toast").hidden = false;
  $("toast").textContent = message;
  $("toast").classList.toggle("error", error);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4200);
}

async function api(path, method = "GET", body = undefined) {
  const options = {method, credentials: "same-origin"};
  if (body instanceof FormData) options.body = body;
  else if (body !== undefined) {
    options.body = JSON.stringify(body);
    options.headers = {"Content-Type": "application/json"};
  }
  const response = await fetch(`/api${path}`, options);
  const data = await response.json();
  if (!response.ok) {
    const detail = data.detail;
    throw new Error(typeof detail === "string" ? detail : "Проверьте введённые данные.");
  }
  return data;
}

async function run(control, operation, errorTarget = null) {
  if (control.disabled) return;
  const generation = state.generation;
  control.disabled = true;
  if (errorTarget) errorTarget.textContent = "";
  try {
    await operation(generation);
  } catch (error) {
    if (generation !== state.generation) return;
    if (errorTarget) errorTarget.textContent = error.message;
    else toast(error.message, true);
  } finally {
    control.disabled = false;
  }
}

function current(generation, callId = state.selection) {
  return state.generation === generation && state.selection === callId;
}

function replaceOptions(element, values, selected) {
  element.replaceChildren(...Object.entries(values).map(
    ([value, label]) => node("option", {value}, label)));
  if (selected in values) element.value = selected;
}

function renderSession() {
  const loggedIn = !!state.session?.role;
  const demo = !!state.session?.demo && loggedIn;
  const operators = Object.fromEntries((state.session?.operators || []).map(
    (person) => [person.id, person.name]));
  $("sign-in").hidden = loggedIn;
  $("app").hidden = !loggedIn;
  $("mode-label").hidden = !demo;
  $("role-switch").hidden = !demo;
  $("demo-operator").hidden = !demo || manager();
  $("log-out").hidden = demo || !loggedIn;
  $("account-name").hidden = demo || !loggedIn;
  $("account-name").textContent = manager() ? "Руководитель" : state.session?.name || "";
  $("role-manager").setAttribute("aria-pressed", String(manager()));
  $("role-operator").setAttribute("aria-pressed", String(loggedIn && !manager()));
  replaceOptions($("demo-operator"), operators, state.session?.account);
  replaceOptions($("login-account"), {manager: "Руководитель", ...operators}, "manager");
  replaceOptions($("upload-operator"), operators, state.call?.operator_id);
  $("calls-heading").textContent = manager() ? "Звонки" : "Мои звонки";
  $("upload-open").hidden = !manager();
  $("queue").hidden = !manager();
  $("upload-llm").hidden = !state.session?.llm_ready;
}

async function enterSession(session, previousSelection = null) {
  state.generation += 1;
  clearTimeout(state.poll);
  state.session = session;
  state.calls = [];
  state.recs = [];
  state.selection = previousSelection;
  state.view = "calls";
  state.queue = false;
  state.groups.clear();
  state.recDetails.clear();
  state.backTo = null;
  resetCall();
  renderSession();
  renderShell();
  if (session.role) await loadDashboard();
}

async function switchAccount(control, account, password = "") {
  if (account === state.session?.account) return;
  await run(control, async () => {
    const selection = state.selection;
    const next = await api("/session", "POST", {account, password});
    await enterSession(next, selection);
  }, control.form === $("login-form") ? $("login-message") : null);
}

function sortedCalls() {
  if (!state.queue) return state.calls;
  return state.calls.filter((call) => call.queue_priority).sort(
    (left, right) => right.queue_priority - left.queue_priority);
}

function renderShell() {
  $("call-view").hidden = state.view !== "calls";
  $("review").hidden = state.view !== "calls" || !state.call;
  $("rec-view").hidden = state.view !== "recs";
  $("queue").setAttribute("aria-pressed", String(state.queue));
  $("recs-open").setAttribute("aria-pressed", String(state.view === "recs"));
  $("queue-count").textContent = state.calls.filter((call) => call.queue_priority).length;
  const count = state.recs.filter((rec) => manager() ? !rec.closed_at : !rec.opened_at).length;
  $("rec-count").textContent = count || "";
  $("rec-count").hidden = !count;
  renderCallList();
  if (state.view === "recs") renderRecommendations();
}

function renderCallList() {
  const entries = sortedCalls();
  const list = $("call-list");
  const grouped = manager() && !state.queue;
  list.replaceChildren();
  if (!grouped && !entries.length) {
    list.append(hint(state.queue ? "Очередь пуста." : "Звонков пока нет.", "empty"));
    return;
  }
  const operators = new Map((state.session?.operators || []).map(({id, name}) => [id, name]));
  const callButton = (item) => {
    const flags = [];
    if (manager() && state.queue) flags.push(item.queue_priority === 4 ? "Критичное" : "К проверке");
    if (!manager() && item.has_feedback) flags.push("Есть обратная связь");
    if (state.queue) flags.push(operators.get(item.operator_id));
    const metadata = [date(item.started_at), DIRECTIONS[item.direction], ...flags].filter(Boolean).join(" · ");
    const control = button(item.title, "call-button", () => selectCall(item.id), {
      "aria-current": String(state.view === "calls" && state.selection === item.id),
      "data-call-id": item.id,
    });
    control.append(node("small", {}, metadata));
    return control;
  };
  if (!grouped) {
    list.append(...entries.map(callButton));
    return;
  }
  for (const [id, name] of operators) {
    const items = entries.filter((item) => item.operator_id === id);
    const expanded = state.groups.has(id) || items.some((item) => item.id === state.selection);
    const details = node("details", {class: "operator-group", open: expanded},
      node("summary", {}, `${name} · ${items.length}`),
      items.length ? items.map(callButton) : hint("Звонков пока нет.", "empty"));
    details.addEventListener("toggle", () => {
      if (!details.isConnected) return;
      if (details.open) state.groups.add(id);
      else state.groups.delete(id);
    });
    list.append(details);
  }
}

async function loadDashboard() {
  const generation = state.generation;
  const load = ++state.load;
  const [calls, recs] = await Promise.all([api("/calls"), api("/recommendations")]);
  if (generation !== state.generation || load !== state.load) return;
  state.calls = calls;
  state.recs = recs;
  if (state.view === "calls") {
    const entries = sortedCalls();
    const currentCard = state.call?.id === state.selection && calls.some((entry) => entry.id === state.selection);
    if (!currentCard && !entries.some((entry) => entry.id === state.selection)) {
      resetCall();
      state.selection = entries[0]?.id ?? null;
    }
    if (state.selection) await fetchCall(state.selection);
  }
  renderShell();
}

function resetCall() {
  state.call = null;
  state.track.clear();
  state.noteOpen = false;
  state.checklistOpen = false;
  state.followupsOpen = false;
  clearTimeout(state.poll);
  $("call-head").hidden = true;
  $("transcript-toolbar").hidden = true;
  $("call-empty").hidden = false;
  $("call-empty").textContent = "Звонков для просмотра пока нет.";
  audio.pause();
  if (audio.hasAttribute("src")) {
    audio.removeAttribute("src");
    audio.load();
  }
  $("transcript").replaceChildren();
  $("review").replaceChildren();
  turns.clear();
  timing = createTiming();
}

async function selectCall(id, target = null) {
  if (state.queue && !sortedCalls().some((entry) => entry.id === id)) state.queue = false;
  state.view = "calls";
  if (state.selection !== id) {
    state.backTo = null;
    resetCall();
  }
  state.selection = id;
  renderShell();
  try {
    await fetchCall(id);
    if (target && state.selection === id) jumpToReply(target);
  } catch (error) {
    toast(error.message, true);
  }
}

function processing(call) {
  return call && ["transcribing", "analyzing"].includes(call.status);
}

async function fetchCall(id) {
  const generation = state.generation;
  const request = ++state.load;
  const call = await api(`/calls/${id}`);
  if (!current(generation, id) || request !== state.load) return;
  const previous = state.call;
  state.call = call;
  if (previous?.id !== id || previous.audio_url !== call.audio_url
      || JSON.stringify(previous.transcript) !== JSON.stringify(call.transcript)) renderCall();
  renderReview();
  clearTimeout(state.poll);
  if (processing(call)) state.poll = setTimeout(() => loadDashboard().catch(
    (error) => toast(error.message, true)), 1500);
}

function createTiming() {
  return {ends: [], starts: [], endIndex: 0, startIndex: 0, active: new Set(), last: -1};
}

function renderCall() {
  const call = state.call;
  $("call-head").hidden = false;
  $("call-empty").hidden = true;
  $("call-meta").textContent = [
    call.source === "demo" ? "Учебный звонок" : null,
    DIRECTIONS[call.direction], date(call.started_at),
    GOALS[call.goal] === call.title ? null : GOALS[call.goal],
  ].filter(Boolean).join(" · ");
  $("call-title").textContent = call.title;
  $("audio-message").hidden = true;
  $("player").hidden = !call.audio_url;
  if (call.audio_url && audio.getAttribute("src") !== call.audio_url) {
    audio.src = call.audio_url;
    $("timeline").max = call.duration || 0;
    $("duration").textContent = stamp(call.duration);
  }
  if (!call.audio_url) {
    $("audio-message").textContent = "Звонок загружен как расшифровка.";
    $("audio-message").hidden = false;
  }
  $("transcript-toolbar").hidden = !call.transcript.length;
  renderTranscript(call);
}

function renderTranscript(call) {
  const container = $("transcript");
  container.replaceChildren();
  turns.clear();
  timing = createTiming();
  if (!call.transcript.length) {
    container.append(hint("Расшифровка ещё не готова.", "empty"));
    return;
  }
  for (const reply of call.transcript) {
    const time = Number.isFinite(reply.start) ? stamp(reply.start) : null;
    const canJump = !!call.audio_url && time !== null;
    const meta = node("div", {class: "turn-meta"},
      canJump ? button(time, "jump", () => jumpToReply(reply.id),
        {"aria-label": `К фрагменту на ${time}`})
        : time !== null ? node("span", {}, time) : null,
      node("strong", {}, ROLES[reply.role] || ROLES.unknown));
    const line = node("div", {class: "line"});
    const turn = node("article", {class: "turn", id: `reply-${reply.id}`}, meta, line);
    turns.set(reply.id, {element: turn, reply});
    if (canJump && reply.words.length) {
      for (const [index, word] of reply.words.entries()) {
        if (index) line.append(" ");
        const part = button(word.text, "word", () => seek(word.start), {
          "data-start": word.start, "data-end": word.end,
          title: `К слову · ${stamp(word.start)}`,
        });
        timing.starts.push({...word, element: part});
        line.append(part);
      }
    } else {
      line.textContent = reply.text;
    }
    container.append(turn);
  }
  timing.starts.sort((a, b) => a.start - b.start);
  timing.ends = [...timing.starts].sort((a, b) => a.end - b.end);
  paint(audio.currentTime);
}

function paint(time) {
  if (!Number.isFinite(time)) return;
  $("timeline").value = String(time);
  const display = stamp(time);
  if ($("current-time").textContent !== display) $("current-time").textContent = display;
  const anchor = $("note-anchor-label");
  if (anchor) {
    const label = `Привязать к ${stamp(notePosition(time))}`;
    if (anchor.textContent !== label) anchor.textContent = label;
  }
  const data = timing;
  while (data.endIndex > 0 && data.ends[data.endIndex - 1].end > time) {
    data.ends[--data.endIndex].element.classList.remove("is-spoken");
  }
  while (data.endIndex < data.ends.length && data.ends[data.endIndex].end <= time) {
    data.ends[data.endIndex++].element.classList.add("is-spoken");
  }
  if (time < data.last) {
    for (const active of data.active) active.element.classList.remove("is-speaking");
    data.active.clear();
    data.startIndex = 0;
  }
  while (data.startIndex < data.starts.length && data.starts[data.startIndex].start <= time) {
    const word = data.starts[data.startIndex++];
    if (word.end > time) data.active.add(word);
  }
  for (const word of data.active) {
    if (word.end <= time) {
      word.element.classList.remove("is-speaking");
      data.active.delete(word);
      continue;
    }
    const progress = 100 * Math.max(0, (time - word.start) / (word.end - word.start));
    word.element.style.setProperty("--fill", `${progress.toFixed(2)}%`);
    word.element.classList.add("is-speaking");
  }
  data.last = time;
}

function seek(time) {
  if (!state.call?.audio_url) return;
  const limit = Number.isFinite(audio.duration) ? audio.duration : state.call.duration ?? time;
  const position = Math.max(0, Math.min(time, limit));
  audio.currentTime = position;
  paint(position);
}

function jumpToReply(id) {
  const target = turns.get(id);
  if (!target) return;
  if (Number.isFinite(target.reply.start)) seek(target.reply.start);
  target.element.scrollIntoView({behavior: "smooth", block: "nearest"});
  target.element.classList.add("is-highlighted");
  setTimeout(() => target.element.classList.remove("is-highlighted"), 900);
}

function frame() {
  paint(audio.currentTime);
  if (!audio.paused && !audio.ended) raf = requestAnimationFrame(frame);
}

function evidence(replies, ownerCall = state.selection) {
  if (!replies.length) return null;
  return node("div", {class: "evidence"}, replies.map((reply) => {
    const time = Number.isFinite(reply.start) ? stamp(reply.start) : null;
    const jump = button(time || "К фрагменту", "jump", async () => {
      if (state.view === "calls" && ownerCall === state.selection) jumpToReply(reply.id);
      else {
        await selectCall(ownerCall, reply.id);
        state.backTo = "recs";
        renderReview();
      }
    }, {"aria-label": time ? `К фрагменту на ${time}` : "К фрагменту расшифровки"});
    return node("div", {class: "evidence-piece"}, jump,
      node("p", {}, `${ROLES[reply.role] || ROLES.unknown}: ${reply.text}`));
  }));
}

function evidenceFor(refs) {
  return evidence(state.call.transcript.filter((reply) => refs.includes(reply.id)));
}

function callPath(suffix, id = state.selection) {
  return `/calls/${id}${suffix}`;
}

function mutation(control, url, method, data, success, errorTarget) {
  const call = state.selection;
  return run(control, async (generation) => {
    const result = await api(url, method, data);
    if (!current(generation, call)) return;
    if (success) success(result);
    await loadDashboard();
  }, errorTarget);
}

function formInput(form) {
  return Object.fromEntries(new FormData(form));
}

function inlineForm(fields, text, submit) {
  const message = hint("", "form-message");
  message.setAttribute("role", "alert");
  const save = node("button", {type: "submit", class: "button soft"}, text);
  const form = node("form", {class: "form-inline"}, fields, message, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    submit(save, form, message);
  });
  return form;
}

function notePosition(time = audio.currentTime) {
  return Math.min(time, state.call.duration ?? time);
}

function noteForm() {
  const form = inlineForm([
    field("Комментарий оператору", editText("finding", "", 3, true)),
    state.call.audio_url ? node("label", {class: "check"}, node("input", {
      type: "checkbox", name: "anchor",
    }), node("span", {id: "note-anchor-label"}, `Привязать к ${stamp(notePosition())}`)) : null,
    node("details", {}, node("summary", {}, "Добавить действие для следующих звонков"),
      node("div", {class: "form-inline"},
        field("Действие", editText("action")),
        field("Когда пригодится", editText("when")),
        field("Как проверить выполнение", editText("success")))),
  ], "Сохранить комментарий", (save, form, error) => {
    const values = formInput(form);
    mutation(save, callPath("/notes"), "POST", {...values, anchor: values.anchor ? notePosition() : null},
      () => { state.noteOpen = false; toast("Комментарий готов к отправке."); }, error);
  });
  form.classList.add("card");
  form.id = "note-form";
  return form;
}

function remarkCard(remark) {
  const isManager = manager();
  const card = node("article", {class: `card remark ${remark.status || ""}`, "data-remark": remark.id});
  const label = remark.origin === "manager" ? "От руководителя" : "По чек-листу";
  const status = remark.published_at ? "Отправлено" : REVIEW_STATES[remark.status];
  card.append(node("div", {class: "remark-meta"},
    node("span", {}, label),
    isManager && remark.critical ? tag("Критичное", "critical") : null,
    isManager && status ? tag(status, !remark.published_at && remark.status === "pending" ? "pending" : "") : null,
    Number.isFinite(remark.anchor) ? button(stamp(remark.anchor), "jump",
      () => seek(remark.anchor), {"aria-label": "К моменту комментария"}) : null),
  node("p", {}, remark.finding));
  const quotes = evidenceFor(remark.reply_ids);
  if (quotes) card.append(quotes);
  if (remark.action && remark.status !== "rejected") {
    card.append(node("div", {class: "action-box"},
      node("strong", {}, "Действие на следующий звонок"), node("p", {}, remark.action)));
  }
  if (!isManager) {
    const linked = state.recs.find((rec) => rec.remark_id === remark.id);
    if (linked) card.append(node("div", {class: "buttons"},
      button(linked.opened_at ? "Посмотреть прогресс" : "Открыть рекомендацию", "button soft",
        (event) => showRecommendation(linked, event.currentTarget))));
    return card;
  }
  if (remark.published_at) return card;
  const update = (control, decision, values = {}, error = null) => mutation(
    control, callPath(`/remarks/${remark.id}`), "PATCH", {decision, ...values},
    () => { if (decision === "rejected") state.track.delete(remark.id); }, error);
  const form = inlineForm([
    field("Замечание", editText("finding", remark.finding, 2, true)),
    field("Действие", editText("action", remark.action)),
    field("Когда пригодится", editText("when", remark.when)),
    field("Как проверить выполнение", editText("success", remark.success)),
    remark.origin === "ai" ? node("label", {class: "check"},
      node("input", {type: "checkbox", name: "critical", checked: remark.critical}), "Критичное") : null,
  ], "Сохранить", (save, edit, error) => {
    const fields = formInput(edit);
    update(save, "edited", {...fields, critical: Boolean(fields.critical)}, error);
  });
  form.hidden = true;
  const decisions = node("div", {class: "buttons"},
    ["pending", "rejected"].includes(remark.status) ? button("Подтвердить", "button soft",
      (event) => update(event.currentTarget, "confirmed")) : null,
    button("Уточнить", "button", () => {
      form.hidden = !form.hidden;
      if (!form.hidden) form.querySelector("textarea").focus();
    }),
    remark.status !== "rejected" ? button("Снять", "button",
      (event) => update(event.currentTarget, "rejected")) : null);
  card.append(decisions, form);
  if (["confirmed", "edited"].includes(remark.status) && remark.action && remark.when && remark.success) {
    const track = node("input", {type: "checkbox", checked: state.track.has(remark.id)});
    track.addEventListener("change", () => {
      if (!track.checked) state.track.delete(remark.id);
      else if (state.track.size < 2) state.track.add(remark.id);
      else {
        track.checked = false;
        toast("Выберите до двух действий на эту отправку.");
      }
    });
    card.append(node("div", {class: "buttons"},
      node("label", {class: "check"}, track, "Проверять в следующих звонках")));
  }
  return card;
}

function renderScore(call) {
  const score = call.score;
  let detail = `Оценено ${score.assessed} из ${score.applicable} применимых пунктов`;
  if (!score.applicable) detail = "Нет применимых пунктов";
  return node("div", {class: `score ${score.color}`, id: "call-score"},
    node("div", {}, node("div", {class: "score-label"},
      call.reviewed_at ? "Оценка звонка" : "Предварительная оценка"),
      hint(detail), score.critical ? hint("Критичное нарушение · максимум 0,59") : null),
    node("strong", {}, score.value == null ? "—" : score.value.toFixed(2).replace(".", ",")));
}

function renderChecklist(call) {
  const list = node("details", {class: "checklist", open: state.checklistOpen},
    node("summary", {}, "Чек-лист звонка"));
  list.addEventListener("toggle", () => { if (list.isConnected) state.checklistOpen = list.open; });
  for (const item of call.checklist) {
    const reason = item.reason || item.description;
    const body = node("div", {class: "checklist-body", hidden: true},
      reason ? hint(reason) : null, evidenceFor(item.reply_ids));
    if (call.transcript.length) {
      const form = inlineForm([
        field("Решение", select(CRITERIA, item.status, {name: "status"})),
        field("Основание", editText("reason", item.reviewed ? item.reason : "", 2, true)),
        node("label", {class: "check"}, node("input", {
          type: "checkbox", name: "critical", checked: item.critical,
        }), "Критичный пропуск"),
      ], "Сохранить пункт", (save, edit, error) => {
        const values = formInput(edit);
        mutation(save, callPath(`/criteria/${item.id}`), "PATCH",
          {...values, critical: !!values.critical}, () => toast("Чек-лист обновлён."), error);
      });
      body.append(form);
    }
    list.append(node("div", {class: "checklist-row"},
      node("div", {class: "checklist-title"}, button(item.title, "", (event) => {
        body.hidden = !body.hidden;
        event.currentTarget.setAttribute("aria-expanded", String(!body.hidden));
      }, {"aria-expanded": "false"}), tag(CRITERIA[item.status], item.status)), body));
  }
  return list;
}

function jobControls(call) {
  if (call.source === "demo") return null;
  if (processing(call)) {
    return node("p", {class: "job-status card", role: "status"}, JOB_STATES[call.status]);
  }
  const hasTranscript = call.transcript.length > 0;
  const info = node("div", {class: "card"});
  if (call.error) info.append(hint(call.error, "error-text"));
  else if (hasTranscript && call.status !== "ready" && !state.session.llm_ready) {
    info.append(hint("Расшифровка готова. Для анализа настройте модель в .env."));
  }
  if (hasTranscript && state.session.llm_ready) {
    info.append(node("div", {class: "buttons"}, button("Запустить анализ", "button",
      (event) => mutation(event.currentTarget, callPath("/process"), "POST", {}))));
  }
  const reviewStarted = call.reviewed_at || call.checklist.some((criterion) => criterion.reviewed)
    || call.remarks.some((remark) => remark.origin === "ai" && remark.status !== "pending")
    || call.followups.some((check) => check.reviewed);
  if (call.audio_url && (!hasTranscript || !reviewStarted)) {
    info.append(inlineForm([field("Канал оператора", select(CHANNELS, call.channel, {name: "channel"}))],
      hasTranscript ? "Распознать с выбранным каналом" : "Распознать запись",
      (save, form, error) => mutation(
        save, callPath("/process"), "POST", {...formInput(form), retranscribe: true}, null, error)));
  }
  return info.children.length ? node("div", {class: "job-status"}, info) : null;
}

function renderReview() {
  const call = state.call;
  const panel = $("review");
  panel.hidden = state.view !== "calls" || !call;
  const draftForm = state.noteOpen ? $("note-form") : null;
  const focused = draftForm?.contains(document.activeElement) ? document.activeElement : null;
  panel.replaceChildren();
  if (!call) return;
  if (state.backTo === "recs") {
    const back = button("← К рекомендациям", "button", openRecommendations);
    panel.append(node("div", {class: "buttons", style: "margin:0 0 9px"}, back));
  }
  const job = manager() ? jobControls(call) : null;
  if (job && call.status !== "ready") panel.append(job);
  const active = call.remarks.filter((remark) => remark.status !== "rejected");
  if (manager()) panel.append(renderScore(call));
  const heading = node("div", {class: "review-title"},
    node("div", {class: "review-heading"},
      node("h2", {}, manager() ? "Замечания" : "Обратная связь"),
      node("span", {class: "count", id: "remark-count"}, String(active.length))));
  let commentForm = null;
  if (manager()) {
    const add = button("+ Комментарий", "button add", () => {
      state.noteOpen = !state.noteOpen;
      renderReview();
      if (state.noteOpen) $("note-form").querySelector("textarea").focus();
      else $("add-comment").focus();
    }, {
      id: "add-comment", "aria-expanded": String(state.noteOpen), "aria-controls": "note-form",
    });
    heading.append(add);
    if (state.noteOpen) commentForm = draftForm || noteForm();
  }
  panel.append(heading);
  if (commentForm) panel.append(commentForm);
  if (focused) focused.focus();
  if (active.length) panel.append(node("div", {class: "card-list"}, active.map(remarkCard)));
  else {
    let message = "Обратной связи по звонку пока нет.";
    if (manager()) message = call.status === "ready" || call.reviewed_at
      ? "Замечаний нет." : "Замечания пока не готовы.";
    panel.append(hint(message, "empty"));
  }
  const dismissed = call.remarks.filter((remark) => remark.status === "rejected");
  if (manager() && dismissed.length) panel.append(node("details", {class: "followups"},
    node("summary", {}, `Снятые замечания · ${dismissed.length}`),
    node("div", {class: "card-list"}, dismissed.map(remarkCard))));
  if (!manager()) return;
  const pending = active.filter((remark) => remark.status === "pending");
  const unsent = active.filter((remark) => !remark.published_at && remark.status !== "pending");
  const publish = button(unsent.length ? `Отправить оператору · ${unsent.length}` : "Отправить оператору",
    "button primary block", (event) => {
      const ids = new Set(unsent.filter((r) => r.action && r.when && r.success).map((r) => r.id));
      const trackIds = [...state.track].filter((id) => ids.has(id));
      mutation(event.currentTarget, callPath("/publish"), "POST", {track_ids: trackIds},
        (result) => {
          state.track.clear();
          toast(result.published ? `Оператору доступно замечаний: ${result.published}.` : "Замечания уже отправлены.");
        });
    }, {id: "publish", disabled: !unsent.length});
  panel.append(node("div", {class: "buttons"}, publish), renderChecklist(call));
  if (call.followups.length) {
    const section = node("details", {class: "followups", open: state.followupsOpen},
      node("summary", {}, `Проверка рекомендаций · ${call.followups.length}`),
      node("div", {class: "card-list"}, call.followups.map((check) => renderCheck(check, true))));
    section.addEventListener("toggle", () => {
      if (section.isConnected) state.followupsOpen = section.open;
    });
    panel.append(section);
  }
  if (!call.reviewed_at && call.transcript.length) {
    panel.append(node("div", {class: "buttons"},
      button("Завершить проверку", "button", (event) => mutation(
        event.currentTarget, callPath("/review"), "POST", undefined, () => toast("Проверка завершена.")),
      {disabled: !!pending.length || processing(call)})));
  }
  if (job && call.status === "ready") panel.append(job);
}

function renderCheck(check, withinCall) {
  const result = node("article", {class: "card check-result"},
    node("div", {class: "remark-meta"},
      tag(RESULTS[check.status], check.status),
      check.reviewed ? tag("Проверено руководителем") : null),
    withinCall ? node("h3", {}, check.action) : node("h3", {}, check.title),
    withinCall ? null : hint(date(check.started_at)),
    node("p", {}, check.reason),
    evidence(check.evidence, check.call_id));
  const actions = node("div", {class: "buttons"});
  if (!withinCall) actions.append(button("Открыть звонок", "button", async () => {
    await selectCall(check.call_id);
    state.backTo = "recs";
    renderReview();
  }));
  if (manager()) {
    if (check.reviewed) result.append(hint(`Вывод модели · ${RESULTS[check.model_result.status]}`));
    const choices = node("div", {class: "evidence-picker"});
    const form = inlineForm([
      field("Решение", select(RESULTS, check.status, {name: "status"})),
      field("Основание", editText("reason", check.reviewed ? check.reason : "", 2, true)),
      node("details", {}, node("summary", {}, "Фрагменты разговора"), choices),
    ], "Сохранить решение", (save, form, error) => {
      const values = new FormData(form);
      const reply_ids = values.getAll("refs").map(Number);
      if (reply_ids.length > 20) {
        error.textContent = "Выберите до 20 фрагментов.";
        return;
      }
      mutation(save, `/recommendations/${check.recommendation_id}/checks/${check.call_id}`,
        "PATCH", {status: values.get("status"), reason: values.get("reason"), reply_ids},
        () => toast("Решение сохранено."), error);
    });
    form.hidden = true;
    actions.append(button("Уточнить вывод", "button", (event) => {
      if (!form.hidden) {
        form.hidden = true;
        return;
      }
      return run(event.currentTarget, async (generation) => {
        if (!choices.hasChildNodes()) {
          const call = withinCall ? state.call : await api(`/calls/${check.call_id}`);
          if (generation !== state.generation || !form.isConnected) return;
          choices.replaceChildren(...call.transcript.map((reply) => {
            const speaker = ROLES[reply.role] || ROLES.unknown;
            const time = Number.isFinite(reply.start) ? `${stamp(reply.start)} · ` : "";
            return node("label", {class: "check evidence-choice"},
              node("input", {type: "checkbox", name: "refs", value: reply.id,
                checked: check.reply_ids.includes(reply.id)}),
              node("span", {}, `${time}${speaker}: ${reply.text}`));
          }));
        }
        form.hidden = false;
        form.querySelector("select").focus();
      });
    }));
    result.append(actions, form);
  } else if (actions.children.length) result.append(actions);
  return result;
}

async function showRecommendation(rec, control) {
  await run(control, async (generation) => {
    if (!manager() && !rec.opened_at) {
      await api(`/recommendations/${rec.id}/open`, "POST");
    }
    if (generation !== state.generation) return;
    await openRecommendations();
    $(`rec-${rec.id}`)?.scrollIntoView({block: "nearest"});
  });
}

function renderRecommendation(rec) {
  const card = node("article", {class: "card rec-card", id: `rec-${rec.id}`});
  const status = rec.closed_at ? "Закрыта" : rec.opened_at ? "В работе" : "Ожидает прочтения";
  const meta = manager() ? rec.name : date(rec.created_at);
  card.append(node("div", {class: "remark-meta"}, node("span", {}, meta), tag(status)),
    node("h3", {}, rec.action));
  if (rec.when) card.append(hint(`Когда пригодится · ${rec.when}`));
  if (rec.success) card.append(hint(`Признак выполнения · ${rec.success}`));
  if (rec.opened_at || manager()) {
    const progress = rec.progress;
    const eligible = progress.applied + progress.missed;
    const summary = eligible ? `Выполнено в ${progress.applied} из ${eligible} подходящих звонков`
      : "Подходящих проверенных звонков пока нет.";
    card.append(node("div", {class: "progress-line"}, node("strong", {}, summary),
      progress.not_applicable ? node("span", {}, `Без возможности · ${progress.not_applicable}`) : null,
      progress.insufficient_data ? node("span", {}, `Мало данных · ${progress.insufficient_data}`) : null));
  }
  if (manager() && rec.opened_at) card.append(hint(`Открыта оператором · ${date(rec.opened_at)}`));
  if (rec.closed_at) card.append(hint(`Закрыта ${date(rec.closed_at)} · ${rec.close_reason}`));
  const actions = node("div", {class: "buttons"});
  if (!manager() && !rec.opened_at) actions.append(button("Открыть рекомендацию", "button soft",
    (event) => showRecommendation(rec, event.currentTarget)));
  else actions.append(button("Исходный звонок", "button", async () => {
    await selectCall(rec.call_id);
    state.backTo = "recs";
    renderReview();
  }));
  if (manager() && !rec.closed_at) {
    const close = inlineForm([field("Причина закрытия", editText("reason", "", 2, true))],
      "Закрыть", (save, form, error) => mutation(save, `/recommendations/${rec.id}/close`, "POST",
        formInput(form), () => toast("Рекомендация закрыта."), error));
    close.hidden = true;
    actions.append(button("Закрыть рекомендацию", "button", () => {
      close.hidden = !close.hidden;
      if (!close.hidden) close.querySelector("textarea").focus();
    }));
    card.append(actions, close);
    if (state.session.demo && rec.demo_scenarios && rec.opened_at) {
      const form = inlineForm([
        field("Исход учебного звонка", select(RESULTS, "applied", {name: "scenario"})),
      ], "Добавить учебный звонок", (save, element, error) => mutation(save,
        `/recommendations/${rec.id}/demo-call`, "POST", formInput(element),
        () => toast("Учебный звонок добавлен."), error));
      card.append(form);
    }
  } else card.append(actions);
  if (rec.checks.length) {
    const checks = node("details", {class: "rec-checks", open: state.recDetails.has(rec.id)},
      node("summary", {}, `Проверенные звонки · ${rec.checks.length}`),
      rec.checks.map((check) => renderCheck(check, false)));
    checks.addEventListener("toggle", () => {
      if (!checks.isConnected) return;
      if (checks.open) state.recDetails.add(rec.id);
      else state.recDetails.delete(rec.id);
    });
    card.append(checks);
  }
  return card;
}

function renderRecommendations() {
  $("rec-list").replaceChildren(...(state.recs.length ? state.recs.map(renderRecommendation) :
    [hint(manager() ? "Выберите действие для проверки в следующих звонках при отправке замечания."
      : "От руководителя пока нет рекомендаций.", "empty")]));
}

async function openRecommendations() {
  audio.pause();
  state.view = "recs";
  clearTimeout(state.poll);
  renderShell();
  try {
    await loadDashboard();
  } catch (error) {
    toast(error.message, true);
  }
}

function todayMoscow() {
  return new Intl.DateTimeFormat("sv-SE", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    timeZone: TIMEZONE,
  }).format(new Date()).replace(" ", "T");
}

$("play").addEventListener("click", async () => {
  if (!audio.paused) audio.pause();
  else {
    try {
      await audio.play();
    } catch {
      toast("Запись не удалось воспроизвести.", true);
    }
  }
});
audio.addEventListener("play", () => {
  $("play").setAttribute("aria-label", "Пауза");
  $("play-icon").classList.add("paused");
  cancelAnimationFrame(raf);
  frame();
});
audio.addEventListener("pause", () => {
  $("play").setAttribute("aria-label", "Воспроизвести");
  $("play-icon").classList.remove("paused");
  cancelAnimationFrame(raf);
});
audio.addEventListener("ended", () => paint(audio.currentTime));
audio.addEventListener("timeupdate", () => paint(audio.currentTime));
audio.addEventListener("seeked", () => paint(audio.currentTime));
audio.addEventListener("loadedmetadata", () => {
  if (!Number.isFinite(audio.duration)) return;
  $("timeline").max = String(audio.duration);
  $("duration").textContent = stamp(audio.duration);
  audio.playbackRate = Number($("speed").value);
  paint(audio.currentTime);
});
audio.addEventListener("error", () => {
  if (!audio.getAttribute("src")) return;
  $("audio-message").textContent = "Аудиофайл пока недоступен.";
  $("audio-message").hidden = false;
});
$("timeline").addEventListener("input", () => seek(Number($("timeline").value)));
$("speed").addEventListener("change", () => { audio.playbackRate = Number($("speed").value); });

$("role-manager").addEventListener("click", (event) => switchAccount(event.currentTarget, "manager"));
$("role-operator").addEventListener("click", (event) => switchAccount(
  event.currentTarget, state.call?.operator_id || $("demo-operator").value));
$("demo-operator").addEventListener("change", (event) => switchAccount(
  event.currentTarget, event.currentTarget.value));
$("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const {account, password} = formInput(event.currentTarget);
  switchAccount(event.currentTarget.querySelector("button"), account, password);
});
$("log-out").addEventListener("click", (event) => run(event.currentTarget, async () => {
  const result = await api("/session", "DELETE");
  $("login-form").reset();
  await enterSession(result);
}));
$("queue").addEventListener("click", async () => {
  state.queue = !state.queue;
  state.view = "calls";
  state.backTo = null;
  if (!sortedCalls().some((call) => call.id === state.selection)) resetCall();
  renderShell();
  try {
    await loadDashboard();
  } catch (error) {
    toast(error.message, true);
  }
});
$("recs-open").addEventListener("click", openRecommendations);
$("upload-open").addEventListener("click", () => {
  const form = $("upload-form");
  form.reset();
  form.elements.started_at.value = todayMoscow();
  if (state.call?.operator_id) form.elements.operator_id.value = state.call.operator_id;
  $("upload-message").textContent = "";
  $("upload-dialog").showModal();
});
$("upload-close").addEventListener("click", () => $("upload-dialog").close());
$("upload-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const submit = form.querySelector("button[type=submit]");
  const data = new FormData(form);
  if (!data.get("audio").size) data.delete("audio");
  run(submit, async (generation) => {
    const result = await api("/calls", "POST", data);
    if (generation !== state.generation) return;
    $("upload-dialog").close();
    state.view = "calls";
    state.queue = false;
    state.selection = result.id;
    resetCall();
    await loadDashboard();
    toast("Звонок сохранён.");
  }, $("upload-message"));
});

api("/session").then((session) => enterSession(session)).catch((error) => toast(error.message, true));
