// 🖥 Виджет «Мой день» для Übersicht (https://tracesof.net/uebersicht/): расписание на день и планы из бота.
// Адрес бота вписывается сам, когда бот присылает этот файл командой /widget. Ничего здесь менять не нужно.
// «＋» спрашивает через обычные окна macOS: что и когда, что это, разово ли. «☐» закрывает задачу.

import { css, run } from "uebersicht";

const BOT = "__BOT_URL__";
export const refreshFrequency = 5 * 60 * 1000; // каждые 5 минут
// куда передвинут виджет (сдвиг от правого верхнего угла) — запоминается на этом Mac
const savedOffset = () => {
  try {
    return JSON.parse(localStorage.getItem("organizer.offset")) || { x: 0, y: 0 };
  } catch (e) {
    return { x: 0, y: 0 };
  }
};

export const initialState = { data: null, error: "", busy: "", allPlans: false, tint: null, offset: savedOffset() };

let shownDate = ""; // какой день открыт стрелками; пусто — бот сам решает (сегодня, а вечером — завтра)

const load = (dispatch) =>
  fetch(`${BOT}/day${shownDate ? `?d=${shownDate}` : ""}`)
    .then((r) => r.json())
    .then((data) => dispatch(data.error ? { type: "ERROR", error: data.error } : { type: "DATA", data }))
    .catch(() => dispatch({ type: "ERROR", error: "Нет связи с ботом — проверю через 5 минут" }));

// ---------- стекло под цвет обоев: средний цвет картинки рабочего стола (раз в 30 минут) ----------

// wallpaper.sh лежит рядом с этим файлом: средний цвет обоев или ERR:причина
const WALLPAPER = "if [ -f organizer.widget/wallpaper.sh ]; then bash organizer.widget/wallpaper.sh; else bash wallpaper.sh; fi";
let tintAt = 0;

const byte = (hex, at) => parseInt(hex.substr(at * 2, 2), 16);
const word = (hex, at) => byte(hex, at) + byte(hex, at + 1) * 256 + byte(hex, at + 2) * 65536;

const loadTint = (dispatch) => {
  if (Date.now() - tintAt < 10 * 60 * 1000) return; // поменяла обои — виджет подстроится за 10 минут
  tintAt = Date.now();
  run(WALLPAPER)
    .then((hex) => {
      hex = hex.trim();
      if (hex.startsWith("ERR:") || hex.length < 60) {
        // обои не нашлись (живые обои, смена фото…) — нейтральное стекло, а причину видно внизу виджета
        return dispatch({ type: "TINT_ERROR", error: hex.startsWith("ERR:") ? hex.slice(4) : "не получила цвет обоев" });
      }
      const at = word(hex, 10); // в BMP пиксели начинаются по адресу из заголовка, цвет записан как B, G, R
      dispatch({ type: "TINT", tint: [byte(hex, at + 2), byte(hex, at + 1), byte(hex, at)] });
    })
    .catch((e) => dispatch({ type: "TINT_ERROR", error: `не запустилась проверка обоев (${String(e).slice(0, 80)})` }));
};

// Место виджета хранится в файле position.json рядом: память браузера у Übersicht сбрасывается
// (например, когда виджет переводят вперёд или назад), а файл — нет.
const POSITION = "if [ -d organizer.widget ]; then f=organizer.widget/position.json; else f=position.json; fi;";
let positionLoaded = false;

const loadPosition = (dispatch) => {
  if (positionLoaded) return;
  positionLoaded = true;
  run(`${POSITION} cat "$f" 2>/dev/null`)
    .then((out) => {
      const p = JSON.parse(out || "null");
      if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) dispatch({ type: "MOVE", offset: { x: p.x, y: p.y } });
    })
    .catch(() => {});
};

const savePosition = (p) => {
  const json = JSON.stringify({ x: Math.round(p.x), y: Math.round(p.y) }); // только числа — в команду ничего чужого не попадает
  run(`${POSITION} printf '%s' '${json}' > "$f"`).catch(() => {});
};

export const command = (dispatch) => {
  loadPosition(dispatch);
  loadTint(dispatch);
  return load(dispatch);
};

// Палитра карточек под обои: оттенок «уроков» = оттенок обоев, остальные типы повернуты на те же углы, что в палитре
// из Figma (репетиторы +62°, вне школы −171°, события +180°). Светлота подобрана под контраст: на светлом стекле —
// светлые пастельные карточки с тёмным текстом, на тёмном — тёмные карточки со светлым текстом.
const FIGMA = { lesson: 0, tutor: 62, other: -171, event: 180 };

const hsl = (r, g, b) => {
  r /= 255; g /= 255; b /= 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2;
  if (max === min) return [0, 0, l];
  const d = max - min, s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
  const h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [h * 60, s, l];
};

const palette = (tint, dark) => {
  let [h, s] = tint ? hsl(...tint) : [242, 1];
  if (s < 0.12) h = 242; // серые обои — оттенки из Figma как есть
  const box = (shift, sat = 1) => {
    const hue = (((h + shift) % 360) + 360) % 360;
    return dark
      ? [`hsl(${hue}, ${Math.round(38 * sat)}%, 27%)`, `hsl(${hue}, ${Math.round(70 * sat)}%, 72%)`, "#F7F5F2", "rgba(247, 245, 242, 0.72)"]
      : [`hsl(${hue}, ${Math.round(90 * sat)}%, 90%)`, `hsl(${hue}, ${Math.round(55 * sat)}%, 42%)`, "#1F1F24", "rgba(31, 31, 36, 0.66)"];
  };
  return {
    lesson: box(FIGMA.lesson), tutor: box(FIGMA.tutor), other: box(FIGMA.other), event: box(FIGMA.event, 0.6),
    routine: box(0, 0.12), note: box(0, 0.12),
  };
};

// Тёмная карточка с оранжевым акцентом (как на примере владелицы); обои только чуть подкрашивают тёмное стекло,
// а цветные карточки занятий берут их оттенок (palette).
const ACCENT = "#F2994A";

const theme = (tint) => {
  const [r, g, b] = tint || [20, 20, 22];
  const mix = (c, to, k) => Math.round(c + (to - c) * k);
  return {
    "--glass": `rgba(${mix(r, 16, 0.88)}, ${mix(g, 16, 0.88)}, ${mix(b, 18, 0.88)}, 0.92)`,
    "--text": "#F5F3EF",
    "--muted": "rgba(245, 243, 239, 0.55)",
    "--pill": "rgba(255, 255, 255, 0.06)",
    "--line": "rgba(255, 255, 255, 0.08)",
    "--accent": ACCENT,
    dark: true,
  };
};

// Значки занятий — Lucide (lucide.dev, лицензия ISC); какой значок у занятия, решает бот (widget.icon)
const ICON_PATHS = {
  run: `<svg class="lucide lucide-footprints" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M4 16v-2.38C4 11.5 2.97 10.5 3 8c.03-2.72 1.49-6 4.5-6C9.37 2 10 3.8 10 5.5c0 3.11-2 5.66-2 8.68V16a2 2 0 1 1-4 0Z" /> <path d="M20 20v-2.38c0-2.12 1.03-3.12 1-5.62-.03-2.72-1.49-6-4.5-6C14.63 6 14 7.8 14 9.5c0 3.11 2 5.66 2 8.68V20a2 2 0 1 0 4 0Z" /> <path d="M16 17h4" /> <path d="M4 13h4" />`,
  dance: `<svg class="lucide lucide-music" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M9 18V5l12-2v13" /> <circle cx="6" cy="18" r="3" /> <circle cx="18" cy="16" r="3" />`,
  pen: `<svg class="lucide lucide-pen-line" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M12 20h9" /> <path d="M16.376 3.622a1 1 0 0 1 3.002 3.002L7.368 18.635a2 2 0 0 1-.855.506l-2.872.838a.5.5 0 0 1-.62-.62l.838-2.872a2 2 0 0 1 .506-.854z" />`,
  book: `<svg class="lucide lucide-book-open" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M12 7v14" /> <path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z" />`,
  globe: `<svg class="lucide lucide-globe" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <circle cx="12" cy="12" r="10" /> <path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20" /> <path d="M2 12h20" />`,
  lang: `<svg class="lucide lucide-languages" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="m5 8 6 6" /> <path d="m4 14 6-6 2-3" /> <path d="M2 5h12" /> <path d="M7 2h1" /> <path d="m22 22-5-10-5 10" /> <path d="M14 18h6" />`,
  math: `<svg class="lucide lucide-sigma" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M18 7V5a1 1 0 0 0-1-1H6.5a.5.5 0 0 0-.4.8l4.5 6a2 2 0 0 1 0 2.4l-4.5 6a.5.5 0 0 0 .4.8H17a1 1 0 0 0 1-1v-2" />`,
  chem: `<svg class="lucide lucide-flask-conical" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M10 2v7.527a2 2 0 0 1-.211.896L4.72 20.55a1 1 0 0 0 .9 1.45h12.76a1 1 0 0 0 .9-1.45l-5.069-10.127A2 2 0 0 1 14 9.527V2" /> <path d="M8.5 2h7" /> <path d="M7 16h10" />`,
  phys: `<svg class="lucide lucide-atom" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <circle cx="12" cy="12" r="1" /> <path d="M20.2 20.2c2.04-2.03.02-7.36-4.5-11.9-4.54-4.52-9.87-6.54-11.9-4.5-2.04 2.03-.02 7.36 4.5 11.9 4.54 4.52 9.87 6.54 11.9 4.5Z" /> <path d="M15.7 15.7c4.52-4.54 6.54-9.87 4.5-11.9-2.03-2.04-7.36-.02-11.9 4.5-4.52 4.54-6.54 9.87-4.5 11.9 2.03 2.04 7.36.02 11.9-4.5Z" />`,
  bio: `<svg class="lucide lucide-leaf" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.48 19 2c1 2 2 4.18 2 8 0 5.5-4.78 10-10 10Z" /> <path d="M2 21c0-3 1.85-5.36 5.08-6C9.5 14.52 12 13 13 12" />`,
  hist: `<svg class="lucide lucide-landmark" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <line x1="3" x2="21" y1="22" y2="22" /> <line x1="6" x2="6" y1="18" y2="11" /> <line x1="10" x2="10" y1="18" y2="11" /> <line x1="14" x2="14" y1="18" y2="11" /> <line x1="18" x2="18" y1="18" y2="11" /> <polygon points="12 2 20 7 4 7" />`,
  cs: `<svg class="lucide lucide-monitor" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <rect width="20" height="14" x="2" y="3" rx="2" /> <line x1="8" x2="16" y1="21" y2="21" /> <line x1="12" x2="12" y1="17" y2="21" />`,
  people: `<svg class="lucide lucide-users" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" /> <circle cx="9" cy="7" r="4" /> <path d="M22 21v-2a4 4 0 0 0-3-3.87" /> <path d="M16 3.13a4 4 0 0 1 0 7.75" />`,
  lock: `<svg class="lucide lucide-lock" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <rect width="18" height="11" x="3" y="11" rx="2" ry="2" /> <path d="M7 11V7a5 5 0 0 1 10 0v4" />`,
  free: `<svg class="lucide lucide-coffee" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M10 2v2" /> <path d="M14 2v2" /> <path d="M16 8a1 1 0 0 1 1 1v8a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4V9a1 1 0 0 1 1-1h14a4 4 0 1 1 0 8h-1" /> <path d="M6 2v2" />`,
  lesson: `<svg class="lucide lucide-graduation-cap" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M21.42 10.922a1 1 0 0 0-.019-1.838L12.83 5.18a2 2 0 0 0-1.66 0L2.6 9.08a1 1 0 0 0 0 1.832l8.57 3.908a2 2 0 0 0 1.66 0z" /> <path d="M22 10v6" /> <path d="M6 12.5V16a6 3 0 0 0 12 0v-3.5" />`,
  focus: `<svg class="lucide lucide-target" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <circle cx="12" cy="12" r="10" /> <circle cx="12" cy="12" r="6" /> <circle cx="12" cy="12" r="2" />`,
  frog: `<svg class="lucide lucide-flame" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z" />`,
  clock: `<svg class="lucide lucide-clock" xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" > <circle cx="12" cy="12" r="10" /> <polyline points="12 6 12 12 16 14" />`,
};

const Icon = ({ name, size = 18, color = "currentColor", stroke = 2 }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth={stroke} strokeLinecap="round"
       strokeLinejoin="round" dangerouslySetInnerHTML={{ __html: ICON_PATHS[name] || ICON_PATHS.lesson }} />
);

export const updateState = (event, state) => {
  switch (event.type) {
    case "DATA":
      return { ...state, data: event.data, error: "", busy: "" };
    case "ERROR":
      return { ...state, error: event.error, busy: "" };
    case "TINT":
      return { ...state, tint: event.tint, tintError: "" };
    case "TINT_ERROR":
      return { ...state, tintError: event.error };
    case "BUSY":
      return { ...state, busy: event.text };
    case "MOVE":
      return { ...state, offset: event.offset };
    case "PLANS":
      return { ...state, data: { ...state.data, plans: event.plans } };
    case "TOGGLE_PLANS":
      return { ...state, allPlans: !state.allPlans };
    default:
      return state;
  }
};

// ---------- окна macOS для «＋» ----------

const ask = (script) => run(`osascript ${script.map((line) => `-e '${line}'`).join(" ")}`).then((out) => out.trim());

const askText = (title, prompt) =>
  ask([`display dialog "${prompt}" default answer "" with title "${title}" buttons {"Отмена", "Готово"} default button 2`, "text returned of result"]);

const choose = (title, items) =>
  ask([`choose from list {${items.map((i) => `"${i}"`).join(", ")}} with title "${title}" default items {"${items[0]}"}`]).then((out) => {
    if (!out || out === "false") throw new Error("cancel");
    return out;
  });

const KINDS = { Репетитор: "tutor", "Засечка под личные дела": "me", "Доп. урок": "lesson", "Доп. дело": "task" };

const send = (path, body) =>
  fetch(`${BOT}/${path}`, { method: "POST", headers: { "Content-Type": "text/plain" }, body: JSON.stringify(body) }).then((r) => r.json());

const addEvent = async (dispatch) => {
  try {
    const text = await askText("Новое в расписании", "Что и когда? Например: в пятницу 19:00–20:00 китайский");
    if (!text) return;
    const kind = KINDS[await choose("Что это?", Object.keys(KINDS))];
    const once = (await choose("Разово или каждую неделю?", ["Разово", "Каждую неделю"])) === "Разово";
    dispatch({ type: "BUSY", text: "Добавляю…" });
    const res = await send("add", { text, kind, once });
    if (res.error) return dispatch({ type: "ERROR", error: res.error });
    load(dispatch);
  } catch (e) {
    /* нажали «Отмена» — ничего не делаем */
  }
};

const addNote = async (dispatch) => {
  try {
    const text = await askText("Новая заметка", "Что записать? Как сообщение боту — срок можно словами");
    if (!text) return;
    dispatch({ type: "BUSY", text: "Сохраняю…" });
    const res = await send("add", { text, kind: "note" });
    if (res.error) return dispatch({ type: "ERROR", error: res.error });
    load(dispatch);
  } catch (e) {}
};

// «⏰ завтра», перетаскивание планов и настроение
const later = async (dispatch, id) => {
  dispatch({ type: "BUSY", text: "Переношу на завтра…" });
  const res = await send("tomorrow", { id }).catch(() => ({ error: "Нет связи с ботом" }));
  if (res.error) return dispatch({ type: "ERROR", error: res.error });
  load(dispatch);
};

let dragId = "";

const drop = (dispatch, plans, targetId) => {
  if (!dragId || dragId === targetId) return;
  const moving = plans.find((p) => p.id === dragId);
  const rest = plans.filter((p) => p.id !== dragId);
  rest.splice(rest.findIndex((p) => p.id === targetId), 0, moving);
  dragId = "";
  dispatch({ type: "PLANS", plans: rest }); // сразу на экране, потом — боту
  send("order", { ids: rest.map((p) => p.id) }).catch(() => dispatch({ type: "ERROR", error: "Порядок не сохранился — нет связи" }));
};

const rate = async (dispatch, score) => {
  dispatch({ type: "BUSY", text: "Записываю настроение…" });
  const res = await send("mood", { score }).catch(() => ({ error: "Нет связи с ботом" }));
  if (res.error) return dispatch({ type: "ERROR", error: res.error });
  load(dispatch);
};

const close = async (dispatch, id) => {
  dispatch({ type: "BUSY", text: "Закрываю…" });
  const res = await send("done", { id }).catch(() => ({ error: "Нет связи с ботом" }));
  if (res.error) return dispatch({ type: "ERROR", error: res.error });
  load(dispatch);
};

const shift = (dispatch, data, days) => {
  const d = new Date(`${data.date}T12:00:00`);
  d.setDate(d.getDate() + days);
  shownDate = d.toISOString().slice(0, 10);
  load(dispatch);
};

const openLink = (link) => {
  if (/^https:\/\/[^\s'"]+$/.test(link)) run(`open '${link}'`);
};

// ⏱ страница техник (таймер, план дня, матрица…) в браузере; секрет — в #хвосте адреса, бот его присылает в data.focus
const openFocus = (data, item) => {
  if (!data || !data.focus) return;
  const extra = item ? `&task=${item.task || item.id}${item.minutes ? `&min=${item.minutes}&tech=${item.technique}` : ""}` : "&tab=plan";
  openLink(data.focus + extra);
};

// ---------- оформление: палитра «Моего расписания» из Figma ----------

const URGENCY = { fire: ["горит", "#E5534B"], soon: ["скоро", "var(--text)"], later: ["потом", "var(--muted)"] };

export const className = css`
  top: 24px;
  right: 24px;
  width: 760px;
  font-family: "Rubik", "PT Sans", -apple-system, sans-serif;
  color: var(--text);
  -webkit-font-smoothing: antialiased;
`;

const card = css`
  background: var(--glass);
  /* без размытия фона: когда виджет позади окон, macOS не даёт размыть обои, и стекло было то мутным, то прозрачным */
  border: 1px solid var(--line);
  border-radius: 26px;
  box-shadow: 0 12px 40px rgba(0, 0, 0, 0.35);
  padding: 18px 18px 14px;
  display: flex;
  flex-wrap: wrap;
  gap: 18px;
  align-items: flex-start;
  & > .hero {
    flex: 1 1 100%;
  }
  & > section {
    flex: 1;
    min-width: 0;
  }
  & > section + section {
    border-left: 1px solid var(--line);
    padding-left: 18px;
  }
`;
const head = css`
  display: flex;
  align-items: center;
  background: var(--pill);
  border-radius: 8px;
  padding: 6px 10px;
  margin-bottom: 10px;
  h1 {
    font-family: "Rubik", sans-serif;
    font-size: 16px;
    font-weight: 800;
    margin: 0;
    flex: 1;
    letter-spacing: -0.02em;
  }
  small {
    font-size: 11px;
    color: var(--muted);
    margin-right: 8px;
  }
`;
const btn = css`
  border: none;
  background: transparent;
  font-size: 16px;
  cursor: pointer;
  color: var(--text);
  padding: 0 4px;
  &:hover {
    color: var(--accent);
  }
`;
const row = css`
  display: flex;
  gap: 10px;
  margin-bottom: 6px;
  .time {
    width: 42px;
    font-size: 12px;
    font-weight: 700;
    padding-top: 6px;
    text-align: right;
    color: var(--text);
  }
  .box {
    flex: 1;
    border-radius: 6px;
    padding: 5px 9px 6px;
    border: 1px solid;
  }
  .title {
    font-size: 13.5px;
    font-weight: 700;
  }
  .meta {
    font-size: 11px;
    color: var(--box-muted);
  }
  .badge {
    float: right;
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    margin-left: 6px;
  }
  .join {
    float: right;
    font-size: 11px;
    border: 1px solid var(--box-border);
    border-radius: 10px;
    padding: 0 8px;
    cursor: pointer;
    background: transparent;
    color: inherit;
  }
`;
const gap = css`
  margin: 2px 0 8px 52px;
  font-size: 11px;
  color: var(--muted);
  border-left: 2px dashed var(--line);
  padding-left: 8px;
`;
const mood = css`
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 10px;
  font-size: 12px;
  color: var(--muted);
  button {
    border: 1px solid var(--line);
    background: var(--pill);
    color: var(--text);
    border-radius: 12px;
    min-width: 30px;
    padding: 2px 8px;
    font: inherit;
    font-weight: 700;
    cursor: pointer;
  }
  button.on {
    border: 2px solid var(--accent);
    transform: scale(1.12);
  }
`;
const MOODS = ["😣", "😕", "😐", "🙂", "😄"];

const plan = css`
  display: flex;
  gap: 8px;
  padding: 5px 0;
  border-top: 1px solid var(--line);
  .check {
    width: 14px;
    height: 14px;
    border: 1.5px solid var(--text);
    border-radius: 3px;
    margin-top: 2px;
    cursor: pointer;
    flex: none;
    &:hover {
      background: #d5d4ff;
    }
  }
  .t {
    font-size: 13px;
    font-weight: 700;
  }
  .w {
    font-size: 11px;
    color: var(--muted);
  }
  .step {
    display: flex;
    gap: 6px;
    font-size: 12px;
    margin-top: 3px;
  }
  .grip {
    cursor: grab;
    color: var(--muted);
    font-size: 12px;
    margin-top: 1px;
    user-select: none;
  }
  position: relative;
  .later {
    position: absolute;
    right: 0;
    top: 5px;
    font-size: 10px;
    font-weight: 700;
    border: 1px solid var(--line);
    background: var(--pill);
    border-radius: 10px;
    padding: 1px 8px;
    cursor: pointer;
    opacity: 0;
    white-space: nowrap;
  }
  &:hover .later {
    opacity: 1;
  }
  &.over {
    box-shadow: 0 -2px 0 var(--accent);
  }
  .step .check {
    width: 11px;
    height: 11px;
  }
`;
const note = css`
  font-size: 11px;
  color: var(--muted);
  margin-top: 6px;
`;

const minutes = (hhmm) => (hhmm ? Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5)) : 0);
const pause = (m) => (m >= 60 ? `${Math.floor(m / 60)} ч${m % 60 ? ` ${m % 60} мин` : ""}` : `${m} мин`);

const Day = ({ data, dispatch, colors }) => {
  const now = minutes(data.now);
  const nextIndex = data.today ? data.items.findIndex((i) => minutes(i.start) > now) : -1;
  const out = [];
  data.items.forEach((item, k) => {
    const prev = data.items[k - 1];
    if (prev && prev.end && item.start && minutes(item.start) - minutes(prev.end) >= 30) {
      out.push(<div className={gap} key={`gap${k}`}>окно {pause(minutes(item.start) - minutes(prev.end))}</div>);
    }
    const [fill, border, text, muted] = colors[item.kind] || colors.note;
    const current = data.today && item.start && item.end && minutes(item.start) <= now && now < minutes(item.end);
    const meta = [item.end ? `до ${item.end}` : "", item.online ? "онлайн" : "", item.teacher, item.once ? "разово" : ""].filter(Boolean).join(" · ");
    out.push(
      <div className={row} key={k}>
        <div className="time">{item.start || "весь день"}</div>
        {/* тёмная плашка с цветной полоской слева (цвет — тип занятия под оттенок обоев), идущее сейчас — оранжевое */}
        <div className="box" style={{ background: current ? "rgba(242, 153, 74, 0.14)" : "var(--pill)", border: "none",
                                      borderLeft: `3px ${item.kind === "focus" ? "dashed" : "solid"} ${current || item.kind === "focus" ? ACCENT : border}`, borderRadius: 8, color: "var(--text)",
                                      "--box-muted": "var(--muted)", "--box-border": current ? ACCENT : border }}>
          {current && <span className="badge" style={{ color: ACCENT }}>сейчас</span>}
          {k === nextIndex && !current && <span className="badge" style={{ color: muted }}>дальше</span>}
          {item.link && <span className="join" onClick={() => openLink(item.link)}>войти</span>}
          {item.kind === "focus" && <span className="join" title="Таймер по технике" onClick={() => openFocus(data, item)}>▶ начать</span>}
          <div className="title">{item.kind === "focus" && <Icon name={item.icon} size={12} stroke={2.4} />} {item.title}</div>
          {meta && <div className="meta">{meta}</div>}
        </div>
      </div>
    );
  });
  return out.length ? out : <div className={note}>Свободный день 🌿</div>;
};

const Plans = ({ plans, all, dispatch, data }) => {
  const shown = all ? plans : plans.slice(0, 12);
  return (
    <div>
      {shown.map((p) => {
        const [label, color] = URGENCY[p.urgency];
        return (
          <div className={plan} key={p.id} draggable
               onDragStart={() => { dragId = p.id; }}
               onDragOver={(e) => { e.preventDefault(); e.currentTarget.classList.add("over"); }}
               onDragLeave={(e) => e.currentTarget.classList.remove("over")}
               onDrop={(e) => { e.currentTarget.classList.remove("over"); drop(dispatch, plans, p.id); }}>
            <div className="grip" title="Перетащи, чтобы поменять важность">⋮⋮</div>
            <div className="check" title="Закрыть" onClick={() => close(dispatch, p.id)} />
            <div style={{ flex: 1 }}>
              <div className="t">
                {p.title} <span style={{ color, fontSize: 10, fontWeight: 700, textTransform: "uppercase" }}>{label}</span>
                <span className="later" title="Срок — завтра" onClick={() => later(dispatch, p.id)}>⏰ завтра</span>
                <span className="later" style={{ right: 66 }} title="Таймер по технике" onClick={() => openFocus(data, p.steps[0] || p)}>▶</span>
              </div>
              <div className="w">{[p.when && `до ${p.when}`, p.where].filter(Boolean).join(" · ")}</div>
              {p.steps.map((s) => (
                <div className="step" key={s.id}>
                  <div className="check" title="Закрыть" onClick={() => close(dispatch, s.id)} />
                  {s.title}
                </div>
              ))}
            </div>
          </div>
        );
      })}
      {plans.length > 12 && (
        <div className={note} style={{ cursor: "pointer" }} onClick={() => dispatch({ type: "TOGGLE_PLANS" })}>
          {all ? "свернуть" : `ещё ${plans.length - 12}…`}
        </div>
      )}
    </div>
  );
};

// один большой виджет: слева — день, справа — планы
// перетаскивание за ⠿ в левом верхнем углу: двигаем, отпустили — место запомнилось
const startMove = (event, offset, dispatch) => {
  event.preventDefault();
  const start = { x: event.clientX - offset.x, y: event.clientY - offset.y };
  let last = offset;
  const move = (e) => {
    last = { x: e.clientX - start.x, y: e.clientY - start.y };
    dispatch({ type: "MOVE", offset: last });
  };
  const stop = () => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", stop);
    try {
      localStorage.setItem("organizer.offset", JSON.stringify(last));
    } catch (e) {}
    savePosition(last);
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", stop);
};

const handle = css`
  position: absolute;
  top: 6px;
  left: 50%;
  transform: translateX(-50%);
  width: 46px;
  height: 6px;
  border-radius: 3px;
  background: var(--line);
  cursor: grab;
  &:hover {
    background: var(--muted);
  }
`;

// «Следующий урок» — как на примере: значок в оранжевой плитке, название, где, крупное время, когда; справа «Дальше»
const hero = css`
  display: flex;
  gap: 16px;
  .left {
    flex: 1.15;
    min-width: 0;
  }
  .label {
    color: var(--accent);
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    margin: 2px 0 12px;
  }
  .row {
    display: flex;
    align-items: center;
    gap: 14px;
  }
  .tile {
    width: 56px;
    height: 56px;
    border-radius: 16px;
    background: var(--accent);
    color: #1a1a1a;
    display: flex;
    align-items: center;
    justify-content: center;
    box-shadow: 0 0 0 3px rgba(242, 153, 74, 0.25), 0 0 22px rgba(242, 153, 74, 0.35);
    flex: none;
  }
  .name {
    font-size: 19px;
    font-weight: 800;
    line-height: 1.15;
  }
  .place {
    display: inline-block;
    margin-top: 4px;
    font-size: 11px;
    font-weight: 500;
    color: var(--muted);
    background: var(--pill);
    border-radius: 8px;
    padding: 2px 8px;
  }
  .time {
    font-size: 40px;
    font-weight: 800;
    letter-spacing: -0.02em;
    margin-top: 14px;
    line-height: 1;
  }
  .when {
    color: var(--accent);
    font-size: 16px;
    font-weight: 700;
    margin-top: 4px;
  }
  .dots {
    display: flex;
    gap: 6px;
    margin-top: 12px;
  }
  .dots i {
    width: 8px;
    height: 8px;
    border-radius: 4px;
    background: rgba(242, 153, 74, 0.3);
  }
  .dots i.on {
    background: var(--accent);
  }
  .next {
    flex: 1;
    background: var(--accent);
    color: #1a1a1a;
    border-radius: 22px;
    padding: 14px 16px;
    min-width: 0;
  }
  .next .label {
    color: rgba(26, 26, 26, 0.7);
    margin-bottom: 8px;
  }
  .next .item {
    display: flex;
    gap: 10px;
    align-items: flex-start;
    margin-bottom: 9px;
  }
  .next .t {
    font-size: 15px;
    font-weight: 800;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .next .m {
    font-size: 12px;
    font-weight: 500;
    opacity: 0.8;
  }
  .join {
    margin-left: 10px;
    font-size: 11px;
    font-weight: 700;
    border: 1.5px solid var(--accent);
    color: var(--accent);
    border-radius: 10px;
    padding: 1px 9px;
    cursor: pointer;
    vertical-align: middle;
  }
`;

const timeOf = (i) => (i.end ? `${i.start} – ${i.end}` : i.start);

const Hero = ({ next, data }) => {
  if (!next) return <div className={note}>Впереди свободная неделя 🌿</div>;
  const { item } = next;
  return (
    <div className={hero}>
      <div className="left">
        <div className="label">{next.label}</div>
        <div className="row">
          <div className="tile"><Icon name={item.icon} size={28} stroke={2.2} /></div>
          <div style={{ minWidth: 0 }}>
            <div className="name">{item.title}</div>
            {item.place && <span className="place">{item.place}</span>}
          </div>
        </div>
        <div className="time">
          {timeOf(item)}
          {item.link && <span className="join" onClick={() => openLink(item.link)}>войти</span>}
          {item.kind === "focus" && <span className="join" onClick={() => openFocus(data, item)}>▶ начать</span>}
        </div>
        <div className="when">{next.when}</div>
        <div className="dots">
          {Array.from({ length: next.dots.total }).map((_, k) => <i key={k} className={k <= next.dots.index ? "on" : ""} />)}
        </div>
      </div>
      <div className="next">
        <div className="label">Дальше</div>
        {next.after.length ? next.after.map((x, k) => (
          <div className="item" key={k}>
            <Icon name={x.icon} size={18} stroke={2.2} />
            <div style={{ minWidth: 0 }}>
              <div className="t">{x.title}</div>
              <div className="m">{[timeOf(x), x.place].filter(Boolean).join(" · ")}</div>
            </div>
          </div>
        )) : <div className="m" style={{ fontSize: 13, fontWeight: 600 }}>На этот день всё 🎉</div>}
      </div>
    </div>
  );
};

export const render = ({ data, error, busy, allPlans, tint, tintError, offset }, dispatch) => {
  const { dark, ...vars } = theme(tint);
  const colors = palette(tint, dark);
  return (
  <div style={{ ...vars, color: "var(--text)", position: "relative", transform: `translate(${offset.x}px, ${offset.y}px)` }}>
    <style>{"@import url('https://fonts.googleapis.com/css2?family=Rubik:wght@400;500;700;800&family=PT+Sans:wght@400;700&display=swap');"}</style>
    <div className={card} style={{ position: "relative" }}>
      <div className={handle} title="Потяни, чтобы передвинуть виджет" onMouseDown={(e) => startMove(e, offset, dispatch)} />
      <div className="hero">{data ? <Hero next={data.next} data={data} /> : <div className={note}>Загружаю…</div>}</div>
      <section>
        <div className={head}>
          <button className={btn} onClick={() => data && shift(dispatch, data, -1)}>‹</button>
          <h1>{data ? data.title : "Мой день"}</h1>
          {data && data.relative && <small>{data.relative}</small>}
          <button className={btn} onClick={() => data && shift(dispatch, data, 1)}>›</button>
          <button className={btn} title="Добавить в расписание" onClick={() => addEvent(dispatch)}>＋</button>
        </div>
        {data && data.mood && data.mood.ask && (
          <div className={mood}>
            <span>{data.mood.score ? "Настроение сегодня:" : "Как прошёл день?"}</span>
            {MOODS.map((face, k) => (
              <button key={k} className={data.mood.score === k + 1 ? "on" : ""} title={`${k + 1}`} onClick={() => rate(dispatch, k + 1)}>
                {face}
              </button>
            ))}
          </div>
        )}
        {data ? <Day data={data} dispatch={dispatch} colors={colors} /> : <div className={note}>Загружаю…</div>}
        {data && !data.today && (
          <div className={note} style={{ cursor: "pointer" }} onClick={() => { shownDate = ""; load(dispatch); }}>
            ↩︎ к сегодня
          </div>
        )}
      </section>
      <section>
        <div className={head}>
          <h1>Plans</h1>
          {data && <small>{data.plans.length}</small>}
          <button className={btn} title="Техники: таймер, план дня, матрица" onClick={() => openFocus(data)}>⏱</button>
          <button className={btn} title="Новая заметка" onClick={() => addNote(dispatch)}>＋</button>
        </div>
        {data ? <Plans plans={data.plans} all={allPlans} dispatch={dispatch} data={data} /> : null}
        {(busy || error) && <div className={note}>{busy || error}</div>}
        {tintError && <div className={note}>🎨 Цвет под обои: {tintError}</div>}
      </section>
    </div>
  </div>
);
};
