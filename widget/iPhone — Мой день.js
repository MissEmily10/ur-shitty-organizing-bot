// Виджет «Мой день» для iPhone — бесплатное приложение Scriptable (App Store).
// Как поставить: открой Scriptable → «＋» → вставь весь этот текст → назови «Мой день» → на экране «Домой»
// добавь виджет Scriptable (лучше большой) → удерживай его → «Изменить виджет» → Script: «Мой день».
// Большой — сверху «Следующий урок» и «Дальше», снизу планы; средний — только верх; маленький — следующий урок.
// Нажатие открывает бота в Telegram, занятие со ссылкой — вход, план или задача из автоплана — таймер по технике. Адрес бота ниже секретный: не пересылай этот текст.
//
// Оформление — тёмная карточка с оранжевым акцентом. Без сплошных заливок под текстом: в оттенённом и прозрачном
// режимах экрана «Домой» iOS красит всё в один цвет, и текст на залитых плашках пропадает — поэтому рамки, а не заливки.

const BOT = "__BOT_URL__";
const TELEGRAM = "https://t.me/__BOT_USERNAME__";

const ACCENT = new Color("#F2994A");
const TEXT = new Color("#F5F3EF");
const MUTED = new Color("#F5F3EF", 0.55);
const DIM = new Color("#F2994A", 0.3);
const URGENCY = { fire: ["горит", "#E5534B"], soon: ["скоро", "#F2994A"], later: ["потом", "#8A8A95"] };
// значок занятия: ключ от бота → SF Symbol
const SYMBOLS = {
  run: "figure.run", dance: "music.note", pen: "pencil", book: "book", globe: "globe.europe.africa",
  lang: "character.bubble", math: "function", chem: "flask", phys: "atom", bio: "leaf", hist: "building.columns",
  cs: "desktopcomputer", people: "person.2", lock: "lock", free: "cup.and.saucer", lesson: "graduationcap", clock: "clock",
  focus: "target", frog: "flame",
};

async function load() {
  try {
    return await new Request(`${BOT}/day`).loadJSON();
  } catch (e) {
    return null;
  }
}

function text(stack, value, font, color = TEXT, lines = 1) {
  const t = stack.addText(value);
  t.font = font;
  t.textColor = color;
  t.lineLimit = lines;
  t.minimumScaleFactor = 0.7;
  return t;
}

function icon(stack, key, size, color) {
  const sym = SFSymbol.named(SYMBOLS[key] || SYMBOLS.lesson) || SFSymbol.named("graduationcap");
  sym.applyFont(Font.boldSystemFont(size));
  const img = stack.addImage(sym.image);
  img.imageSize = new Size(size, size);
  img.tintColor = color;
  return img;
}

const timeOf = (i) => (i.end ? `${i.start} – ${i.end}` : i.start);
// ⏱ страница техник (таймер по задаче); секрет — в #хвосте адреса, бот присылает его в data.focus
let FOCUS = "";
const focusUrl = (task, x) => FOCUS && `${FOCUS}&task=${task}${x && x.minutes ? `&min=${x.minutes}&tech=${x.technique}` : ""}`;

// «Следующий урок»: подпись, значок в оранжевой рамке, название и где, крупное время, когда, точки дня
function hero(row, next, compact) {
  const left = row.addStack();
  left.layoutVertically();
  text(left, next.label.toUpperCase(), Font.heavyRoundedSystemFont(11), ACCENT);
  left.addSpacer(8);
  const head = left.addStack();
  head.centerAlignContent();
  const tile = head.addStack();
  tile.size = new Size(40, 40);
  tile.cornerRadius = 12;
  tile.borderColor = ACCENT;
  tile.borderWidth = 2;
  tile.centerAlignContent();
  tile.addSpacer();
  icon(tile, next.item.icon, 20, ACCENT);
  tile.addSpacer();
  head.addSpacer(10);
  const name = head.addStack();
  name.layoutVertically();
  text(name, next.item.title, Font.heavyRoundedSystemFont(compact ? 14 : 16), TEXT, 2);
  if (next.item.place) text(name, next.item.place, Font.semiboldRoundedSystemFont(10), MUTED);
  left.addSpacer(8);
  text(left, timeOf(next.item), Font.heavyRoundedSystemFont(compact ? 20 : 24), TEXT);
  text(left, next.when, Font.boldRoundedSystemFont(13), ACCENT);
  left.addSpacer(6);
  const dots = left.addStack();
  for (let k = 0; k < next.dots.total; k++) {
    const dot = dots.addStack();
    dot.size = new Size(6, 6);
    dot.cornerRadius = 3;
    dot.backgroundColor = k <= next.dots.index ? ACCENT : DIM;
    dots.addSpacer(4);
  }
  if (next.item.link) left.url = next.item.link;
  else if (next.item.kind === "focus" && FOCUS) left.url = focusUrl(next.item.task, next.item);
}

// «Дальше»: до трёх следующих занятий в оранжевой рамке
function after(row, next) {
  const box = row.addStack();
  box.layoutVertically();
  box.size = new Size(126, 0);
  box.cornerRadius = 18;
  box.borderColor = ACCENT;
  box.borderWidth = 2;
  box.setPadding(10, 12, 10, 10);
  text(box, "ДАЛЬШЕ", Font.heavyRoundedSystemFont(11), ACCENT);
  box.addSpacer(6);
  if (!next.after.length) text(box, "На этот день всё 🎉", Font.semiboldRoundedSystemFont(12), TEXT, 2);
  next.after.forEach((x) => {
    const line = box.addStack();
    line.topAlignContent();
    if (x.kind === "focus" && FOCUS) line.url = focusUrl(x.task, x);
    icon(line, x.icon, 13, ACCENT);
    line.addSpacer(6);
    const col = line.addStack();
    col.layoutVertically();
    text(col, x.title, Font.heavyRoundedSystemFont(12));
    text(col, [timeOf(x), x.place].filter(Boolean).join(" · "), Font.semiboldRoundedSystemFont(10), MUTED);
    box.addSpacer(5);
  });
  box.addSpacer();
}

function plans(w, list) {
  text(w, "ПЛАНЫ", Font.heavyRoundedSystemFont(11), ACCENT);
  w.addSpacer(6);
  list.slice(0, 7).forEach((p) => {
    const row = w.addStack();
    row.centerAlignContent();
    if (FOCUS) row.url = focusUrl((p.steps[0] || p).id);  // нажатие — таймер по этой задаче
    const [label, color] = URGENCY[p.urgency];
    const dot = row.addStack();
    dot.size = new Size(7, 7);
    dot.cornerRadius = 3.5;
    dot.backgroundColor = new Color(color);
    row.addSpacer(8);
    text(row, p.title, Font.boldRoundedSystemFont(13));
    row.addSpacer(6);
    text(row, p.when ? `до ${p.when}` : label, Font.semiboldRoundedSystemFont(10), p.when ? MUTED : new Color(color));
    row.addSpacer();
    w.addSpacer(7);
  });
}

async function main() {
  const data = await load();
  const family = config.widgetFamily || "large";
  const w = new ListWidget();
  const bg = new LinearGradient();
  bg.colors = [new Color("#1B1A1F"), new Color("#121114")];
  bg.locations = [0, 1];
  w.backgroundGradient = bg;
  w.setPadding(14, 14, 14, 14);
  w.url = TELEGRAM;
  w.refreshAfterDate = new Date(Date.now() + 15 * 60 * 1000);
  if (!data) {
    text(w, "Нет связи с ботом", Font.heavyRoundedSystemFont(14));
    return w;
  }
  FOCUS = data.focus || "";
  if (!data.next) {
    text(w, "Впереди свободная неделя 🌿", Font.heavyRoundedSystemFont(14));
  } else {
    const row = w.addStack();
    hero(row, data.next, family === "small");
    if (family !== "small") {
      row.addSpacer(10);
      after(row, data.next);
    }
  }
  if (family === "large" && data.plans.length) {
    w.addSpacer(14);
    plans(w, data.plans);
  }
  w.addSpacer();
  return w;
}

const widget = await main();
if (config.runsInWidget) Script.setWidget(widget);
else await widget.presentLarge();
Script.complete();
