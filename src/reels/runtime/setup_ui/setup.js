"use strict";
const el = (id) => document.getElementById(id);
const sections = [...document.querySelectorAll("section")];
const steps = [...document.querySelectorAll("li")];
const key = location.hash.slice(1) || sessionStorage.getItem("setup");
if (location.hash) {
  history.replaceState(null, "", "/");
  sessionStorage.setItem("setup", key);
}

let state, macApp, page = 0, automatic = false, timer, pending = false;
function showError(message) {
  el("error").textContent = message;
  el("error").hidden = !message;
}
function go(index) {
  page = index;
  sections.forEach((section, i) => { section.hidden = i !== index; });
  steps.forEach((step, i) => {
    step.classList.toggle("done", i < index);
    if (i === index) step.setAttribute("aria-current", "step");
    else step.removeAttribute("aria-current");
  });
  el("counter").textContent = "Шаг " + (index + 1) + " из " + steps.length;
  el("ai").hidden = !automatic;
  el("calls").disabled = el("digest").disabled = !automatic;
  el("reviewNote").hidden = automatic;
  el("overwrite").hidden = !state.existing;
  showError("");
  sections[index].querySelector("h1").focus({preventScroll: true});
  window.scrollTo(0, 0);
}

function adjustTimes() {
  const inputs = [...el("times").querySelectorAll("input")];
  inputs.forEach((input, i) => {
    input.id = i ? "time" + i : "firstTime";
    input.setAttribute("aria-label", "Время сеанса " + (i + 1));
    input.nextElementSibling.hidden = inputs.length === 1;
    input.nextElementSibling.setAttribute("aria-label", "Удалить сеанс " + (i + 1));
  });
  el("addTime").disabled = inputs.length >= 12;
  el("now").disabled = inputs.length >= 12;
}
function addTime(value = "") {
  const row = document.createElement("div");
  const field = document.createElement("input");
  field.type = "time";
  field.value = value;
  field.required = true;
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "×";
  remove.onclick = () => { row.remove(); adjustTimes(); };
  row.append(field, remove);
  el("times").append(row);
  adjustTimes();
  if (!value) field.focus();
}

function init() {
  const windows = state.platform === "windows";
  macApp = state.mac_app;
  if (macApp) {
    document.documentElement.classList.add("mac-app");
    el("reload").textContent = "повторите проверку";
    el("liveHint").textContent = "Оставьте Reels открытым. Чтобы остановить сбор и бота, нажмите «Остановить парсер».";
  }
  el("platform").textContent = windows ? "для Windows" : "для Mac";
  el("closeKey").textContent = windows ? "Alt + F4" : "⌘ Q";
  const size = windows ? 132 : 115;
  el("cliHint").textContent = `При входе мастер установит Codex CLI из официального релиза OpenAI (около ${size} МБ).`;
  const cfg = state.config;
  const local = Intl.DateTimeFormat().resolvedOptions().timeZone;
  const zone = state.existing || !state.zones.includes(local) ? cfg.timezone : local;
  for (const name of new Set([zone, ...state.zones])) {
    el("zone").add(new Option(name.replaceAll("_", " "), name));
  }
  el("zone").value = zone;
  el("size").value = cfg.session_size;
  (cfg.collect_at.length ? cfg.collect_at : ["10:00"]).forEach(addTime);
  el("calls").value = cfg.daily_calls || 6;
  el("digest").value = cfg.digest_at || "20:00";
  el("delivery").checked = cfg.delivery_enabled;
  automatic = cfg.judging_enabled;
  el("screens").hidden = false;
  el("loading").hidden = true;
  const after = { instagram: 0, telegram: 1, codex: 2, save: 3, start: 4, stop: 4 };
  go(after[state.task] ?? (state.saved ? 4 : 0));
}

function finish() {
  const c = state.config;
  el("when").textContent = c.collect_at.join(", ") + " · " + c.timezone;
  el("amount").textContent = "Позиций в ленте — " + c.session_size;
  el("mode").textContent = c.judging_enabled ? "Codex · лимит в день " + c.daily_calls : "Вручную в Telegram";
  el("digestRow").hidden = !c.digest_at;
  el("sendAt").textContent = c.digest_at + (c.delivery_enabled ? " · отправка в Telegram" : " · без отправки");
  el("shareLabel").hidden = !c.judging_enabled;
  el("sendLabel").hidden = !c.delivery_enabled;
  el("before").hidden = state.running;
  el("live").hidden = !state.running;
  el("finishTitle").textContent = state.running ? "Парсер запущен" : "Всё готово к запуску";
  if (state.report) {
    const {events, shows, waiting, active} = state.report;
    const problems = {
      telegram_error: "Не удалось связаться с Telegram.", telegram_retry: "Повторяем подключение к Telegram.",
      source_paused: "Сбор приостановлен. Проверьте Instagram.", manual_pause: "Сбор на паузе. Отправьте боту /resume.",
      login_required: "Войдите в Codex повторно.", quota_exhausted: "Лимит Codex исчерпан.",
      model_required: "Нужна модель речи.", binding_changed: "Привязка Telegram изменилась.",
      check_inputs: "Проверьте настройки.", files_limit: "Закончилось место для роликов.",
      queue_limit: "Очередь заполнена.", review_required: "Проверьте отправки командой /review.",
    };
    const notes = Object.values(events).map(e => problems[e]).filter(Boolean);
    el("counts").textContent = [
      active.bot ? "Процесс бота работает." : "Ждём запуска бота.",
      "Показов в базе — " + shows + ". На оценку — " + waiting + ".", ...new Set(notes)
    ].join(" ");
  }
}

function render() {
  const s = state;
  el("busy").hidden = !s.busy;
  el("screens").inert = !!s.task || s.busy;
  el("progress").hidden = !s.task;
  el("message").textContent = s.message;
  el("openBot").hidden = !s.link;
  if (s.link) el("openBot").href = s.link;
  else el("openBot").removeAttribute("href");
  const ok = s.checked.includes("instagram");
  el("login").hidden = ok;
  el("check").hidden = !s.chrome || ok;
  el("nextInstagram").hidden = !ok;
  el("newBot").hidden = s.bound;
  el("oldBot").hidden = !s.bound;
  el("pair").textContent = s.checked.includes("telegram") ? "Далее" : s.bound ? "Проверить бота" : "Привязать чат";
  el("supported").hidden = el("codex").hidden = !s.speech;
  el("noSpeech").hidden = s.speech;
  el("switch").hidden = !s.speech || !s.linked;
  el("codex").textContent = s.linked ? "Использовать мой профиль" : "Войти через ChatGPT";
  el("cliHint").hidden = s.cli;
  if (page === 4) finish();
  showError(s.error);
  if (s.task) el("progress").scrollIntoView({block: "nearest"});
}

function next(name) {
  if (state.error) return;
  if (name === "instagram") go(1);
  if (name === "telegram") go(2);
  if (name === "codex") { automatic = true; go(3); }
  if (name === "save") { el("share").checked = el("send").checked = false; go(4); }
  if (name === "stop") { el("share").checked = el("send").checked = false; }
}

async function request(action, data = {}) {
  if (pending) return;
  clearTimeout(timer);
  pending = true;
  const previous = state?.task || action;
  try {
    const response = await fetch("/api/" + action, {
      method: "POST", cache: "no-store", credentials: "omit",
      headers: {"Content-Type": "application/json", "X-Reels-Setup": key || ""},
      body: JSON.stringify(data),
    });
    if (response.status === 403) throw new Error(macApp === false
      ? "Ссылка недействительна. Откройте личную ссылку из окна запуска."
      : "Сеанс мастера завершён. Откройте Reels заново.");
    if (response.status === 409) throw new Error((await response.json()).error);
    if (!response.ok) throw new Error("Повторите действие или перезапустите мастер.");
    state = await response.json();
    if (action === "init") init();
    else if (!state.task) next(previous);
    render();
  } catch (e) {
    el("loading").hidden = true;
    const disconnected = macApp === false
      ? "Нет связи с мастером. Проверьте окно запуска и откройте мастер заново."
      : "Нет связи с мастером. Перезапустите Reels.";
    showError(e instanceof TypeError ? disconnected : e.message);
  } finally {
    pending = false;
    if (state?.task || state?.running) timer = setTimeout(() => request("state"), state.task ? 700 : 4000);
  }
}

el("reload").onclick = () => location.reload();
el("login").onclick = () => request("instagram", {login: true});
el("check").onclick = () => request("instagram");
el("nextInstagram").onclick = () => go(1);
el("pair").onclick = () => {
  if (state.checked.includes("telegram")) return go(2);
  const token = el("token").value.trim();
  if (!state.bound && !token) return showError("Вставьте токен от BotFather.");
  el("token").value = "";
  request("telegram", {token});
};
el("codex").onclick = () => request("codex", {login: !state.linked, install: !state.cli});
el("switch").onclick = () => request("codex", {login: true, install: !state.cli});
el("manual").onclick = () => { automatic = false; go(3); };
document.querySelectorAll("[data-back]").forEach(b => b.onclick = () => go(page - 1));
el("addTime").onclick = () => addTime();
el("now").onclick = () => {
  const time = new Intl.DateTimeFormat("en-GB", {timeZone: el("zone").value, hour: "2-digit", minute: "2-digit"}).format();
  const inputs = [...el("times").querySelectorAll("input")];
  if (!inputs.some(i => i.value === time)) addTime(time);
};
el("schedule").onsubmit = (event) => {
  event.preventDefault();
  const times = [...el("times").querySelectorAll("input")].map(i => i.value).sort();
  if (new Set(times).size !== times.length) return showError("Выберите разное время для каждого сеанса.");
  if (automatic && el("delivery").checked && !el("digest").value) return showError("Укажите время отправки подборки.");
  request("save", {
    timezone: el("zone").value, collect_at: times, session_size: Number(el("size").value),
    judging_enabled: automatic, daily_calls: automatic ? Number(el("calls").value) : 0,
    digest_at: automatic ? el("digest").value : "", delivery_enabled: automatic && el("delivery").checked
  });
};
el("edit").onclick = () => go(state.checked.includes("telegram") ? 3 : 0);
el("start").onclick = () => request("start", {
  collect: true, poll: true, use_codex: el("share").checked, send: el("send").checked
});
el("stop").onclick = () => request("stop");
request("init");
