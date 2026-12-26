"""⏱ Техники самоорганизации: автоплан дня (задачи сами встают в свободные окна), страница-таймер с техниками
(помодоро, 52/17, поток, блоки времени, лягушка, Айви Ли, 1-3-5, матрица Эйзенхауэра) и музыка из Spotify.

Страница одна — `/focus` (bot/focus_page.html). Данных в ней нет: она спрашивает `/focus/api/...` и подписывает запрос
  «k <секрет виджета>»   — открыта из виджета (секрет в #хвосте адреса, на сервер в адресе не уходит),
  «tg <initData>»         — открыта кнопкой в Telegram (мини-приложение; подпись проверяется токеном бота).
Работает только для владелицы (как и виджет).

Что хранится в «Служебном» (все — JSON):
  autoplan:<uid>:<дата>   {"made", "blocks": [{"start","end","task","title","minutes","technique","frog"}]}
  focus:frog:<uid>        {"date", "id"}               лягушка дня, выбранная руками
  focus:ivy:<uid>         {"date", "ids"}              метод Айви Ли: до 6 задач на этот день по порядку
  focus:135:<uid>         {"date", "big","mid","small"} 1-3-5
  focus:matrix:<uid>      {id: 1–4}                    матрица Эйзенхауэра
  focus:log:<uid>         [{"d","task","tech","min"}]  сделанные отрезки (последние 300)
  spotify:refresh, spotify:playlist, spotify:nonce     музыка
"""

import base64
from html import escape
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import aiohttp
from aiohttp import web
from telegram import Bot, InlineKeyboardButton as Btn, InlineKeyboardMarkup, WebAppInfo

from . import ai, notion, scheduler, whenparse
from . import config as c

log = logging.getLogger(__name__)

PAGE = Path(__file__).resolve().parent / "focus_page.html"
DAY_START, DAY_END = "09:00", "21:30"  # в эти часы бот ищет окна для задач
GAP = 10  # минут между занятием и задачей и между задачами
MIN_BLOCK = 25
NO_END = 90  # у занятия без времени конца считаем полтора часа
FILL = 0.75  # не больше трёх четвертей свободного времени: остальное — на отдых и непредвиденное
AUTOPLAN_AT = "07:30"
TECH_NAMES = {"pomodoro": "🍅 помодоро", "5217": "⏳ 52/17", "flow": "🌊 поток", "timebox": "🧱 блок", "frog": "🐸 лягушка"}


def _m(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


async def _get(key: str, default):
    raw = await notion.get_value(key)
    try:
        return json.loads(raw) if raw else default
    except json.JSONDecodeError:
        return default


async def _set(key: str, value) -> None:
    await notion.set_value(key, json.dumps(value, ensure_ascii=False))


# ---------- свободные окна ----------


def busy_spans(items: list[dict]) -> list[tuple[int, int]]:
    """Занятое время дня: занятия и события (свободное время и сами задачи автоплана — не занятость).
    «выехать до 15:00» в названии — занято с 15:00."""
    spans = []
    for x in items:
        if not x.get("start") or x.get("kind") == "focus" or "свобод" in x["title"].lower():
            continue
        start = _m(x["start"])
        end = _m(x["end"]) if x.get("end") else start + NO_END
        leave = re.search(r"выехать до (\d{1,2}:\d{2})", " ".join(str(x.get(k) or "") for k in ("title", "teacher")))
        if leave:
            start = min(start, _m(leave.group(1)))
        spans.append((start, max(end, start + 15)))
    return sorted(spans)


def free_windows(busy: list[tuple[int, int]], start: str = DAY_START, end: str = DAY_END, after: int | None = None) -> list[tuple[int, int]]:
    """Окна не короче MIN_BLOCK минут между занятиями (с отступом GAP), в границах дня; after — не раньше (сейчас)."""
    cursor, stop, out = _m(start), _m(end), []
    if after is not None:
        cursor = max(cursor, after)
    for b0, b1 in busy:
        if b0 - GAP - cursor >= MIN_BLOCK:
            out.append((cursor, min(b0 - GAP, stop)))
        cursor = max(cursor, b1 + GAP)
        if cursor >= stop:
            break
    if stop - cursor >= MIN_BLOCK:
        out.append((cursor, stop))
    return [(a, b) for a, b in out if b - a >= MIN_BLOCK]


# ---------- задачи ----------


async def tasks(uid: int, today: date, until: date | None = None) -> list[dict]:
    """Что можно делать: открытые задачи по важности (как в виджете); у большой задачи с шагами — её ближайший шаг
    (с until — ещё и все шаги со сроком до этого дня: план на период). "due" — срок датой ГГГГ-ММ-ДД или ""."""
    from . import widget  # виджет сам показывает блоки автоплана — импорт здесь, чтобы не было круга

    notes = await notion.open_notes(uid)
    order = [p["id"] for p in await widget.plans(uid, today)]
    out = []
    for pid in order:
        n = next((x for x in notes if x["id"] == pid), None)
        if not n:
            continue
        steps = sorted((k for k in notes if k.get("parent_id") == pid), key=lambda k: (k.get("when") or "9999", k.get("created_at") or ""))
        picks = [steps[0], *[k for k in steps[1:] if until and k.get("when") and k["when"][:10] <= until.isoformat()]] if steps else [n]
        for pick in picks:
            when, urgency = whenparse.urgency(pick["when"], today) if pick.get("when") else ("", "later")
            out.append({"id": pick["id"], "title": pick["title"], "parent": n["title"] if steps else "", "when": when, "urgency": urgency,
                        "due": (pick.get("when") or "")[:10], "steps": [{"id": k["id"], "title": k["title"]} for k in steps]})  # fmt: skip
    # срочность ближайшего шага важнее порядка в виджете; внутри одной срочности — как она расставила
    rank = {"fire": 0, "soon": 1, "later": 2}
    return sorted(out, key=lambda t: rank[t["urgency"]])


# ---------- автоплан ----------


def place(chosen: list[tuple[dict, int]], windows: list[tuple[int, int]], frog_id: str | None = None, fill: float = FILL) -> list[dict]:
    """Раскладывает задачи (по порядку) в окна: каждая — в первое окно, где хватает места (короче — если окно меньше,
    но не меньше MIN_BLOCK), между задачами GAP минут. Не больше FILL свободного времени."""
    free = sum(b - a for a, b in windows)
    room = [list(w) for w in windows]
    used, blocks = 0, []
    for task, minutes in chosen:
        # первое окно, где задача помещается целиком; если такого нет — самое большое (не меньше MIN_BLOCK)
        fits = [w for w in room if w[1] - w[0] >= minutes]
        w = fits[0] if fits else max(room, key=lambda x: x[1] - x[0], default=None)
        if not w or w[1] - w[0] < MIN_BLOCK:
            continue
        length = min(minutes, w[1] - w[0])
        if used + length > free * fill and blocks:
            break
        frog = task["id"] == frog_id
        blocks.append({"start": _hm(w[0]), "end": _hm(w[0] + length), "task": task["id"], "title": task["title"],
                       "minutes": length, "frog": frog,
                       "technique": "frog" if frog else "pomodoro" if length <= 60 else "5217"})  # fmt: skip
        if frog:  # лягушка — первое дело дня: всё остальное только после неё
            for x in room:
                if x[0] < w[0]:
                    x[1] = x[0] if x[1] <= w[0] else x[1]
        w[0] += length + GAP
        used += length
    return sorted(blocks, key=lambda b: b["start"])


async def make_plan(uid: int, day: date, now: datetime | None = None) -> dict:
    """Автоплан дня: свободные окна «Моего расписания» и общего расписания + задачи; порядок и длительность —
    по выбору владелицы (Айви Ли, 1-3-5, лягушка, матрица), иначе — ИИ (без ИИ — по важности по 50 минут)."""
    from . import widget

    today = now.date() if now else day
    items = await widget.day_items(uid, day, with_plan=False)
    after = None
    if now and day == now.date():
        after = (now.hour * 60 + now.minute + GAP + 4) // 5 * 5
    windows = free_windows(busy_spans(items), after=after)
    all_tasks = await tasks(uid, today)
    matrix = await _get(f"focus:matrix:{uid}", {})
    todo = [t for t in all_tasks if matrix.get(t["id"]) != 4]  # «не срочно и не важно» в день не ставим
    todo.sort(key=lambda t: {1: 0, 2: 1, 3: 2}.get(matrix.get(t["id"]), 1) if matrix else 0)
    by_id = {t["id"]: t for t in all_tasks}
    frog = await _get(f"focus:frog:{uid}", {})
    frog_id = frog.get("id") if frog.get("date") == day.isoformat() and frog.get("id") in by_id else None
    ivy = await _get(f"focus:ivy:{uid}", {})
    ott = await _get(f"focus:135:{uid}", {})
    chosen: list[tuple[dict, int]] = []
    draft = await _get(f"autoplan_draft:{uid}", {})
    planned = (draft.get("days") or {}).get(day.isoformat()) if draft.get("approved") else None
    if planned:
        # день из плана на период, который она одобрила: те же задачи, время — заново по окнам
        open_ids = {x["id"] for p in await widget.plans(uid, today) for x in [p, *p["steps"]]}
        chosen = [({"id": e["task"], "title": e["title"]}, e["minutes"]) for e in planned if e["task"] in open_ids]
        planned = planned if chosen else None  # все задачи дня уже закрыты или удалены — решаем заново
    if planned:
        frog_id = frog_id or chosen[0][0]["id"]
        source = "твой план на период"
    elif ott.get("date") == day.isoformat():
        chosen = [(by_id[i], 90) for i in ott.get("big", []) if i in by_id] + [(by_id[i], 45) for i in ott.get("mid", []) if i in by_id]
        small = [by_id[i] for i in ott.get("small", []) if i in by_id]
        if small:
            chosen.append(({"id": small[0]["id"], "title": "5 мелких: " + ", ".join(s["title"] for s in small)[:180]}, 30))
        source = "1-3-5"
    elif ivy.get("date") == day.isoformat():
        chosen = [(by_id[i], 50) for i in ivy.get("ids", []) if i in by_id]
        source = "Айви Ли"
    else:
        source = "ИИ"
        if todo and windows:
            try:
                picked = await ai.plan_day(f"{day:%d.%m}", [(t["title"], t["when"], t["urgency"]) for t in todo],
                                           [f"{_hm(a)}–{_hm(b)}" for a, b in windows], sum(b - a for a, b in windows))  # fmt: skip
                chosen = [(todo[k], minutes) for k, minutes in picked["plan"] if 0 <= k < len(todo)]
                if not frog_id and picked["frog"] is not None:
                    frog_id = todo[picked["frog"]]["id"]
            except Exception:
                log.exception("ai plan failed")
            if not chosen:
                source = "по важности"
                chosen = [(t, 50) for t in todo]
                frog_id = frog_id or next((t["id"] for t in todo if t["urgency"] == "fire"), None)
    if frog_id:
        chosen.sort(key=lambda x: x[0]["id"] != frog_id)  # лягушка — первой
    blocks = place(chosen, windows, frog_id, fill=1.0 if planned else FILL)
    plan = {"made": datetime.now().isoformat(timespec="minutes"), "source": source, "blocks": blocks,
            "windows": [f"{_hm(a)}–{_hm(b)}" for a, b in windows]}  # fmt: skip
    await _set(f"autoplan:{uid}:{day.isoformat()}", plan)
    return plan


async def day_plan(uid: int, day: date) -> list[dict]:
    """Блоки автоплана на день (без задач, которые уже закрыты). Дальше PERIOD_MAX дней плана не бывает —
    такие дни Notion не спрашиваем."""
    if not -1 <= (day - date.today()).days <= PERIOD_MAX:
        return []
    plan = await _get(f"autoplan:{uid}:{day.isoformat()}", {})
    blocks = plan.get("blocks") or []
    if not blocks:
        return []
    from . import widget

    # открытые задачи — из кэша планов виджета (не спрашиваем Notion на каждое обновление виджета)
    open_ids = {x["id"] for p in await widget.plans(uid, day) for x in [p, *p["steps"]]}
    return [b for b in blocks if b["task"] in open_ids]


def plan_text(plan: dict, day: date, today: date) -> str:
    when = {0: "сегодня", 1: "завтра"}.get((day - today).days, f"{day:%d.%m}")
    if not plan["blocks"]:
        return f"🧠 На {when} свободных окон для задач не нашла (или задач нет)." + (
            f"\nОкна: {', '.join(plan['windows'])}" if plan.get("windows") else "")
    lines = [f"🧠 Вставила задачи в свободные окна на {when}:", ""]
    for b in plan["blocks"]:
        lines.append(f"{b['start']}–{b['end']} {'🐸' if b['frog'] else '🎯'} {b['title']} · {TECH_NAMES.get(b['technique'], '')}")
    lines += ["", f"Порядок: {plan.get('source', 'ИИ')}. Лягушка 🐸 — первой. Закрытые задачи из плана пропадают сами."]
    return "\n".join(lines)


def page_url(fragment: dict | None = None) -> str:
    base = f"{(c.WEBHOOK_BASE or 'http://localhost:8080').rstrip('/')}/focus"
    return base + (("#" + urlencode(fragment)) if fragment else "")


def plan_markup(day: date, blocks: list[dict]) -> InlineKeyboardMarkup:
    rows = [[Btn(f"▶️ {b['start']} {b['title'][:28]}", web_app=WebAppInfo(page_url({"task": b["task"], "min": b["minutes"], "tech": b["technique"]})))]
            for b in blocks[:5]]  # fmt: skip
    rows.append([Btn("⏱ Все техники", web_app=WebAppInfo(page_url())), Btn("🔄 Переставить", callback_data=f"ap:redo:{day.isoformat()}")])
    return InlineKeyboardMarkup(rows)


# ---------- 🗓 план на период: сначала по дням (черновик), она правит и одобряет — потом по времени ----------
# autoplan_draft:<uid> {"start","end","approved","order": [id…], "est": {id: мин}, "days": {дата: [{"task","title","minutes"}]},
#                       "late": [{"task","title","due"}], "over": [{"task","title","minutes"}]}
# focus:prio:<uid>  {id: "later"} — «можно позже»; focus:est:<uid> {id: минуты} — её оценка вместо ИИ.

PERIOD_MAX = 14
DAY_CAP = 180  # больше трёх часов одной задачи в день не ставим — большая растягивается на несколько дней
DEFAULT_EST = 60
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def _dur(m: int) -> str:
    return f"{m // 60} ч {m % 60} мин".replace(" 0 мин", "") if m >= 60 else f"{m} мин"


def spread(todo: list[dict], est: dict[str, int], caps: dict[str, int], later: set[str], end: str) -> dict:
    """Раскладывает задачи по дням: сначала со сроком (раньше срок — раньше), потом без срока, «можно позже» — в конце.
    Задача кусками от MIN_BLOCK минут, не больше DAY_CAP в день; к сроку не влезла — в «late» (и дальше по дням)."""
    days = sorted(caps)
    left = dict(caps)
    plan: dict[str, list[dict]] = {d: [] for d in days}
    late, over = [], []
    order = sorted(todo, key=lambda t: (t["id"] in later, t["due"] or "9999"))
    for t in order:
        need = est.get(t["id"], DEFAULT_EST)
        deadline = min(t["due"] or end, end) if t["id"] not in later else end
        for d in days:
            if need <= 0:
                break
            if d > deadline and days[0] <= t["due"] <= end and not any(x["task"] == t["id"] for x in late):
                late.append({"task": t["id"], "title": t["title"], "due": t["due"]})
            chunk = min(need, left[d], DAY_CAP)
            if chunk < min(MIN_BLOCK, need):
                continue
            plan[d].append({"task": t["id"], "title": t["title"], "minutes": chunk})
            left[d] -= chunk
            need -= chunk
        if need > 0:
            over.append({"task": t["id"], "title": t["title"], "minutes": need})
            if t["due"] and days[0] <= t["due"] <= end and not any(x["task"] == t["id"] for x in late):
                late.append({"task": t["id"], "title": t["title"], "due": t["due"]})
    return {"days": plan, "late": late, "over": over}


async def capacities(uid: int, start: date, end: date, now: datetime | None) -> dict[str, int]:
    """Сколько минут под задачи в каждый день периода: свободные окна × FILL."""
    from . import widget

    caps, d = {}, start
    while d <= end:
        after = (now.hour * 60 + now.minute + GAP + 4) // 5 * 5 if now and d == now.date() else None
        windows = free_windows(busy_spans(await widget.day_items(uid, d, with_plan=False)), after=after)
        caps[d.isoformat()] = int(sum(b - a for a, b in windows) * FILL)
        d += timedelta(days=1)
    return caps


async def make_draft(uid: int, start: date, end: date, now: datetime | None = None, keep_est: dict | None = None) -> dict:
    """Черновик плана на период. Оценки времени: её (focus:est) → прошлые оценки черновика → ИИ → DEFAULT_EST."""
    today = now.date() if now else start
    todo = await tasks(uid, today, until=end)
    matrix = await _get(f"focus:matrix:{uid}", {})
    prio = await _get(f"focus:prio:{uid}", {})
    later = {i for i, v in prio.items() if v == "later"} | {i for i, q in matrix.items() if q == 4}
    mine = await _get(f"focus:est:{uid}", {})
    est = {**(keep_est or {}), **mine}
    unknown = [t for t in todo if t["id"] not in est]
    if unknown:
        try:
            guessed = await ai.estimate([(t["title"], t["parent"]) for t in unknown])
            est.update({unknown[k]["id"]: m for k, m in guessed.items()})
        except Exception:
            log.exception("ai estimate failed")
    est = {t["id"]: est.get(t["id"], DEFAULT_EST) for t in todo}
    caps = await capacities(uid, start, end, now)
    draft = {"start": start.isoformat(), "end": end.isoformat(), "approved": False, "caps": caps,
             "order": [t["id"] for t in todo], "titles": {t["id"]: t["title"] for t in todo},
             "dues": {t["id"]: t["due"] for t in todo}, "later": sorted(later & set(est)), "est": est,
             **spread(todo, est, caps, later, end.isoformat())}  # fmt: skip
    await _set(f"autoplan_draft:{uid}", draft)
    return draft


def _day_label(iso: str, today: date) -> str:
    d = date.fromisoformat(iso)
    rel = {0: "сегодня", 1: "завтра"}.get((d - today).days)
    return f"{WD[d.weekday()]} {d:%d.%m}" + (f" ({rel})" if rel else "")


def draft_text(draft: dict, today: date) -> str:
    start, end = date.fromisoformat(draft["start"]), date.fromisoformat(draft["end"])
    head = _day_label(draft["start"], today) if start == end else f"{start:%d.%m}–{end:%d.%m}"
    lines = [f"🗓 Как я хочу расставить задачи на {head}:", ""]
    for d, entries in draft["days"].items():
        cap = draft["caps"].get(d, 0)
        used = sum(e["minutes"] for e in entries)
        lines.append(f"<b>{_day_label(d, today)}</b> · {_dur(used)} из {_dur(cap)}" if cap else f"<b>{_day_label(d, today)}</b> · окон нет")
        for e in entries:
            due = draft["dues"].get(e["task"]) or ""
            mark = (" ⏭" if e["task"] in draft.get("later", []) else
                    f" · 🔥 просрочено ({date.fromisoformat(due):%d.%m})" if due and due < draft["start"] else
                    f" · срок {date.fromisoformat(due):%d.%m}" if due else "")  # fmt: skip
            lines.append(f"  • {escape(e['title'])} — {_dur(e['minutes'])}{mark}")
        lines.append("")
    if draft["late"]:
        lines.append("⚠️ К сроку не успеваю: " + "; ".join(f"{escape(x['title'])} (срок {date.fromisoformat(x['due']):%d.%m})" for x in draft["late"]))
    if draft["over"]:
        lines.append("📦 Не влезло в период: " + "; ".join(f"{escape(x['title'])} — ещё {_dur(x['minutes'])}" for x in draft["over"]))
    lines += ["", "Нормально? «✏️ Поправить» — срок, «можно позже» или сколько времени нужно."]
    return "\n".join(lines).strip()


def draft_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [Btn("✅ Нормально — расставь по времени", callback_data="ap:ok")],
        [Btn("✏️ Поправить задачу", callback_data="ap:ed"), Btn("📅 Другой период", callback_data="ap:per")],
    ])  # fmt: skip


def period_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [Btn("Сегодня", callback_data="ap:p:0:1"), Btn("Завтра", callback_data="ap:p:1:1"), Btn("3 дня", callback_data="ap:p:0:3")],
        [Btn("Неделя", callback_data="ap:p:0:7"), Btn("2 недели", callback_data="ap:p:0:14"), Btn("📅 До даты…", callback_data="ap:until")],
    ])  # fmt: skip


def edit_markup(draft: dict) -> InlineKeyboardMarkup:
    rows = [[Btn(f"{'⏭ ' if i in draft.get('later', []) else ''}{draft['titles'][i][:40]} · {_dur(draft['est'][i])}", callback_data=f"ap:t:{n}")]
            for n, i in enumerate(draft["order"][:24])]  # fmt: skip
    rows.append([Btn("↩️ К плану", callback_data="ap:back")])
    return InlineKeyboardMarkup(rows)


def task_card(draft: dict, n: int, today: date) -> tuple[str, InlineKeyboardMarkup]:
    i = draft["order"][n]
    due = draft["dues"].get(i) or ""
    later = i in draft.get("later", [])
    text = (f"✏️ <b>{escape(draft['titles'][i])}</b>\nСрок: {f'{date.fromisoformat(due):%d.%m}' if due else 'нет'} · "
            f"нужно времени: {_dur(draft['est'][i])}" + (" · ⏭ можно позже" if later else "") +
            "\n\nСрок ставлю в Notion по-настоящему (напоминания тоже по нему).")  # fmt: skip
    kb = InlineKeyboardMarkup([
        [Btn("📌 Срок сегодня", callback_data=f"ap:s:{n}:0"), Btn("📌 Завтра", callback_data=f"ap:s:{n}:1"), Btn("📅 Свой срок", callback_data=f"ap:s:{n}:d")],
        [Btn("↩️ Обычная важность" if later else "⏭ Можно позже — не самая важная", callback_data=f"ap:s:{n}:{'n' if later else 'l'}")]
        + ([Btn("✖ Без срока", callback_data=f"ap:s:{n}:x")] if due else []),
        [Btn(f"⏱ {_dur(m)}", callback_data=f"ap:m:{n}:{m}") for m in (30, 60, 120, 240)],
        [Btn("↩️ К плану", callback_data="ap:back")],
    ])  # fmt: skip
    return text, kb


async def set_task(uid: int, task_id: str, action: str, today: date, when: str | None = None) -> None:
    """Правка задачи из черновика: срок (настоящий, в Notion), «можно позже», сколько минут нужно."""
    if action in ("0", "1"):
        await notion.set_when(task_id, (today + timedelta(days=int(action))).isoformat())
    elif action == "date" and when:
        await notion.set_when(task_id, when)
    elif action == "x":
        await notion.set_when(task_id, None)
    elif action in ("l", "n"):
        prio = await _get(f"focus:prio:{uid}", {})
        if action == "l":
            prio[task_id] = "later"
        else:
            prio.pop(task_id, None)
        await _set(f"focus:prio:{uid}", prio)
    elif action.isdigit():
        mine = await _get(f"focus:est:{uid}", {})
        mine[task_id] = int(action)
        await _set(f"focus:est:{uid}", mine)
    from . import widget

    widget._plans_cache.pop(uid, None)


async def approve(uid: int, now: datetime) -> list[tuple[date, dict]]:
    """Она одобрила черновик: каждый день периода — по времени в окнах (make_plan берёт задачи из черновика)."""
    draft = await _get(f"autoplan_draft:{uid}", {})
    draft["approved"] = True
    await _set(f"autoplan_draft:{uid}", draft)
    out = []
    for d in draft.get("days") or {}:
        day = date.fromisoformat(d)
        out.append((day, await make_plan(uid, day, now if day == now.date() else None)))
    return out


def approved_text(plans: list[tuple[date, dict]], today: date) -> str:
    lines = ["✅ Расставила по времени:", ""]
    for day, plan in plans:
        if not plan["blocks"]:
            continue
        lines.append(f"<b>{_day_label(day.isoformat(), today)}</b>")
        lines += [f"  {b['start']}–{b['end']} {'🐸' if b['frog'] else '🎯'} {escape(b['title'])}" for b in plan["blocks"]]
        lines.append("")
    lines.append("Каждое утро пришлю день заново (если расписание поменялось — время подстроится). Задачи — в виджете с «▶ начать».")
    return "\n".join(lines)


def _autoplan_due(now: datetime, settings: dict) -> str | None:
    at = settings.get("autoplan") or ""
    # только утром: если бот проснулся днём или вечером, план не прилетает внезапно (можно /autoplan)
    return now.date().isoformat() if at and at <= f"{now:%H:%M}" < "12:00" else None


async def _autoplan_run(bot: Bot, uid: int, now: datetime) -> str:
    if uid != c.OWNER_ID:
        return "только владелице"
    plan = await make_plan(uid, now.date(), now)
    if not plan["blocks"]:
        return "окон или задач нет"
    await bot.send_message(uid, plan_text(plan, now.date(), now.date()), reply_markup=plan_markup(now.date(), plan["blocks"]))
    return f"автоплан: {len(plan['blocks'])} задач"


scheduler.JOBS.append(scheduler.Job("autoplan", _autoplan_due, _autoplan_run))


# ---------- отрезки и статистика ----------


async def log_session(uid: int, task: str, tech: str, minutes: int, today: date) -> dict:
    entries = await _get(f"focus:log:{uid}", [])
    entries.append({"d": today.isoformat(), "task": task, "tech": tech, "min": int(minutes)})
    await _set(f"focus:log:{uid}", entries[-300:])
    return stats(entries, today, task)


def stats(entries: list[dict], today: date, task: str = "") -> dict:
    todays = [e for e in entries if e["d"] == today.isoformat()]
    flows = [e["min"] for e in entries if e["tech"] == "flow"][-10:]
    return {
        "today_rounds": len(todays), "today_minutes": sum(e["min"] for e in todays),
        "task_rounds": sum(1 for e in entries if task and e["task"] == task),
        "flow_avg": round(sum(flows) / len(flows)) if flows else None,
    }  # fmt: skip


# ---------- 🎵 Spotify: таймер управляет приложением Spotify (нужен Premium) ----------
# Ключи приложения Spotify — только в переменных Render: SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET.
# Вход: /spotify в боте → кнопка с одноразовой ссылкой (15 минут) → Spotify → /spotify/callback → refresh-токен в «Служебном».

SPOTIFY_ACCOUNTS = "https://accounts.spotify.com"
SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_SCOPES = "user-modify-playback-state user-read-playback-state"
_token: list = []  # [access_token, истекает_в]


class MusicError(RuntimeError):
    pass


def spotify_ready() -> bool:
    return bool(c.env("SPOTIFY_CLIENT_ID") and c.env("SPOTIFY_CLIENT_SECRET"))


def redirect_uri() -> str:
    return f"{(c.WEBHOOK_BASE or 'http://localhost:8080').rstrip('/')}/spotify/callback"


def playlist_uri(text: str) -> str | None:
    m = re.search(r"(?:playlist[/:])([A-Za-z0-9]{10,40})", text or "")
    return f"spotify:playlist:{m.group(1)}" if m else None


async def login_link() -> str:
    nonce = secrets.token_urlsafe(16)
    await notion.set_value("spotify:nonce", json.dumps({"n": nonce, "until": time.time() + 900}))
    return f"{(c.WEBHOOK_BASE or '').rstrip('/')}/spotify/login?n={nonce}"


async def _http(method: str, url: str, **kw) -> tuple[int, dict]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        async with s.request(method, url, **kw) as r:
            text = await r.text()
            try:
                return r.status, json.loads(text) if text else {}
            except json.JSONDecodeError:
                return r.status, {"raw": text[:200]}


def _basic() -> dict:
    raw = f"{c.env('SPOTIFY_CLIENT_ID')}:{c.env('SPOTIFY_CLIENT_SECRET')}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode()}


async def _exchange(code: str) -> None:
    status, data = await _http("POST", f"{SPOTIFY_ACCOUNTS}/api/token", headers=_basic(),
                               data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()})  # fmt: skip
    if status != 200 or not data.get("refresh_token"):
        raise MusicError(f"Spotify не выдал доступ: {data}")
    await notion.set_value("spotify:refresh", data["refresh_token"])
    _token[:] = [data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 60]


async def _access() -> str:
    if _token and _token[1] > time.time():
        return _token[0]
    refresh = await notion.get_value("spotify:refresh")
    if not refresh or not spotify_ready():
        raise MusicError("Spotify не подключён: /spotify в боте.")
    status, data = await _http("POST", f"{SPOTIFY_ACCOUNTS}/api/token", headers=_basic(),
                               data={"grant_type": "refresh_token", "refresh_token": refresh})  # fmt: skip
    if status != 200:
        raise MusicError("Spotify отозвал доступ — подключи заново: /spotify.")
    if data.get("refresh_token"):
        await notion.set_value("spotify:refresh", data["refresh_token"])
    _token[:] = [data["access_token"], time.time() + int(data.get("expires_in", 3600)) - 60]
    return _token[0]


async def _api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {await _access()}"}
    return await _http(method, f"{SPOTIFY_API}{path}", headers=headers, **({"json": body} if body is not None else {}))


async def music(action: str) -> str:
    """play — играет её плейлист (если он уже играл — продолжает с того же места), pause — пауза."""
    if action == "pause":
        status, _ = await _api("PUT", "/me/player/pause")
        return "пауза" if status in (200, 202, 204, 403, 404) else f"Spotify ответил {status}"
    playlist = await notion.get_value("spotify:playlist")
    status, player = await _api("GET", "/me/player")
    same = status == 200 and (player.get("context") or {}).get("uri") == playlist
    body = None if same or not playlist else {"context_uri": playlist}
    status, data = await _api("PUT", "/me/player/play", body)
    if status == 404:  # нет активного устройства — включаем на первом, где открыт Spotify
        _, devices = await _api("GET", "/me/player/devices")
        device = next(iter(devices.get("devices") or []), None)
        if not device:
            raise MusicError("Открой Spotify на Mac или телефоне — и нажми ещё раз.")
        status, data = await _api("PUT", f"/me/player/play?device_id={device['id']}", body or ({"context_uri": playlist} if playlist else {}))
    if status == 403:
        raise MusicError("Spotify разрешает управлять музыкой только с Premium.")
    if status not in (200, 202, 204):
        raise MusicError(f"Spotify ответил {status}: {str(data)[:120]}")
    return "играет"


# ---------- вход на страницу ----------


def check_init_data(init_data: str, token: str | None = None, max_age: int = 7 * 86400) -> int | None:
    """Подпись Telegram мини-приложения: id человека, если подпись верна и не старше недели."""
    pairs = dict(parse_qsl(init_data or "", keep_blank_values=True))
    got = pairs.pop("hash", "")
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    key = hmac.new(b"WebAppData", (token or c.TELEGRAM_TOKEN).encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
        return None
    if time.time() - int(pairs.get("auth_date") or 0) > max_age:
        return None
    try:
        return int(json.loads(pairs.get("user") or "{}").get("id"))
    except (TypeError, ValueError):
        return None


async def authorized(request: web.Request) -> bool:
    from . import widget

    auth = request.headers.get("X-Auth", "")
    kind, _, value = auth.partition(" ")
    if kind == "k":
        return bool(value) and secrets.compare_digest(value, await widget.secret())
    if kind == "tg":
        return check_init_data(value) == c.OWNER_ID
    return False


async def data(uid: int, now: datetime) -> dict:
    today = now.date()
    all_tasks = await tasks(uid, today)
    entries = await _get(f"focus:log:{uid}", [])
    frog = await _get(f"focus:frog:{uid}", {})
    ivy = await _get(f"focus:ivy:{uid}", {})
    ott = await _get(f"focus:135:{uid}", {})
    blocks = await day_plan(uid, today)
    return {
        "today": today.isoformat(), "now": f"{now:%H:%M}", "tasks": all_tasks, "plan": blocks,
        "frog": frog.get("id") if frog.get("date") == today.isoformat() else next((b["task"] for b in blocks if b["frog"]), None),
        "ivy": ivy.get("ids", []) if ivy.get("date") in (today.isoformat(), (today + timedelta(days=1)).isoformat()) else [],
        "ivy_date": ivy.get("date"), "ott": ott if ott.get("date") == today.isoformat() else {},
        "matrix": await _get(f"focus:matrix:{uid}", {}), "stats": stats(entries, today),
        "music": {"ready": spotify_ready(), "connected": bool(await notion.get_value("spotify:refresh")),
                  "playlist": bool(await notion.get_value("spotify:playlist"))},
    }  # fmt: skip


def routes(bot: Bot) -> list:
    uid = c.OWNER_ID

    def reply(payload: dict, status: int = 200) -> web.Response:
        return web.json_response(payload, status=status, dumps=lambda x: json.dumps(x, ensure_ascii=False))

    async def page(_: web.Request) -> web.Response:
        return web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})  # fmt: skip

    async def now_local() -> datetime:
        return scheduler.local_now(await scheduler.get_settings(uid))

    async def get_data(request: web.Request) -> web.Response:
        if not await authorized(request):
            return reply({"error": "нет доступа"}, 403)
        try:
            return reply(await data(uid, await now_local()))
        except Exception as e:
            log.exception("focus data failed")
            return reply({"error": str(e)[:300]}, 500)

    async def post(request: web.Request) -> web.Response:
        if not await authorized(request):
            return reply({"error": "нет доступа"}, 403)
        action = request.match_info["action"]
        try:
            body = json.loads(await request.text() or "{}")
        except json.JSONDecodeError:
            body = {}
        body = body if isinstance(body, dict) else {}
        now = await now_local()
        today = now.date()
        ids = lambda key, n=50: [str(x) for x in body.get(key) or [] if str(x).isalnum()][:n]  # noqa: E731
        try:
            if action == "log":
                return reply({"ok": True, "stats": await log_session(uid, str(body.get("task") or "")[:40], str(body.get("tech") or "")[:20],
                                                                     max(1, min(300, int(body.get("minutes") or 0))), today)})  # fmt: skip
            if action == "done":
                from . import widget

                page_id = str(body.get("id") or "")
                if not page_id.isalnum():
                    return reply({"error": "нет id"}, 400)
                await widget.done(uid, page_id)
                return reply({"ok": True})
            if action == "frog":
                await _set(f"focus:frog:{uid}", {"date": today.isoformat(), "id": str(body.get("id") or "")})
                return reply({"ok": True})
            if action == "ivy":
                day = today + timedelta(days=1) if body.get("tomorrow") else today
                await _set(f"focus:ivy:{uid}", {"date": day.isoformat(), "ids": ids("ids", 6)})
                return reply({"ok": True, "date": day.isoformat()})
            if action == "ott":
                await _set(f"focus:135:{uid}", {"date": today.isoformat(), "big": ids("big", 1), "mid": ids("mid", 3), "small": ids("small", 5)})
                return reply({"ok": True})
            if action == "matrix":
                clean = {k: int(v) for k, v in (body.get("map") or {}).items() if str(k).isalnum() and str(v) in ("1", "2", "3", "4")}
                await _set(f"focus:matrix:{uid}", clean)
                return reply({"ok": True})
            if action == "matrix_ai":
                all_tasks = await tasks(uid, today)
                quads = await ai.eisenhower(f"{today:%d.%m.%Y}", [(t["title"], t["when"]) for t in all_tasks])
                clean = {all_tasks[k]["id"]: q for k, q in quads.items()}
                await _set(f"focus:matrix:{uid}", clean)
                return reply({"ok": True, "map": clean})
            if action == "replan":
                day = today + timedelta(days=1) if body.get("tomorrow") else today
                plan = await make_plan(uid, day, now)
                return reply({"ok": True, "plan": plan["blocks"], "text": plan_text(plan, day, today)})
            if action == "music":
                return reply({"ok": True, "state": await music("pause" if body.get("action") == "pause" else "play")})
        except MusicError as e:
            return reply({"error": str(e)}, 400)
        except Exception as e:
            log.exception("focus %s failed", action)
            return reply({"error": str(e)[:200]}, 500)
        return reply({"error": "нет такого действия"}, 404)

    async def spotify_login(request: web.Request) -> web.Response:
        stored = await _get("spotify:nonce", {})
        if not spotify_ready() or not stored or request.query.get("n") != stored.get("n") or stored.get("until", 0) < time.time():
            return web.Response(text="Ссылка устарела. Попроси новую в боте: /spotify", status=403)
        state = hashlib.sha256(f"{stored['n']}:{c.secret('spotify')}".encode()).hexdigest()[:32]
        query = urlencode({"client_id": c.env("SPOTIFY_CLIENT_ID"), "response_type": "code", "redirect_uri": redirect_uri(),
                           "scope": SPOTIFY_SCOPES, "state": state})  # fmt: skip
        raise web.HTTPFound(f"{SPOTIFY_ACCOUNTS}/authorize?{query}")

    async def spotify_callback(request: web.Request) -> web.Response:
        stored = await _get("spotify:nonce", {})
        state = hashlib.sha256(f"{stored.get('n', '')}:{c.secret('spotify')}".encode()).hexdigest()[:32]
        if not stored or not secrets.compare_digest(request.query.get("state", ""), state) or not request.query.get("code"):
            return web.Response(text="Не получилось: попроси новую ссылку в боте (/spotify).", status=403)
        await notion.set_value("spotify:nonce", "")
        try:
            await _exchange(request.query["code"])
        except MusicError as e:
            return web.Response(text=str(e), status=400)
        await bot.send_message(uid, "🎵 Spotify подключён. " + ("Плейлист уже есть — таймер будет его включать."
                                    if await notion.get_value("spotify:playlist") else "Пришли ссылку на плейлист: /playlist <ссылка>."))  # fmt: skip
        return web.Response(text="Spotify подключён — можно закрыть эту вкладку и вернуться в Telegram.", content_type="text/plain", charset="utf-8")

    return [
        web.get("/focus", page),
        web.get("/focus/api/data", get_data),
        web.post("/focus/api/{action}", post),
        web.get("/spotify/login", spotify_login),
        web.get("/spotify/callback", spotify_callback),
    ]
