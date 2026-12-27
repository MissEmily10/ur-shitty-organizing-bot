import asyncio
import hashlib
import io
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from html import escape

from telegram import InlineKeyboardButton as Btn
from aiohttp import web
from telegram import BotCommandScopeChat, ForceReply, InlineKeyboardMarkup, InputMediaPhoto, Message, Update, WebAppInfo
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from . import ai, banners, changes, documents, focus, notes_reset, notion, paper, pdf, schedule, scheduler, studio, styles, team, timetable, weekly, whenparse, widget
from . import config as c
from .markdown import chunks as _chunks, tg_html, to_blocks

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

owner = filters.User(user_id=c.OWNER_ID)
# Владелица + участники, вошедшие по коду приглашения. Список подгружается из Notion при запуске
# и меняется на лету, когда кто-то входит по коду или его убирают.
member = filters.User(user_id=c.OWNER_ID)


def is_owner(uid: int) -> bool:
    return uid == c.OWNER_ID


def is_member(uid: int) -> bool:
    return uid in member.user_ids


async def private_only(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Бот работает только в личных чатах: в группе заметки и разбор увидели бы посторонние.
    Если бота добавили в группу, он из неё выходит."""
    chat = update.effective_chat
    if chat and chat.type != ChatType.PRIVATE:
        if update.callback_query:
            await update.callback_query.answer()
        try:
            await ctx.bot.leave_chat(chat.id)
        except Exception:
            log.info("could not leave chat %s", chat.id)
        raise ApplicationHandlerStop


async def own_page(uid: int, page_id: str) -> dict:
    """Участник может трогать только свои заметки (данные кнопок может подделать модифицированный клиент).
    Владелица — любые: это её Notion."""
    item = await notion.page_info(page_id)
    if is_owner(uid) or item.get("author_id") == uid:
        return item
    raise PermissionError("Это не ваша заметка.")


# ---------- меню ----------

MENU = (
    "Я складываю твои мысли в Notion.\n"
    "✍️ Всё, что не начинается с «/», — заметка: текст, фото, голосовые, документы.\n\n"
    "<b>Все команды по порядку</b>\n\n"
    "🗂 <b>Сферы</b>\n/feed — лента заметок по сферам\n/areas, /addarea — сферы и их описания\n\n"
    "📁 <b>Проекты</b>\n/projects — карточки проектов\n/addproject — новый проект\n\n"
    "🏷 <b>Типы</b>\n/types, /addtype — типы записей (идея, задача…)\n\n"
    "📒 <b>Все заметки</b>\n/notes — список: закрыть, срок, проект, тип\n/razbor — разобрать входящие\n"
    "/tidy — разложить по сферам и проектам\n/overlaps — найти похожие цели\n\n"
    "🤖 <b>ИИ</b>\n/ask — вопрос по заметкам\n/artdirector — разбор референса\n/style — стиль общения\n\n"
    "🗓 <b>Планы</b>\n/schedule — расписание и PDF\n/report — недельный отчёт\n\n"
    "⚙️ /settings — настройки\n"
    "{owner_commands}"
    "🧭 /menu — меню · /start — знакомство · /help вопрос — спросить, как что-то сделать"
)
OWNER_COMMANDS = (
    "👥 <b>Команда</b>: /invite — пригласить · /members — участники · /teamproject — командный проект · "
    "/banners — картинки меню · /timetable — моё расписание уроков\n"
)


MENU_SHORT = (
    "📋 <b>Меню</b>\n"
    "✍️ Пиши, присылай фото, голосовые и документы — всё станет заметкой.\n\n"
    "Выбери раздел 👇"
)


def menu(uid: int, short: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    """short — подпись к картинке-панели (у подписи лимит 1024 символа), полный список команд — кнопкой."""
    rows = [
        [Btn("🗂 Сферы", callback_data="m:s:spheres"), Btn("📁 Проекты", callback_data="m:s:projects")],
        [Btn("🏷 Типы", callback_data="m:s:types"), Btn("📒 Все заметки", callback_data="m:s:notes")],
        [Btn("🤖 ИИ", callback_data="m:s:ai"), Btn("🗓 Планы", callback_data="m:s:plan")],
        [Btn("⚙️ Настройки", callback_data="m:settings"), Btn("🧭 Навигация", callback_data="m:s:help")],
    ]
    if is_owner(uid):
        rows.append([Btn("👥 Команда", callback_data="m:s:team")])
    if short:
        rows.append([Btn("📜 Все команды", callback_data="m:help")])
        return MENU_SHORT, InlineKeyboardMarkup(rows)
    return MENU.format(owner_commands=OWNER_COMMANDS if is_owner(uid) else ""), InlineKeyboardMarkup(rows)

# ---------- 🖼 панель с картинками ----------
# Меню — одно «живое» сообщение: картинка-баннер раздела, подпись и кнопки. Разделы открываются в нём же,
# «↩️ В меню» возвращает главное. Картинки — banners.py; выключается в /settings.

CAPTION_LIMIT = 1000  # у подписи к картинке лимит 1024 символа


def _fits_caption(text: str) -> bool:
    return len(re.sub(r"<[^>]+>", "", text)) <= CAPTION_LIMIT


async def _edit(q, text: str, reply_markup=None, **kwargs):
    """Правит сообщение с кнопкой. У панели-картинки правится подпись; не влезший в подпись текст уходит новым
    сообщением, а у картинки убираются кнопки."""
    if not (q.message and q.message.photo):
        return await q.edit_message_text(text, reply_markup=reply_markup, **kwargs)
    kwargs.pop("disable_web_page_preview", None)
    if _fits_caption(text):
        return await q.edit_message_caption(caption=text, reply_markup=reply_markup, **kwargs)
    await q.edit_message_reply_markup(None)
    return await q.message.reply_text(text, reply_markup=reply_markup, disable_web_page_preview=True, **kwargs)


async def _banners_on(uid: int) -> bool:
    return bool((await scheduler.get_settings(uid)).get("banners"))


def _with_home(kb: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup:
    rows = [list(r) for r in kb.inline_keyboard] if kb else []
    return InlineKeyboardMarkup(rows + [[Btn("↩️ В меню", callback_data="m:home")]])


async def _show(q, uid: int, section: str, text: str, kb: InlineKeyboardMarkup | None, parse_mode=None, home: bool = True) -> None:
    """Открывает раздел в панели: меняет картинку и подпись. Без картинок или с длинным текстом — обычным сообщением."""
    kb = _with_home(kb) if home else kb
    if not (await _banners_on(uid) and _fits_caption(text)):
        if q.message.text and not q.message.photo:
            await _edit(q, text, reply_markup=kb, parse_mode=parse_mode, disable_web_page_preview=True)
        else:
            await q.message.reply_text(text, reply_markup=kb, parse_mode=parse_mode, disable_web_page_preview=True)
        return
    style = (await scheduler.get_settings(uid)).get("style")
    image = await banners.get(section, style)
    if q.message.photo:
        msg = await q.edit_message_media(InputMediaPhoto(image, caption=text, parse_mode=parse_mode), reply_markup=kb)
    else:
        msg = await q.message.reply_photo(image, caption=text, parse_mode=parse_mode, reply_markup=kb)
    banners.remember(section, msg, style)


async def send_menu(message: Message, uid: int) -> None:
    if await _banners_on(uid):
        text, kb = menu(uid, short=True)
        msg = await message.reply_photo(
            await banners.get("menu", style := (await scheduler.get_settings(uid)).get("style")), caption=await styles.wrap(uid, "greeting", text, html=True), reply_markup=kb, parse_mode=ParseMode.HTML
        )
        banners.remember("menu", msg, style)
        return
    text, kb = menu(uid)
    await message.reply_text(await styles.wrap(uid, "greeting", text, html=True), reply_markup=kb, parse_mode=ParseMode.HTML)


async def banners_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    rows = [[Btn(f"🎨 {name}", callback_data=f"bn:{key}")] for key, name in banners.SECTIONS.items()]
    await update.message.reply_text(
        "🖼 Баннеры разделов. Сейчас стоят временные картинки; когда пришлёте дизайн из Figma, они заменятся им.\n"
        "Можно нарисовать баннер ИИ в стиле иконок — выберите раздел:",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def on_banner_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer()
        return
    _, section, *rest = q.data.split(":")
    action = rest[0] if rest else "new"
    try:
        if section not in banners.SECTIONS:
            raise ValueError("Нет такого раздела")
        if action == "ok":
            await banners.save(section, q.message.photo[-1].file_id)
            await q.answer("Баннер сохранён ✓")
            await q.edit_message_reply_markup(None)
            return
        if action == "reset":
            await banners.save(section, None)
            await q.answer("Вернула временную картинку")
            await q.edit_message_reply_markup(None)
            return
        await q.answer()
        status = await q.message.reply_text(f"🎨 Рисую баннер «{banners.SECTIONS[section]}»…")
        try:
            image = await banners.draw(section)
        except Exception as e:
            log.exception("banner failed")
            await status.edit_text(f"🎨 Не получилось нарисовать: {e}"[:4000])
            return
        await status.delete()
        await q.message.reply_photo(
            image,
            caption=f"🖼 Баннер «{banners.SECTIONS[section]}»",
            reply_markup=InlineKeyboardMarkup([
                [Btn("✅ Поставить", callback_data=f"bn:{section}:ok"), Btn("🔄 Другой", callback_data=f"bn:{section}:new")],
                [Btn("↩️ Временная картинка", callback_data=f"bn:{section}:reset")],
            ]),  # fmt: skip
        )
    except Exception as e:
        log.exception("banner button failed")
        await _fail(q, e)


# ---------- 🧭 навигация: разделы, знакомство, подсказки, справка ----------
# Меню — разделы, у каждой кнопки раздела строка пояснения. Знакомство (тур) при первом входе и по /tour.
# Подсказки «❔»: первые HINT_TIMES раз бот сам поясняет шаг, потом только по кнопке «❔».
# callback_data: m:s:<раздел> | tour:<номер> | tour:end | hp:<подсказка>

async def _section(uid: int, name: str) -> tuple[str, list[list[tuple[str, str]]]]:
    """Текст раздела меню (по строке на каждую постоянную кнопку) и кнопки (подпись, callback)."""
    if name == "spheres":
        areas = await notion.spheres()
        buttons = [(a["name"], f"m:sp:{i}") for i, a in enumerate(areas)]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append([("📰 Лента", "fd:all"), ("➕ Новая сфера", "m:areanew")])
        rows.append([("✏️ Описания", "m:areas")])
        return (
            "🗂 <b>Сферы</b> — уровень над проектами: сфера → проекты → заметки.\nНажми сферу: её проекты, лента и заметки.\n\n"
            "📰 <b>Лента</b> — последние заметки по сферам\n➕ <b>Новая сфера</b> — добавить направление\n"
            "✏️ <b>Описания</b> — чем занимаешься в каждой сфере (ИИ это учитывает)",
            rows,
        )
    if name == "types":
        types = await notion.types()
        buttons = [(t, f"nb:t:{i}") for i, t in enumerate(types)]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append([("➕ Новый тип", "m:addtype"), ("⚙️ Управлять", "m:types")])
        return (
            "🏷 <b>Типы</b> — что это за запись: идея, задача, референс…\nНажми тип — покажу заметки этого типа.\n\n"
            "➕ <b>Новый тип</b> — добавить свой\n⚙️ <b>Управлять</b> — список типов" + (", удалить лишние" if is_owner(uid) else ""),
            rows,
        )
    if name == "notes":
        return (
            "📒 <b>Все заметки</b>\n\n"
            "📒 <b>Список</b> — все заметки с фильтрами: закрыть, срок, проект, тип\n"
            "🗂 <b>Разобрать</b> — решить про новые заметки, что это и куда\n"
            "🔥 <b>Горящие дедлайны</b> — просроченное, сегодня и завтра\n"
            "🔗 <b>Похожие цели</b> — найти повторы и объединить\n"
            "🧹 <b>Навести порядок</b> — разложить по сферам и проектам\n"
            "🧽 <b>Перебрать все</b> — по одной, от старых к новым: закрыть, удалить или оставить\n"
            "🖨 <b>Печать</b> — все заметки в PDF A4, вычеркнуть ручкой\n"
            "✂️ <b>Карточки</b> — задача на карточке, разрезать ножницами, по порядку важности\n"
            "✏️ <b>Зачёркнутое</b> — фото распечатки → удалить вычеркнутое\n"
            "📌 <b>Куда писать</b> — новые заметки сразу в проект",
            [[("📒 Список", "nb:a"), ("🗂 Разобрать", "m:razbor")],
             [("🧽 Перебрать все", "sw:st"), ("🔥 Горящие дедлайны", "hd:show")],
             [("🖨 Печать", "pf:make"), ("✂️ Карточки", "pf:cards")],
             [("✏️ Зачёркнутое", "cr:go")],
             [("🔗 Похожие цели", "og:find"), ("🧹 Навести порядок", "td:plan")],
             [("📌 Куда писать", "st:ap")]],
        )  # fmt: skip
    if name == "projects":
        rows = [[("📁 Все проекты", "pl"), ("➕ Новый", "m:add")]]
        text = (
            "📁 <b>Проекты</b> — папки для заметок внутри сфер.\n\n"
            "📁 <b>Все проекты</b> — карточки: описание, сфера, закрыть, иконка, лента, заметки\n"
            "➕ <b>Новый</b> — бот спросит сферу и нарисует иконку"
        )
        if can_create_team(uid):
            text += "\n👥 <b>Командный</b> — проект, куда пишут несколько участников"
            rows.append([("👥 Командный", "m:team")])
        return text, rows
    if name == "ai":
        return (
            "🤖 <b>ИИ</b>\n\n"
            "🔎 <b>Спросить</b> — вопрос по проекту или за период: «что мы решили?»\n"
            "🎨 <b>Арт-директор</b> — разбор фото-референса: палитра, свет, обработка\n"
            "🎭 <b>Стиль</b> — как я с тобой разговариваю\n\n"
            "Про одну заметку — «🤖 Спросить ИИ» в её карточке или в разборе.",
            [[("🔎 Спросить", "m:ask"), ("🎨 Арт-директор", "m:ad")], [("🎭 Стиль", "m:style")]],
        )
    if name == "plan":
        return (
            "🗓 <b>Планы</b>\n\n"
            "🗓 <b>Расписание</b> — обычная неделя словами, календарь в PDF A4\n"
            "📊 <b>Отчёт</b> — настроение и дела за неделю картинкой\n"
            "☀️ <b>Чек-ины</b> — когда днём спрашивать о неразобранном"
            + ("\n🎒 <b>Моё расписание</b> — уроки, звонок за 5 минут до конца урока, PDF" if is_owner(uid) else ""),
            [[("🗓 Расписание", "m:schedule"), ("📊 Отчёт", "m:report")],
             [("☀️ Чек-ины", "st:ci")] + ([("🎒 Моё расписание", "m:tt")] if is_owner(uid) else [])],
        )
    if name == "help":
        return (
            "🧭 <b>Навигация</b>\n\n"
            "🧭 <b>Знакомство</b> — 5 коротких экранов о главном\n"
            "💬 <b>Спросить</b> — напиши вопрос, например «как добавить проект?»\n"
            "📜 <b>Все команды</b> — полный список по разделам",
            [[("🧭 Знакомство", "tour:0"), ("💬 Спросить", "m:helpq")], [("📜 Все команды", "m:help")]],
        )
    if name == "team" and is_owner(uid):
        return (
            "👥 <b>Команда</b>\n\n"
            "🎟 <b>Пригласить</b> — одноразовый код для нового участника\n"
            "👥 <b>Участники</b> — список, их стили, убрать человека\n"
            "👥 <b>Командный проект</b> — заметки вместе с участниками\n"
            "🖼 <b>Баннеры</b> — картинки разделов меню",
            [[("🎟 Пригласить", "m:invite"), ("👥 Участники", "m:members")],
             [("👥 Командный проект", "m:team"), ("🖼 Баннеры", "m:banners")]],
        )  # fmt: skip
    raise PermissionError("Такого раздела нет.")


async def _sphere_view(uid: int, idx: int) -> tuple[str, InlineKeyboardMarkup]:
    areas = await notion.spheres()
    area = areas[min(idx, len(areas) - 1)]
    projects = [p for p in await notion.project_list(uid) if p["sphere_id"] == area["id"]]
    text = f"🗂 <b>{escape(area['name'])}</b>" + (f"\n{escape(area['description'])}" if area["description"] else "")
    text += "\n\n" + ("Проекты сферы — нажми, чтобы открыть карточку." if projects else "Проектов в этой сфере пока нет: «➕ Новый проект».")
    rows = [[Btn(f"📁 {p['name']}", callback_data=f"pr:{p['id']}")] for p in projects]
    rows.append([Btn("📰 Лента", callback_data=f"fd:s:{idx}"), Btn("📒 Заметки", callback_data=f"nb:s:{idx}")])
    rows.append([Btn("➕ Новый проект", callback_data="m:add"), Btn("↩️ Сферы", callback_data="m:s:spheres")])
    return text, InlineKeyboardMarkup(rows)


def _kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[Btn(label, callback_data=data) for label, data in row] for row in rows])


TOUR = [
    "👋 <b>Привет! Я складываю твои мысли в Notion.</b>\n\n"
    "Пиши, присылай фото блокнота, голосовые и документы — каждое сообщение станет заметкой. "
    "ИИ сам придумает название и коротко перескажет суть, а полный текст спрячет внутрь.",
    "🗂 <b>Разбор</b>\n\n"
    "Вечером я присылаю неразобранные заметки. Для каждой сначала выбираешь, к какому 📁 проекту она относится, "
    "потом — что это: 💡 идея, 📋 задача, ⏰ напоминание, 🎨 референс… Днём могу спросить, есть ли минутка разобрать (это чек-ины).",
    "✨ <b>Раскрыть</b>\n\n"
    "После выбора типа я задам несколько вопросов по одному и соберу подробное описание: для задачи — шаги, "
    "для референса — что взять и как повторить, для идеи — как развить.",
    "📁 <b>Проекты и ⏰ сроки</b>\n\n"
    "Заметку можно сразу положить в проект кнопкой под ней. Если в заметке есть срок («завтра в 15»), я напомню. "
    "Проект, который закончился, закрывается — заметки остаются.",
    "🤖 <b>ИИ и настройки</b>\n\n"
    "/ask — вопрос по всем заметкам проекта или за период. /style — как мне с тобой разговаривать. "
    "/settings — часовой пояс и время.\n\nВсе разделы и команды — в /menu. Непонятно, что делать? «❔» рядом с кнопками "
    "или /help и вопрос. Это знакомство всегда можно повторить: /start.",
]

HINT_TIMES = 3  # сколько раз бот сам поясняет шаг
HINTS = {
    "review_project": "Сначала — к какой сфере и проекту относится запись. Ни к чему не относится — «📭 Ни к какому». Следующим шагом выберешь, что это за запись.",
    "review": "Выбери, что это за запись: после этого она разобрана. ✨ — тип, который предлагает ИИ. «📁 В проект» и «⏰ Срок» — по желанию. «⏭ Позже» — вернуться потом.",
    "expand": "«✨ Раскрыть»: ИИ задаст несколько вопросов по одному и допишет в заметку подробное описание под её тип.",
    "interview": "Отвечай обычным сообщением. «⏭ Пропустить» — без ответа, «✅ Хватит» — собрать описание из того, что уже есть.",
    "saved": "Заметка уже в Notion. «📁 В проект» — положить в проект сейчас; иначе вечером разберём вместе.",
}
HELP_PROMPT = "💬 Что непонятно? Напишите вопрос ответом на это сообщение, например «как добавить проект?»"


async def _hint(uid: int, key: str, html: bool = True) -> str:
    """Пояснение шага — первые HINT_TIMES раз, потом пусто (остаётся кнопка «❔»)."""
    st = await scheduler.get_settings(uid)
    seen = dict(st.get("hints") or {})
    if seen.get(key, 0) >= HINT_TIMES:
        return ""
    seen[key] = seen.get(key, 0) + 1
    await scheduler.update_settings(uid, hints=seen)
    return "\n\n❔ " + (escape(HINTS[key]) if html else HINTS[key])


def _tour_view(n: int) -> tuple[str, InlineKeyboardMarkup]:
    n = max(0, min(n, len(TOUR) - 1))
    text = f"{TOUR[n]}\n\n<i>{n + 1} из {len(TOUR)}</i>"
    if n + 1 < len(TOUR):
        row = [Btn("Пропустить", callback_data="tour:end"), Btn("Дальше ▶️", callback_data=f"tour:{n + 1}")]
    else:
        row = [Btn("📋 Открыть меню", callback_data="tour:end")]
    return text, InlineKeyboardMarkup([row])


async def send_tour(message: Message, uid: int) -> None:
    await scheduler.update_settings(uid, toured=True)
    text, kb = _tour_view(0)
    await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def tour_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await send_tour(update.message, update.effective_user.id)


async def on_tour_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    await q.answer()
    if not is_member(uid):
        return
    step = q.data.split(":")[1]
    if step == "end":
        await scheduler.update_settings(uid, toured=True)
        if q.message.photo:
            text, kb = menu(uid, short=True)
            await _show(q, uid, "menu", text, kb, ParseMode.HTML, home=False)
        else:
            await _edit(q, "Готово! Меню всегда здесь: /menu", reply_markup=None)
            await send_menu(q.message, uid)
        return
    text, kb = _tour_view(int(step))
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def on_hint_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer(HINTS.get(q.data.split(":")[1], "Подсказки нет")[:200], show_alert=True)


async def help_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    question = re.sub(r"^/help(@\w+)?", "", update.message.text, count=1).strip()
    if not question:
        text, rows = await _section(update.effective_user.id, "help")
        await update.message.reply_text(text, reply_markup=_kb(rows), parse_mode=ParseMode.HTML)
        return
    await _help_answer(update.message, question)


async def _help_answer(message: Message, question: str) -> None:
    if not await ai_allowed(message):
        return
    status = await message.reply_text("💬 Смотрю в справке…")
    try:
        answer = await ai.help_answer(question)
    except Exception as e:
        log.exception("help failed")
        await status.edit_text(f"❌ ИИ не ответил: {e}\nВсе команды: /menu → «🧭 Навигация» → «📜 Все команды»."[:4000])
        return
    await _send_html(message, "💬 " + tg_html(answer)[:3900], status=status)

# Ответ на это сообщение бота — названия проектов, а не заметка
ADD_PROMPT = "Напишите названия проектов ответом на это сообщение: через запятую или каждый с новой строки."


# ---------- 🎟 приглашения и участники ----------
# Владелица создаёт приглашение (/invite) → бот выдаёт одноразовый код и ссылку. Новый человек открывает ссылку
# или присылает код → получает доступ. Чужие без кода видят только просьбу ввести код, владелице ничего не приходит.
# callback_data: mr:<tg> (спросить про удаление участника)  |  mk:<tg> (удалить)  |  mi:<page> (отозвать код)  |  ml

INVITE_PROMPT = "🎟 Для кого приглашение? Напишите имя или подпись ответом на это сообщение, например «Аня, дизайнер»."
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих O/0 и I/1
CODE_RE = re.compile(r"^[A-Z0-9]{4}-?[A-Z0-9]{4}$")
# Защита от подбора: не больше 5 неверных кодов в час с одного аккаунта
_bad_codes: dict[int, list[datetime]] = {}


def _new_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def _normalize_code(text: str) -> str | None:
    code = text.strip().upper().replace(" ", "")
    if not CODE_RE.match(code):
        return None
    return code if "-" in code else f"{code[:4]}-{code[4:]}"


async def stranger(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Сообщение от человека без доступа: если похоже на код — пробуем его, иначе просим код."""
    if not update.message:
        return
    code = _normalize_code(update.message.text or "")
    if code:
        await _try_code(update, ctx, code)
        return
    await update.message.reply_text(
        "Это закрытый бот для заметок. Если у вас есть код приглашения, пришлите его сюда (вида ABCD-2345)."
    )


async def _try_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE, raw: str) -> None:
    user = update.effective_user
    now = datetime.now(timezone.utc)
    recent = [t for t in _bad_codes.get(user.id, []) if now - t < timedelta(hours=1)]
    if len(recent) >= 5:
        await update.message.reply_text("Слишком много неверных кодов. Попробуйте через час.")
        return
    code = _normalize_code(raw)
    person = await notion.redeem(code, user.id, user.full_name, user.username) if code else None
    if not person:
        _bad_codes[user.id] = recent + [now]
        await update.message.reply_text("Код не подошёл: он неверный, уже использован или просрочен. Попросите новый.")
        return
    member.add_user_ids(user.id)
    await update.message.reply_text("✅ Добро пожаловать! Сейчас коротко покажу, как здесь всё устроено.")
    await send_tour(update.message, user.id)
    who = f"@{user.username}" if user.username else user.full_name
    await ctx.bot.send_message(c.OWNER_ID, f"🎉 {person['name']} ({who}) вошёл(ла) по приглашению. Участники: /members")


async def _ask_invite_label(message: Message) -> None:
    await _ask(message, INVITE_PROMPT, input_field_placeholder="Аня, дизайнер")


async def _create_invite(message: Message, ctx: ContextTypes.DEFAULT_TYPE, label: str) -> None:
    label = label.strip()[:100] or "Без подписи"
    code = _new_code()
    until = await notion.create_invite(label, code, c.INVITE_DAYS)
    until_text = datetime.fromisoformat(until).strftime("%d.%m")
    link = f"https://t.me/{ctx.bot.username}?start={code}"
    await message.reply_text(
        f"🎟 Приглашение для «{escape(label)}»\n"
        f"Код: <code>{code}</code> · действует до {until_text}, одноразовый\n\n"
        "Перешлите человеку сообщение ниже 👇",
        parse_mode=ParseMode.HTML,
    )
    await message.reply_text(
        f"Привет! Приглашаю тебя в мой бот для заметок.\n\nОткрой ссылку: {link}\n"
        f"или напиши боту @{ctx.bot.username} код {code}\n\nКод одноразовый, действует до {until_text}.",
        disable_web_page_preview=True,
    )


async def invite_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    label = re.sub(r"^/invite(@\w+)?", "", update.message.text, count=1)
    if label.strip():
        await _create_invite(update.message, ctx, label)
    else:
        await _ask_invite_label(update.message)


async def _members_view() -> tuple[str, InlineKeyboardMarkup | None]:
    people, pending = await notion.members(), await notion.invites()
    lines, rows = [], []
    if people:
        lines.append("👥 Участники:")
        for m in people:
            style = (await scheduler.get_settings(m["tg"])).get("style") or "standard"
            persona = await styles.persona(m["tg"]) if style == styles.CUSTOM else None
            lines.append(
                f"• {m['name']}" + (f" ({m['username']})" if m["username"] else "")
                + (f" · 🎭 {styles.style_name(style, persona and persona['name'])}" if style != "standard" else "")
            )
            row = [Btn(f"🗑 Убрать {m['name']}", callback_data=f"mr:{m['tg']}")]
            if style != "standard":
                row.append(Btn("🎭 Сбросить стиль", callback_data=f"ms:{m['tg']}"))
            rows.append(row)
    if pending:
        lines.append("\n🎟 Неиспользованные приглашения:")
        for inv in pending:
            until = inv["until"][:10] if inv["until"] else ""
            lines.append(f"• {inv['name']}: {inv['code']} (до {until})")
            rows.append([Btn(f"❌ Отозвать код для {inv['name']}", callback_data=f"mi:{inv['page'].replace('-', '')}")])
    if not lines:
        lines.append("Пока только вы.")
    lines.append("\nПригласить: /invite")
    return "\n".join(lines), InlineKeyboardMarkup(rows) if rows else None


async def members_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _members_view()
    await update.message.reply_text(text, reply_markup=kb)


async def on_member_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer()
        return
    action, _, arg = q.data.partition(":")
    try:
        if action == "mr":
            person = next((m for m in await notion.members() if str(m["tg"]) == arg), None)
            await q.answer()
            if not person:
                await _edit(q, "Этого участника уже нет.")
                return
            await _edit(q, 
                f"Убрать {person['name']} из бота?\nДоступ закроется, его заметки останутся в Notion.",
                reply_markup=InlineKeyboardMarkup(
                    [[Btn("Да, убрать", callback_data=f"mk:{arg}"), Btn("Отмена", callback_data="ml")]]
                ),
            )
            return
        if action == "mk":
            person = next((m for m in await notion.members() if str(m["tg"]) == arg), None)
            if person:
                await notion.remove_person(person["page"])
            member.remove_user_ids(int(arg))
            _interviews.pop(int(arg), None)
            await q.answer("Участник убран")
            try:
                await ctx.bot.send_message(int(arg), "Ваш доступ к боту закрыт владелицей.")
            except Exception:
                log.info("could not notify removed member")
        elif action == "mi":
            await notion.remove_person(arg)
            await q.answer("Код отозван")
        elif action == "ms":
            await scheduler.update_settings(int(arg), style="standard")
            await q.answer("Стиль сброшен на обычный")
            try:
                await ctx.bot.send_message(int(arg), "🎭 Владелица вернула обычный стиль общения. Выбрать другой: /style")
            except Exception:
                log.info("could not notify member about style reset")
        else:
            await q.answer()
        text, kb = await _members_view()
    except Exception as e:
        log.exception("member button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


# ---------- ⚙️ настройки ----------
# callback_data: st:tz (выбор пояса)  |  st:tz:<номер>  |  st:ev (выбор времени)  |  st:ev:<ЧЧ:ММ>  |  st:back

TIMEZONES = [
    ("Калининград", "Europe/Kaliningrad"),
    ("Москва", "Europe/Moscow"),
    ("Самара", "Europe/Samara"),
    ("Екатеринбург", "Asia/Yekaterinburg"),
    ("Омск", "Asia/Omsk"),
    ("Новосибирск", "Asia/Novosibirsk"),
    ("Иркутск", "Asia/Irkutsk"),
    ("Владивосток", "Asia/Vladivostok"),
]
EVENING_TIMES = ["18:00", "19:00", "20:00", "21:00", "22:00", "23:00"]
TZ_PROMPT = "🌍 Напишите часовой пояс ответом на это сообщение: например «Europe/Berlin», «Asia/Almaty» или «UTC+5»."
TIME_PROMPT = "🌙 Во сколько присылать вечерний разбор? Напишите время ответом, например «21:30»."
CHECKIN_PROMPT = "☀️ Во сколько присылать дневные чек-ины? Напишите время через запятую ответом, например «11, 15:30, 19»."
CHECKIN_PRESETS = {"12141618": ["12:00", "14:00", "16:00", "18:00"], "1317": ["13:00", "17:00"], "15": ["15:00"], "off": []}


def _tz_label(tz: str) -> str:
    name = next((n for n, z in TIMEZONES if z == tz), tz)
    offset = scheduler.local_now({"tz": tz}).strftime("%z")
    return f"{name} (UTC{offset[:3]}{':' + offset[3:] if offset[3:] != '00' else ''})"


async def _settings_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    st = await scheduler.get_settings(uid)
    pinned = await _pinned_project(uid)
    now = scheduler.local_now(st).strftime("%H:%M")
    checkins = ", ".join(st.get("checkins") or []) or "выключены"
    text = (
        "⚙️ Настройки\n\n"
        f"🌍 Часовой пояс: {_tz_label(st['tz'])}, у вас сейчас {now}\n"
        f"🌙 Вечерний разбор: {st['evening']}\n"
        f"☀️ Дневные чек-ины: {checkins}\n"
        f"😊 Вопрос о настроении: {'вместе с вечерним разбором' if st.get('mood', True) else 'выключен'}\n"
        f"📌 Новые заметки: {'сразу в «' + pinned['name'] + '», без разбора' if pinned else 'во входящие, разбор вечером'}\n"
        f"👥 Новости командных проектов: {'присылать' if st.get('team_notify', True) else 'не присылать'}\n"
        f"🖼 Меню с картинками: {'да' if st.get('banners') else 'нет, только текст'}\n"
        f"🔥 Горящие дедлайны: {'каждое утро в ' + st['deadlines'] if st.get('deadlines') else 'выключены'}\n"
        f"🔗 Проверка похожих целей: {'по субботам' if st.get('overlaps', True) else 'выключена'}"
    )
    return text, InlineKeyboardMarkup(
        [
            [Btn("🌍 Часовой пояс", callback_data="st:tz"), Btn("🌙 Время разбора", callback_data="st:ev")],
            [Btn("☀️ Чек-ины", callback_data="st:ci"), Btn("😊 Настроение: вкл/выкл", callback_data="st:mood")],
            [Btn("📌 Куда писать", callback_data="st:ap"), Btn("👥 Новости команды: вкл/выкл", callback_data="st:tn")],
            [Btn("🖼 Картинки в меню: вкл/выкл", callback_data="st:bn"), Btn("🔥 Горящие дедлайны", callback_data="st:dd")],
            [Btn("🔗 Похожие цели по субботам: вкл/выкл", callback_data="st:ol")],
        ]
    )


async def settings_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _settings_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def on_settings_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    try:
        if parts[1] == "tz" and len(parts) == 2:
            buttons = [Btn(name, callback_data=f"st:tz:{i}") for i, (name, _) in enumerate(TIMEZONES)]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            rows.append([Btn("✍️ Другой", callback_data="st:tzx"), Btn("↩️ Назад", callback_data="st:back")])
            await q.answer()
            await _edit(q, "🌍 Выберите часовой пояс:", reply_markup=InlineKeyboardMarkup(rows))
            return
        if parts[1] == "tz":
            await scheduler.update_settings(uid, tz=TIMEZONES[int(parts[2])][1])
            await _ack(q)
        elif parts[1] == "tzx":
            await q.answer()
            await _ask(q.message, TZ_PROMPT, input_field_placeholder="Europe/Berlin")
            return
        elif parts[1] == "ev" and len(parts) == 2:
            buttons = [Btn(t, callback_data=f"st:ev:{t.replace(':', '')}") for t in EVENING_TIMES]
            rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
            rows.append([Btn("✍️ Своё время", callback_data="st:evx"), Btn("↩️ Назад", callback_data="st:back")])
            await q.answer()
            await _edit(q, "🌙 Во сколько присылать вечерний разбор?", reply_markup=InlineKeyboardMarkup(rows))
            return
        elif parts[1] == "ev":
            await scheduler.update_settings(uid, evening=f"{parts[2][:2]}:{parts[2][2:]}")
            await _ack(q)
        elif parts[1] == "evx":
            await q.answer()
            await _ask(q.message, TIME_PROMPT, input_field_placeholder="21:30")
            return
        elif parts[1] == "ci" and len(parts) == 2:
            rows = [
                [Btn("12, 14, 16, 18", callback_data="st:ci:12141618"), Btn("13 и 17", callback_data="st:ci:1317")],
                [Btn("Только 15:00", callback_data="st:ci:15"), Btn("✍️ Своё время", callback_data="st:cix")],
                [Btn("🔕 Выключить", callback_data="st:ci:off"), Btn("↩️ Назад", callback_data="st:back")],
            ]
            await q.answer()
            await _edit(q, 
                "☀️ Когда днём спрашивать о неразобранном? Пишу только если оно есть.", reply_markup=InlineKeyboardMarkup(rows)
            )
            return
        elif parts[1] == "ci":
            await scheduler.update_settings(uid, checkins=CHECKIN_PRESETS[parts[2]])
            await _ack(q)
        elif parts[1] == "ap" and len(parts) == 2:
            projects = await notion.projects(uid)
            buttons = [Btn(f"📌 {p}", callback_data=f"st:ap:{i}") for i, p in enumerate(projects)]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            rows.append([Btn("📥 Во входящие", callback_data="st:ap:off"), Btn("↩️ Назад", callback_data="st:back")])
            await q.answer()
            await _edit(q, 
                "📌 Куда класть новые заметки? Если выбрать проект, они сразу попадают в него и не ждут вечернего разбора.",
                reply_markup=InlineKeyboardMarkup(rows),
            )
            return
        elif parts[1] == "ap":
            if parts[2] == "off":
                await scheduler.update_settings(uid, active_project=None)
            else:
                projects = await notion.project_list(uid)
                if int(parts[2]) >= len(projects):
                    await q.answer("Список проектов изменился, попробуйте ещё раз")
                    return
                await scheduler.update_settings(uid, active_project=projects[int(parts[2])]["id"])
            await _ack(q)
        elif parts[1] == "dd" and len(parts) == 2:
            rows = [
                [Btn(t, callback_data=f"st:dd:{t.replace(':', '')}") for t in ("08:00", "09:00", "10:00", "12:00")],
                [Btn("🔕 Выключить", callback_data="st:dd:off"), Btn("↩️ Назад", callback_data="st:back")],
            ]
            await q.answer()
            await _edit(q, "🔥 Во сколько утром присылать горящие дедлайны (просроченное, сегодня и завтра) с вопросом, что уже закрыто?",
                        reply_markup=InlineKeyboardMarkup(rows))  # fmt: skip
            return
        elif parts[1] == "dd":
            await scheduler.update_settings(uid, deadlines="" if parts[2] == "off" else f"{parts[2][:2]}:{parts[2][2:]}")
            await _ack(q)
        elif parts[1] == "ol":
            st = await scheduler.get_settings(uid)
            await scheduler.update_settings(uid, overlaps=not st.get("overlaps", True))
            await _ack(q)
        elif parts[1] == "bn":
            st = await scheduler.get_settings(uid)
            await scheduler.update_settings(uid, banners=not st.get("banners"))
            await _ack(q)
        elif parts[1] == "tn":
            st = await scheduler.get_settings(uid)
            await scheduler.update_settings(uid, team_notify=not st.get("team_notify", True))
            await _ack(q)
        elif parts[1] == "mood":
            st = await scheduler.get_settings(uid)
            await scheduler.update_settings(uid, mood=not st.get("mood", True))
            await _ack(q)
        elif parts[1] == "cix":
            await q.answer()
            await _ask(q.message, CHECKIN_PROMPT, input_field_placeholder="11, 15:30, 19")
            return
        else:
            await q.answer()
        text, kb = await _settings_view(uid)
    except Exception as e:
        log.exception("settings failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


async def _settings_reply(message: Message, prompt: str) -> None:
    uid = message.chat_id
    if prompt == CHECKIN_PROMPT:
        times = [scheduler.parse_time(t) for t in re.split(r"[,;\s]+", message.text) if t.strip()]
        if not times or None in times:
            await message.reply_text("Не понял время. Пример: «11, 15:30, 19».")
            return
        await scheduler.update_settings(uid, checkins=sorted(set(times)))
    elif prompt == TZ_PROMPT:
        if not scheduler.parse_tz(message.text):
            await message.reply_text("Не понял часовой пояс. Пример: «Europe/Berlin» или «UTC+5».")
            return
        await scheduler.update_settings(uid, tz=message.text.strip())
    else:
        value = scheduler.parse_time(message.text)
        if not value:
            await message.reply_text("Не понял время. Пример: «21:30».")
            return
        await scheduler.update_settings(uid, evening=value)
    text, kb = await _settings_view(uid)
    await message.reply_text(await styles.wrap(uid, "ok", "Сохранено ✓\n\n" + text, replace=True), reply_markup=kb)


# ---------- приём заметок ----------


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not c.OWNER_ID:
        await update.message.reply_text(f"Ваш Telegram ID: {uid}\nВпишите его в переменную OWNER_ID и перезапустите бота.")
        return
    if not is_member(uid):
        # Ссылка-приглашение t.me/<бот>?start=<код> приходит сюда с кодом в аргументе
        if ctx.args:
            await _try_code(update, ctx, ctx.args[0])
        else:
            await stranger(update, ctx)
        return
    # /start — знакомство с ботом; меню со всеми разделами — /menu
    await send_tour(update.message, uid)


async def menu_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await send_menu(update.message, update.effective_user.id)


async def on_menu(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    if not is_member(uid):
        return
    action = q.data.removeprefix("m:")
    try:
        if action == "razbor":
            text, kb = await _review_view(uid, 0)
            await _show(q, uid, "razbor", text, kb, ParseMode.HTML, home=False)
        elif action == "projects":
            text, kb = await _projects_view(uid)
            await _show(q, uid, "projects", text, kb)
        elif action == "add":
            await _ask_project_names(q.message)
        elif action == "members" and is_owner(uid):
            text, kb = await _members_view()
            await q.message.reply_text(text, reply_markup=kb)
        elif action == "invite" and is_owner(uid):
            await _ask_invite_label(q.message)
        elif action == "ask":
            text, kb = await _ask_scope_view(uid)
            await _show(q, uid, "ask", text, kb)
        elif action == "settings":
            text, kb = await _settings_view(uid)
            await _show(q, uid, "settings", text, kb)
        elif action == "schedule":
            text, kb = await _schedule_view(uid)
            await _show(q, uid, "schedule", text, kb, ParseMode.HTML)
        elif action.startswith("s:"):
            name = action[2:]
            text, rows = await _section(uid, name)
            await _show(q, uid, name, text, _kb(rows), ParseMode.HTML)
        elif action.startswith("sp:"):
            text, kb = await _sphere_view(uid, int(action[3:]))
            await _show(q, uid, "spheres", text, kb, ParseMode.HTML)
        elif action == "areanew":
            await _ask(q.message, AREA_PROMPT, input_field_placeholder="📚 Образование — …")
        elif action == "addtype":
            await _ask(q.message, TYPE_PROMPT, input_field_placeholder="🎬 Видео")
        elif action == "home":
            text, kb = menu(uid, short=await _banners_on(uid))
            await _show(q, uid, "menu", await styles.wrap(uid, "greeting", text, html=True), kb, ParseMode.HTML, home=False)
        elif action == "types":
            text, kb = await _types_view(uid)
            await _show(q, uid, "types", text, kb)
        elif action == "feed":
            text, kb = await _spheres_feed_menu(uid)
            await _show(q, uid, "spheres", text, kb)
        elif action == "areas":
            items = await notion.spheres()
            lines = [f"🗂 <b>{escape(a['name'])}</b>" + (f" — {escape(a['description'])}" if a["description"] else "") for a in items]
            text = ("Сферы деятельности:\n\n" + "\n".join(lines)) if items else "Сфер пока нет."
            await _show(q, uid, "spheres", text + "\n\nДобавить или обновить описание: /addarea Название — описание", None, ParseMode.HTML)
        elif action == "team":
            if can_create_team(uid):
                await _ask(q.message, TEAM_PROMPT, input_field_placeholder="Сайт студии")
        elif action == "ad":
            await _ask(q.message, AD_PROMPT, input_field_placeholder="фото")
        elif action == "style":
            text, kb = await _style_view(uid)
            await _show(q, uid, "ai", text, kb)
        elif action == "report":
            await _show(q, uid, "report", *_report_view())
        elif action == "banners" and is_owner(uid):
            rows = [[Btn(f"🎨 {name}", callback_data=f"bn:{key}")] for key, name in banners.SECTIONS.items()]
            await q.message.reply_text("🖼 Какой баннер нарисовать ИИ?", reply_markup=InlineKeyboardMarkup(rows))
        elif action == "tt" and is_owner(uid):
            if await timetable.load(uid):
                text, kb = await _tt_view(uid)
                await q.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            else:
                await _ask(q.message, TIMETABLE_PROMPT, input_field_placeholder="вторник: 9:00-9:45 • 410 …")
        elif action == "helpq":
            await _ask(q.message, HELP_PROMPT, input_field_placeholder="как добавить проект?")
        elif action == "help":
            await q.message.reply_text(menu(uid)[0], parse_mode=ParseMode.HTML)
    except Exception as e:
        log.exception("menu failed")
        await q.message.reply_text(f"❌ Ошибка: {e}"[:4000])


async def _ask_project_names(message) -> None:
    await _ask(message, ADD_PROMPT, input_field_placeholder="Сайт, Логотипы, Фоны")


async def note_allowed(update: Update) -> bool:
    """Дневной лимит заметок участника. Проверяется до расшифровки и чтения файлов, чтобы не тратить на них кредиты."""
    uid = update.effective_user.id
    if is_owner(uid) or await notion.created_today(uid) < c.MEMBER_DAILY_LIMIT:
        return True
    await update.message.reply_text(f"⛔ Лимит {c.MEMBER_DAILY_LIMIT} заметок в сутки исчерпан, продолжим завтра.")
    return False


async def _save(
    update: Update,
    source: str,
    *,
    text: str = "",
    images: list[bytes] | None = None,
    attachment: tuple[bytes, str, str] | None = None,
    full_text: str | None = None,
    status: Message | None = None,
) -> None:
    """attachment — (данные, имя, MIME) оригинала документа; full_text — полный текст документа для деталей,
    когда в ИИ ушёл только фрагмент."""
    images = images or []
    if status is None:
        status = await update.message.reply_text("⏳ Обрабатываю…" if len(images) < 2 else f"⏳ Обрабатываю альбом из {len(images)} фото…")
    note = ""
    user = update.effective_user
    try:
        if not is_owner(user.id) and await notion.created_today(user.id) >= c.MEMBER_DAILY_LIMIT:
            await status.edit_text(f"⛔ Лимит {c.MEMBER_DAILY_LIMIT} заметок в сутки исчерпан, продолжим завтра.")
            return
        try:
            now = scheduler.local_now(await scheduler.get_settings(user.id))
            idea = await ai.structure(text=text, images=images, types=await notion.types(), now=now)
            if full_text is not None:
                idea.details = full_text
        except Exception as e:
            if images:
                raise
            # ИИ недоступен: текст всё равно не теряем, кладём как есть
            log.exception("AI failed, saving raw text")
            idea = ai.Idea(title=(text.splitlines() or ["Заметка"])[0][:60], summary=text, details=full_text or "")
            note = f"\n\n⚠️ Сохранено без обработки ИИ: {escape(str(e)[:500])}"
        originals = []
        for i, image in enumerate(images, 1):
            try:
                originals.append(notion.image_block(await notion.upload_image(image, f"photo-{i}.jpg")))
            except Exception as e:
                # Заметку всё равно сохраняем, просто без оригинала
                log.exception("image upload failed")
                note = f"\n\n⚠️ Фото {i} не прикрепилось к Notion: {escape(str(e)[:300])}"
        if attachment:
            data, filename, mime = attachment
            try:
                kind = "pdf" if mime == "application/pdf" else "file"
                originals.append(notion.file_block(await notion.upload_file(data, filename, mime), kind))
            except Exception as e:
                log.exception("file upload failed")
                note = f"\n\n⚠️ Файл не прикрепился к Notion (на бесплатном Notion лимит 5 МБ): {escape(str(e)[:300])}"
        blocks = to_blocks(idea.summary) + originals
        page_id, url = await notion.create_idea(
            idea.title,
            source,
            idea.tags,
            blocks,
            to_blocks(idea.details),
            user.id,
            user.full_name,
            when=idea.when,
            ai_type=idea.type_guess,
        )
    except Exception as e:
        log.exception("save failed")
        await status.edit_text(await styles.wrap(user.id, "error", f"❌ Не получилось сохранить: {e}"[:3800]))
        return
    pinned = await _pinned_project(user.id)
    if pinned:
        # Режим «📌 Писать в»: заметка сразу в проекте и без разбора
        try:
            await _file(update.get_bot(), user.id, page_id, pinned["name"], skip_review=True)
        except Exception as e:
            log.exception("pinned project failed")
            note += f"\n\n⚠️ Не получилось положить в «{escape(pinned['name'])}»: {escape(str(e)[:300])}"
            pinned = None
    when_line = f"\n⏰ Напомню: {escape(await _when_label(user.id, idea.when))}" if idea.when else ""
    pin_line = f"\n📌 Сразу в «{escape(pinned['name'])}», без разбора (выключить: /settings)" if pinned else ""
    note += "" if pinned else await _hint(user.id, "saved")
    await status.edit_text(
        await styles.wrap(user.id, "saved", f'✅ <b>{escape(idea.title)}</b>\n📄 <a href="{url}">Заметка — тут</a>{pin_line}{when_line}{note}', html=True),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=_panel(page_id, pinned["name"] if pinned else None, when=idea.when),
    )
    if not images and len(text) >= (SPLIT_MIN_VOICE if source == "Голос" else SPLIT_MIN_TEXT):
        await _offer_split(status, user.id, page_id, text)


# ---------- 🧩 большая заметка → подзадачи ----------
# Длинное голосовое (или длинный текст) с разными задачами: ИИ предлагает разделить. Главная заметка остаётся
# с полной расшифровкой, каждая задача — отдельная заметка со ссылкой «Главная». Подзадачи разбираются, закрываются
# и удаляются по отдельности; главная закрывается сама, когда открытых подзадач не осталось (notion.close_parent_if_done).
# callback_data: sp:y:<page> (разделить) | sp:n:<page> (оставить одной)

SPLIT_MIN_VOICE = 150  # символов расшифровки: короче — точно одно дело
SPLIT_MIN_TEXT = 400


async def _offer_split(message: Message, uid: int, page_id: str, text: str) -> None:
    try:
        now = scheduler.local_now(await scheduler.get_settings(uid))
        parts = await ai.split_tasks(text, now, await notion.types())
    except Exception:
        log.exception("split failed")  # не получилось — заметка уже сохранена целиком, этого достаточно
        return
    if not parts:
        return
    await notion.set_value(f"split:{page_id}", json.dumps(parts, ensure_ascii=False))
    lines = "\n".join(f"{i}. <b>{escape(p['title'])}</b>" + (f" — {escape(p['text'][:120])}" if p["text"] else "") for i, p in enumerate(parts, 1))
    await message.reply_text(
        f"🧩 Здесь {len(parts)} {_plural(len(parts), 'разная задача', 'разные задачи', 'разных задач')}:\n\n{lines}\n\nРазделить на отдельные заметки? Главная останется с полным текстом "
        "и закроется сама, когда все задачи будут готовы.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[Btn("✂️ Разделить", callback_data=f"sp:y:{page_id}"), Btn("Оставить одной", callback_data=f"sp:n:{page_id}")]]),
    )


async def split_note(uid: int, author: str, page_id: str, parts: list[dict]) -> list[tuple[str, str, str]]:
    """Создаёт подзадачи большой заметки: [(id, url, название)]. Главная больше не ждёт разбора — разбираются подзадачи."""
    main_item = await notion.page_info(page_id)
    made = []
    for p in parts:
        child, url = await notion.create_idea(
            p["title"], "Голос", [], to_blocks(p.get("text") or ""), [], uid, author,
            when=p.get("when"), ai_type=p.get("type"), parent=page_id,
        )  # fmt: skip
        if main_item.get("project"):
            await notion.file_to_project(child, main_item["project"])
        made.append((child, url, p["title"]))
    await notion.mark_reviewed(page_id)
    await notion.add_section(page_id, "🧩 Подзадачи", to_blocks("\n".join(f"- [{t}]({u})" for _, u, t in made)))
    return made


async def on_split_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    _, action, page_id = q.data.split(":")
    try:
        await own_page(uid, page_id)
        stored = await notion.get_value(f"split:{page_id}")
        if action == "n" or not stored:
            await q.answer("Оставила одной заметкой" if action == "n" else "Устарело")
            await notion.set_value(f"split:{page_id}", "")
            await _edit(q, "🧩 Оставила одной заметкой.")
            return
        await q.answer("Делю…")
        made = await split_note(uid, q.from_user.full_name, page_id, json.loads(stored))
        await notion.set_value(f"split:{page_id}", "")
        links = "\n".join(f'{i}. <a href="{u}">{escape(t)}</a>' for i, (_, u, t) in enumerate(made, 1))
        await _edit(
            q, f"✂️ Разделила на {len(made)} {_plural(len(made), 'заметку', 'заметки', 'заметок')}:\n\n{links}\n\nКаждую разберём отдельно (/razbor). Главная закроется сама, "
            "когда все будут готовы.", parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )  # fmt: skip
    except Exception as e:
        log.exception("split button failed")
        await _fail(q, e)


# ---------- кнопка «В проект» под заметкой ----------
# callback_data: n:<page_id> (сферы или сразу проекты)  |  ns:<page_id>:<сфера> (проекты сферы)
#                np:<page_id>:<проект>  |  nx:<page_id> (свернуть)


def _panel(page_id: str, project: str | None = None, when: str | None = None) -> InlineKeyboardMarkup:
    """Под заметкой: «В проект», а если у заметки есть срок — ещё «изменить» и «без срока»."""
    label = f"📁 {project} ✓" if project else "📁 В проект"
    rows = [[Btn(label, callback_data=f"n:{page_id}")]]
    if when:
        rows.append([Btn("⏰ Изменить срок", callback_data=f"w:{page_id}:-"), Btn("✖️ Без срока", callback_data=f"wx:{page_id}:-")])
    return InlineKeyboardMarkup(rows)


async def _when_label(uid: int, iso: str | None) -> str:
    if not iso:
        return ""
    return whenparse.human(iso, scheduler.local_now(await scheduler.get_settings(uid)))


async def on_panel(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_member(q.from_user.id):
        await q.answer()
        return
    action, page_id, *rest = q.data.split(":")
    try:
        await own_page(q.from_user.id, page_id)
        if action in ("n", "ns"):
            groups = await _project_groups(q.from_user.id)
            if not groups:
                await q.answer("Проектов пока нет: /addproject", show_alert=True)
                return
            if action == "n" and len(groups) > 1:
                buttons = [Btn(f"{name} ({len(ps)})", callback_data=f"ns:{page_id}:{g}") for g, (name, ps) in enumerate(groups)]
                back = []
            else:
                g = min(int(rest[0]), len(groups) - 1) if action == "ns" else 0
                buttons = [Btn(f"📁 {p}", callback_data=f"np:{page_id}:{i}") for i, p in groups[g][1]]
                back = [Btn("↩️ Сферы", callback_data=f"n:{page_id}")] if len(groups) > 1 else []
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            rows.append(back + [Btn("✖️ Свернуть", callback_data=f"nx:{page_id}")])
            await q.answer()
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
        elif action == "np":
            projects = await notion.projects(q.from_user.id)
            idx = int(rest[0])
            if idx >= len(projects):
                await q.answer("Список проектов изменился, попробуйте ещё раз")
                return
            await _file(q.get_bot(), q.from_user.id, page_id, projects[idx])
            await q.answer(f"→ {projects[idx]}")
            item = await notion.page_info(page_id)
            await q.edit_message_reply_markup(_panel(page_id, projects[idx], item["when"]))
        else:
            await q.answer()
            item = await notion.page_info(page_id)
            await q.edit_message_reply_markup(_panel(page_id, item["project"], item["when"]))
    except Exception as e:
        log.exception("panel failed")
        await _fail(q, e)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    reply = update.message.reply_to_message
    bot_text = (reply.text or "") if reply and reply.from_user and reply.from_user.id == ctx.bot.id else ""

    def asked(*prompts: str) -> str | None:
        """На какой из вопросов бота это ответ (вопрос мог закончиться репликой стиля)."""
        return next((p for p in prompts if bot_text.startswith(p)), None)

    uid = update.effective_user.id
    if not bot_text and NUMBERS_RE.fullmatch(update.message.text) and re.search(r"\d", update.message.text) and await _crossing_on(uid):
        # после /crossed номера текстом: «3 7 12»
        await _crossed_found(update.message, uid, sorted({int(n) for n in re.findall(r"\d+", update.message.text)}))
        return

    if asked(AP_UNTIL_PROMPT):
        if is_owner(uid):
            await _until_reply(update.message, uid)
        return
    if asked(AP_DUE_PROMPT):
        if is_owner(uid):
            await _due_reply(update.message, uid, bot_text)
        return
    if asked(INVITE_PROMPT):
        if is_owner(update.effective_user.id):
            await _create_invite(update.message, ctx, update.message.text)
        return
    if asked(TIMETABLE_PROMPT):
        if is_owner(update.effective_user.id):
            await _timetable_reply(update.message)
        return
    if (prompt := asked(TZ_PROMPT, TIME_PROMPT, CHECKIN_PROMPT)):
        await _settings_reply(update.message, prompt)
        return
    if asked(ADD_PROMPT):
        await _add_projects_reply(update.message, update.message.text)
        return
    if reply and reply.from_user and reply.from_user.id == ctx.bot.id and (reply.text or "").startswith(PROJECT_DESC_MARK):
        await _project_desc_reply(update.message, reply.text)
        return
    if asked(HELP_PROMPT):
        await _help_answer(update.message, update.message.text)
        return
    if (prompt := asked(*PERSONA_PROMPTS)):
        await _persona_step(update.message, prompt)
        return
    if asked(TEAM_PROMPT):
        if can_create_team(update.effective_user.id):
            await _create_team(update.message, update.message.text)
        return
    if asked(AREA_PROMPT):
        await update.message.reply_text(await styles.wrap(update.effective_user.id, "ok", await _area_reply(update.message, update.message.text)))
        return
    if reply and reply.from_user and reply.from_user.id == ctx.bot.id and (reply.text or "").startswith(MOOD_COMMENT_MARK):
        await _mood_comment(update.message, reply.text)
        return
    if asked(COMMENT_EDIT_PROMPT):
        await _comment_reply(update.message)
        return
    if (prompt := asked(ROUTINE_PROMPT, *CHANGE_PROMPTS.values())):
        key = next((k for k, p in CHANGE_PROMPTS.items() if p == prompt), None)
        kind, once = key if isinstance(key, tuple) else (key, None)
        await _schedule_reply(update.message, routine=prompt == ROUTINE_PROMPT, category=kind, once=once)
        return
    if bot_text.startswith(TUTOR_LINK_PROMPT):
        await _tutor_link_reply(update.message, bot_text)
        return
    if asked(TYPE_PROMPT):
        await update.message.reply_text(await styles.wrap(update.effective_user.id, "ok", await _add_types_text(update.message.text)))
        return
    if reply and reply.from_user and reply.from_user.id == ctx.bot.id and (reply.text or "").startswith(WHEN_PROMPT_MARK):
        if page_id := _ai_page(reply):
            await _when_reply(update.message, page_id)
            return
    if (not reply or (reply.text or "").startswith(EXPAND_MARK)) and await interview_answer(update.message):
        return
    if reply and reply.from_user and reply.from_user.id == ctx.bot.id and (scope := _scope_from(reply.text or "")):
        # Вопрос по заметкам проекта или периода, либо уточнение к ответу
        history = reply.text if reply.text.startswith(NOTES_ANSWER_MARK) else ""
        await _ask_notes(update.message, scope, update.message.text, history)
        return
    if reply and reply.from_user and reply.from_user.id == ctx.bot.id and (page_id := _ai_page(reply)):
        # Ответ на вопрос «🤖 Что сделать с заметкой?» или уточнение к ответу ИИ
        history = reply.text if reply.text.startswith(AI_ANSWER_MARK) else ""
        await _ask_ai(update.message, page_id, update.message.text, history)
        return
    await _save(update, "Текст", text=update.message.text)


async def _download_image(msg: Message) -> bytes:
    file = await (msg.photo[-1] if msg.photo else msg.document).get_file()
    return bytes(await file.download_as_bytearray())


# Альбом приходит в Telegram пачкой отдельных сообщений с общим media_group_id: собираем их и сохраняем одной заметкой
ALBUM_WAIT = 2.0
_albums: dict[str, list[Update]] = {}


async def _flush_album(group_id: str) -> None:
    size = -1
    while size != len(_albums[group_id]):  # ждём, пока перестанут приходить новые фото
        size = len(_albums[group_id])
        await asyncio.sleep(ALBUM_WAIT)
    updates = sorted(_albums.pop(group_id), key=lambda u: u.message.message_id)
    images = [await _download_image(u.message) for u in updates]
    if await _crossing_on(updates[0].effective_user.id):
        await _crossed_photos(updates[0].message, updates[0].effective_user.id, images)
        return
    caption = "\n".join(u.message.caption for u in updates if u.message.caption)
    await _save(updates[0], "Фото", text=caption, images=images)


async def on_photo(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if msg.media_group_id:
        first = msg.media_group_id not in _albums
        _albums.setdefault(msg.media_group_id, []).append(update)
        if first:
            await _flush_album(msg.media_group_id)
        return
    if await _crossing_on(update.effective_user.id):
        await _crossed_photos(msg, update.effective_user.id, [await _download_image(msg)])
        return
    reply = msg.reply_to_message
    if (reply and (reply.text or "").startswith(AD_PROMPT)) or AD_CAPTION.match(msg.caption or ""):
        # Референс для Арт-директора, а не заметка
        await _art_director(msg, await _download_image(msg))
        return
    await _save(update, "Фото", text=msg.caption or "", images=[await _download_image(msg)])


# Сколько текста документа отдаём ИИ для краткой сути и сколько сохраняем в детали заметки
DOC_AI_CHARS = 30000
DOC_SAVE_CHARS = 150000


async def on_document(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    doc = msg.document
    if not await note_allowed(update):
        return
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await msg.reply_text("❌ Файл больше 20 МБ: Telegram не даёт ботам скачивать такие.")
        return
    status = await msg.reply_text("⏳ Читаю документ…")
    try:
        data = bytes(await (await doc.get_file()).download_as_bytearray())
        extracted = documents.extract(data, doc.file_name or "file", doc.mime_type)
    except documents.Unsupported as e:
        await status.edit_text(f"🤷 {e}")
        return
    except Exception as e:
        log.exception("document read failed")
        await status.edit_text(f"❌ Не получилось прочитать документ: {e}"[:4000])
        return
    filename = doc.file_name or "file"
    attachment = (data, filename, doc.mime_type or "application/octet-stream")
    caption = f"Подпись: {msg.caption}\n" if msg.caption else ""
    if extracted.scans:
        # Скан без текстового слоя: страницы идут в ИИ как фото
        await status.edit_text(f"⏳ Это скан, распознаю {len(extracted.scans)} стр…")
        await _save(update, "Документ", text=caption, images=extracted.scans, attachment=attachment, status=status)
        return
    if not extracted.text.strip():
        await status.edit_text("🤷 В документе не нашлось текста.")
        return
    full = extracted.text
    if len(full) > DOC_SAVE_CHARS:
        full = full[:DOC_SAVE_CHARS] + "\n\n… (дальше — в прикреплённом файле)"
    excerpt = extracted.text[:DOC_AI_CHARS]
    if len(extracted.text) > DOC_AI_CHARS:
        excerpt += "\n\n(Документ длинный, это его начало.)"
    size = f"{len(extracted.text):,}".replace(",", " ")
    await status.edit_text(f"⏳ Обрабатываю: {extracted.kind}, {size} символов…")
    text = f"{caption}{extracted.kind} «{filename}»:\n\n{excerpt}"
    await _save(update, "Документ", text=text, attachment=attachment, full_text=full, status=status)


async def on_voice(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not await note_allowed(update):
        return
    file = await (msg.voice or msg.audio).get_file()
    try:
        text = await ai.transcribe(bytes(await file.download_as_bytearray()))
    except Exception as e:
        log.exception("transcribe failed")
        await msg.reply_text(f"❌ Не удалось расшифровать голосовое: {e}"[:4000])
        return
    if not text:
        await msg.reply_text("🤷 В голосовом не нашлось слов.")
        return
    await _save(update, "Голос", text=text)


# ---------- проекты по сферам (для кнопок «в проект») ----------

NO_SPHERE = "📁 Без сферы"


async def _project_groups(uid: int) -> list[tuple[str, list[tuple[int, str]]]]:
    """Открытые проекты человека по сферам: [(сфера, [(номер в notion.projects(uid), название)])].
    Сферы по алфавиту, проекты без сферы — последней группой. Сферы без проектов не показываются."""
    projects = await notion.project_list(uid)
    areas = {a["id"]: a["name"] for a in await notion.spheres()}
    groups: dict[str, list[tuple[int, str]]] = {}
    for i, p in enumerate(projects):
        groups.setdefault(areas.get(p["sphere_id"] or "") or NO_SPHERE, []).append((i, p["name"]))
    order = sorted((g for g in groups if g != NO_SPHERE), key=str.lower) + ([NO_SPHERE] if NO_SPHERE in groups else [])
    return [(g, groups[g]) for g in order]


# ---------- вечерний разбор ----------
# В разборе все заметки без типа. Тип выбран — заметка разобрана и больше в разбор не попадает.
# Два шага: сначала — к какому проекту относится (если проекта ещё нет), потом — что это за запись (тип).
# Проект можно поставить раньше (кнопкой под заметкой), он сам по себе из разбора не убирает.
# callback_data: r:<номер>  |  t:<page_id>:<тип>:<номер>  |  pj:<page_id>:<номер> (сменить проект)
#                p:<page_id>:<проект>:<номер>  |  pn:<page_id>:<номер> (ни к какому проекту → к типу)
#                ra:<page_id>:<сфера>:<номер> (проекты одной сферы; сфера — номер группы из _project_groups)
#                d:<page_id>:<номер>  |  v:<page_id>


async def _review_view(
    uid: int, k: int, show_projects: bool = False, types_step: bool = False, group: int | None = None
) -> tuple[str, InlineKeyboardMarkup | None]:
    """types_step — проект уже пропустили кнопкой «📭 Ни к какому», сразу к типу.
    group — на шаге 1 выбрана сфера: показываем её проекты."""
    items = await notion.review_items(uid)
    if not items:
        return await styles.wrap(uid, "all_done", "🎉 Всё разобрано!", html=True, replace=True), None
    if k >= len(items):
        return f"Остальное пропущено. В разборе ещё: {len(items)}.", InlineKeyboardMarkup(
            [[Btn("↩️ Сначала", callback_data="r:0")]]
        )
    k = max(k, 0)
    item = items[k]
    body = await notion.preview(item["id"])
    where = f"📁 {escape(item['project'])} ✓" if item["project"] else "📭 Без проекта"
    when = f"\n⏰ Срок: {escape(await _when_label(uid, item['when']))}" if item["when"] else ""
    text = (
        f"<b>Заметка {k + 1} из {len(items)}</b> · {where}{when}\n\n"
        f'<a href="{item["url"]}">{escape(item["title"])}</a>\n\n{escape(body)}\n\n'
    )
    projects = await notion.projects(uid)
    two_steps = bool(projects)
    if two_steps and not show_projects and not types_step and not item["project"]:
        # Шаг 1: проект; если проекты разложены по сферам — сначала сфера, потом проект в ней
        groups = await _project_groups(uid)
        if group is None and len(groups) == 1:
            group = 0
        if group is None:
            text += "<b>Шаг 1 из 2.</b> К какой сфере относится запись?" + await _hint(uid, "review_project")
            buttons = [Btn(f"{name} ({len(ps)})", callback_data=f"ra:{item['id']}:{g}:{k}") for g, (name, ps) in enumerate(groups)]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            rows.append([Btn("📭 Ни к какому проекту", callback_data=f"pn:{item['id']}:{k}")])
        else:
            name, members = groups[min(group, len(groups) - 1)]
            where_step = f"{escape(name)} → какой проект?" if len(groups) > 1 else "К какому проекту относится запись?"
            text += f"<b>Шаг 1 из 2.</b> {where_step}" + await _hint(uid, "review_project")
            buttons = [Btn(f"📁 {p}", callback_data=f"p:{item['id']}:{i}:{k}") for i, p in members]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
            tail = [Btn("📭 Ни к какому", callback_data=f"pn:{item['id']}:{k}")]
            if len(groups) > 1:
                tail.insert(0, Btn("↩️ Другая сфера", callback_data=f"r:{k}"))
            rows.append(tail)
        rows.append([Btn("🤖 Спросить ИИ", callback_data=f"a:{item['id']}"), Btn("👁 Показать", callback_data=f"v:{item['id']}")])
        rows.append(_review_nav(item["id"], k))
        rows.append([Btn("❔ Что делать", callback_data="hp:review_project"), Btn("↩️ В меню", callback_data="m:home")])
        return text, InlineKeyboardMarkup(rows)
    if show_projects:
        text += "В какой проект?"
        buttons = [
            Btn(f"📁 {p} ✓" if p == item["project"] else f"📁 {p}", callback_data=f"p:{item['id']}:{i}:{k}")
            for i, p in enumerate(projects)
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append([Btn("↩️ Назад", callback_data=f"r:{k}")])
        return text, InlineKeyboardMarkup(rows)

    types = await notion.types()
    text += ("<b>Шаг 2 из 2.</b> " if two_steps else "") + "Что это за запись?"
    text += f" ✨ ИИ думает: {escape(item['ai_type'])}" if item.get("ai_type") in types else ""
    text += await _hint(uid, "review")
    buttons = [
        Btn(f"✨ {t}" if t == item.get("ai_type") else t, callback_data=f"t:{item['id']}:{i}:{k}") for i, t in enumerate(types)
    ]
    # Предложенный ИИ тип — первой кнопкой
    buttons.sort(key=lambda b: not b.text.startswith("✨"))
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    project_label = f"📁 {item['project']} ✓" if item["project"] else "📁 В проект"
    rows.append(
        [
            Btn(project_label, callback_data=f"pj:{item['id']}:{k}"),
            Btn("⏰ Срок", callback_data=f"w:{item['id']}:{k}"),
        ]
    )
    rows.append([Btn("🤖 Спросить ИИ", callback_data=f"a:{item['id']}"), Btn("👁 Показать", callback_data=f"v:{item['id']}")])
    rows.append(_review_nav(item["id"], k))
    rows.append([Btn("❔ Что делать", callback_data="hp:review"), Btn("↩️ В меню", callback_data="m:home")])
    return text, InlineKeyboardMarkup(rows)


def _review_nav(page_id: str, k: int) -> list:
    nav = [Btn("🗑 Удалить", callback_data=f"d:{page_id}:{k}")]
    if k > 0:
        nav.append(Btn("◀️", callback_data=f"r:{k - 1}"))
    nav.append(Btn("⏭ Позже", callback_data=f"r:{k + 1}"))
    return nav


async def show_note(message: Message, page_id: str) -> None:
    """👁 Заметка целиком прямо в чате, без захода в Notion."""
    note = await notion.read_note(page_id)
    parts = [p for p in (note["summary"], note["details"] and f"📝 Полный текст и детали\n\n{note['details']}") if p]
    text = "\n\n".join(parts) or "Заметка пустая."
    for i in range(0, len(text), 4000):  # лимит Telegram на одно сообщение
        await message.reply_text(text[i : i + 4000])
    for url in note["images"][:10]:
        try:
            await message.reply_photo(url)
        except Exception:
            log.exception("send photo failed")


# ---------- лимит запросов к ИИ для участников ----------
# Считается в памяти: после перезапуска бота счётчик обнуляется. Для защиты кредитов этого хватает.
_ai_used: dict[tuple[int, str], int] = {}


async def ai_allowed(message: Message) -> bool:
    """В личном чате id чата — это id человека. Владелица без лимита."""
    uid = message.chat_id
    if is_owner(uid):
        return True
    key = (uid, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    if _ai_used.get(key, 0) >= c.MEMBER_AI_LIMIT:
        await message.reply_text(f"⛔ Лимит {c.MEMBER_AI_LIMIT} запросов к ИИ на сегодня исчерпан, продолжим завтра.")
        return False
    _ai_used[key] = _ai_used.get(key, 0) + 1
    return True


# ---------- 🤖 Спросить ИИ по заметке ----------
# callback_data: a:<page_id> (начать)  |  aq:<page_id>:<номер> (быстрое действие)
# Какая заметка имеется в виду, бот узнаёт по ссылке на Notion внутри своего сообщения:
# так ответ и уточнения работают, даже если бот успел заснуть и проснуться.

AI_PROMPT_MARK = "🤖 Что сделать с заметкой"
AI_ANSWER_MARK = "🤖 «"
PRESETS = [
    ("📝 Кратко", "Кратко перескажи главное, 3–5 пунктов."),
    ("✅ Задачи", "Вытащи все задачи и действия чек-листом, со сроками, если они есть."),
    ("📊 Таблицей", "Сведи данные заметки в таблицу, если есть что сводить."),
    ("🌐 Перевести", "Переведи заметку на английский, а если она на английском — на русский."),
]


def _ai_page(message: Message) -> str | None:
    """Ищет в сообщении бота ссылку на заметку в Notion и достаёт из неё id страницы."""
    if not message.text or not message.text.startswith(("🤖", "✍️", "⏰", EXPAND_MARK)):
        return None
    for entity in message.entities or []:
        if entity.url and "notion" in entity.url:
            if m := re.search(r"([0-9a-f]{32})(?:\?|$)", entity.url.replace("-", "")):
                return m.group(1)
    return None


async def start_ai(message: Message, page_id: str) -> None:
    item = await notion.page_info(page_id)
    link = f'<a href="{item["url"]}">{escape(item["title"])}</a>'
    buttons = [Btn(label, callback_data=f"aq:{page_id}:{i}") for i, (label, _) in enumerate(PRESETS)]
    await message.reply_text(
        f"{AI_PROMPT_MARK} {link}?\nНажмите быстрое действие или напишите свой запрос ответом на это сообщение.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([buttons[:2], buttons[2:]]),
    )
    await message.reply_text(
        f"✍️ Свой запрос к {link}:",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=ForceReply(input_field_placeholder="например: посчитай общую сумму"),
    )


async def _ask_ai(message: Message, page_id: str, question: str, history: str = "", label: str = "") -> None:
    label = label or question
    if not await ai_allowed(message):
        return
    status = await message.reply_text("🤖 Думаю…")
    try:
        item = await own_page(message.chat_id, page_id)
        note = await notion.read_note(page_id)
        images = []
        for url in note["images"][:4]:  # оригиналы фото, чтобы ИИ сверил цифры
            try:
                images.append(await notion.download(url))
            except Exception:
                log.exception("image download failed")
        project = await project_context(item["project"])
        header = f"# {item['title']}" + (f"\nПроект: {project}" if project else "")
        context = "\n\n".join(p for p in (header, note["summary"], note["details"]) if p)
        answer = await ai.ask(context, question, images, history)
        await notion.add_answer(page_id, label, to_blocks(answer))
    except Exception as e:
        log.exception("ask failed")
        await status.edit_text(f"❌ ИИ не ответил: {e}"[:4000])
        return
    header = f'{AI_ANSWER_MARK}{escape(label[:100])}» · <a href="{item["url"]}">{escape(item["title"])}</a>\n\n'
    footer = "\n\n↩️ Ответьте на это сообщение, чтобы уточнить. Ответ сохранён в заметке."
    chunks = _chunks(tg_html(answer))
    for i, chunk in enumerate(chunks):
        # Ссылка на заметку в каждом куске: уточнять можно ответом на любой из них
        text = header + chunk + (footer if i == len(chunks) - 1 else "")
        if i == 0:
            await status.edit_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        else:
            await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_ai_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_member(q.from_user.id):
        return
    action, page_id, *rest = q.data.split(":")
    try:
        await own_page(q.from_user.id, page_id)
    except Exception as e:
        await q.message.reply_text(f"❌ {e}")
        return
    if action == "a":
        await start_ai(q.message, page_id)
    else:
        label, question = PRESETS[int(rest[0])]
        await _ask_ai(q.message, page_id, question, label=label)


# ---------- 🔎 Вопрос по многим заметкам ----------
# callback_data: q:p:<номер проекта>  |  q:d:<дней>
# Область вопроса записана в первой строке сообщения бота, поэтому ответ и уточнения переживают перезапуск.

NOTES_PROMPT_MARK = "🔎 Вопрос по "
NOTES_ANSWER_MARK = "🔎 «"
PERIODS = {7: "заметкам за неделю", 30: "заметкам за месяц"}


def _scope_label(scope: tuple[str, str | int]) -> str:
    kind, value = scope
    return f"проекту «{value}»" if kind == "p" else PERIODS.get(int(value), f"заметкам за {value} дн.")


def _scope_from(text: str) -> tuple[str, str | int] | None:
    """Достаёт область из первой строки: «🔎 Вопрос по проекту «Сайт»…» или «🔎 «вопрос» · по проекту «Сайт»…»."""
    first = text.split("\n", 1)[0]
    if not first.startswith(("🔎",)):
        return None
    if m := re.search(r"проекту «(.+?)»", first):
        return ("p", m.group(1))
    for days, label in PERIODS.items():
        if label in first:
            return ("d", days)
    return None


async def _ask_scope_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    projects = await notion.projects(uid)
    buttons = [Btn(f"📁 {p}", callback_data=f"q:p:{i}") for i, p in enumerate(projects)]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([Btn("🗂 Всё за неделю", callback_data="q:d:7"), Btn("🗂 Всё за месяц", callback_data="q:d:30")])
    return "🔎 По каким заметкам спросить ИИ?", InlineKeyboardMarkup(rows)


async def ask_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _ask_scope_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def on_scope_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_member(q.from_user.id):
        return
    _, kind, value = q.data.split(":")
    if kind == "p":
        projects = await notion.projects(q.from_user.id)
        if int(value) >= len(projects):
            await q.message.reply_text("Список проектов изменился, откройте /ask ещё раз.")
            return
        scope = ("p", projects[int(value)])
    else:
        scope = ("d", int(value))
    await q.message.reply_text(
        f"{NOTES_PROMPT_MARK}{_scope_label(scope)}: напишите вопрос ответом на это сообщение.\n"
        "Например: «что мы решили за это время?», «собери все идеи для логотипа», «какие задачи без срока?»",
        reply_markup=ForceReply(input_field_placeholder="ваш вопрос"),
    )


def _notes_word(n: int) -> str:
    """1 заметка, 3 заметки, 5 заметок."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} заметка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} заметки"
    return f"{n} заметок"


def _note_text(item: dict, note: dict) -> str:
    head = f"### «{item['title']}» ({item['created']}" + (f", {item['type']}" if item.get("type") else "") + ")"
    return "\n".join(p for p in (head, note["summary"], note["details"]) if p)


async def _ask_notes(message: Message, scope: tuple[str, str | int], question: str, history: str = "") -> None:
    kind, value = scope
    label = _scope_label(scope)
    if not await ai_allowed(message):
        return
    status = await message.reply_text(f"📚 Собираю заметки по {label}…")
    try:
        items = await notion.notes_in_scope(
            message.chat_id, project=value if kind == "p" else None, days=int(value) if kind == "d" else None
        )
        if not items:
            await status.edit_text(f"🤷 По {label} заметок нет.")
            return
        await status.edit_text(f"📚 Читаю: {_notes_word(len(items))}…")
        limiter = asyncio.Semaphore(3)  # Notion разрешает около 3 запросов в секунду

        async def read(item: dict) -> str:
            async with limiter:
                return _note_text(item, await notion.read_note(item["id"]))

        notes = await asyncio.gather(*(read(i) for i in items))
        await status.edit_text("🤖 Думаю…")
        answer, truncated = await ai.ask_notes(question, list(notes), label, history)
    except Exception as e:
        log.exception("ask notes failed")
        await status.edit_text(f"❌ ИИ не ответил: {e}"[:4000])
        return
    header = f"{NOTES_ANSWER_MARK}{escape(question[:100])}» · по {escape(label)} ({_notes_word(len(items))})\n\n"
    footer = "\n\n↩️ Ответьте на это сообщение, чтобы уточнить."
    if truncated:
        footer = "\n\n⚠️ Заметок очень много, ИИ прочитал не все: сузьте вопрос до проекта или периода." + footer
    chunks = _chunks(tg_html(answer))
    for i, chunk in enumerate(chunks):
        text = header + chunk + (footer if i == len(chunks) - 1 else "")
        if i == 0:
            await status.edit_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        else:
            await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- ✨ Раскрытие заметки под её тип: вопрос за вопросом ----------
# После выбора типа бот задаёт вопросы по одному. Ответ — просто следующее сообщение (или ответ на вопрос).
# Когда всё раскрыто или нажато «Хватит», ИИ собирает описание, его можно сохранить в заметку.
# callback_data: x:<page_id>:<номер> (начать из разбора)  |  xi:skip / xi:done / xi:stop / xi:more
#                xs:<page_id> (сохранить описание)  |  xc:<page_id> (не сохранять)

EXPAND_MARK = "✨ "
# Идущие интервью по id чата: заметка, тип, вопросы-ответы, оригиналы фото
_interviews: dict[int, dict] = {}
# Собранные описания по id сообщения: (тип, Markdown). Если бот перезапустился, берём текст из сообщения.
_drafts: dict[int, tuple[str, str]] = {}


def _draft_from_message(message: Message) -> tuple[str, str]:
    """(тип, описание) из сообщения бота: первая строка «✨ <тип> · <заметка>», дальше описание."""
    if message.message_id in _drafts:
        return _drafts[message.message_id]
    first, _, rest = (message.text or "").partition("\n")
    return first.removeprefix(EXPAND_MARK).split(" · ")[0], rest.strip()


async def _send_html(message: Message, text: str, status: Message | None = None, **kwargs) -> Message:
    """Отправляет или правит сообщение с HTML. Если Telegram не принял разметку — отправляет простым текстом,
    чтобы ответ не потерялся молча."""
    try:
        if status:
            return await status.edit_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, **kwargs)
        return await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, **kwargs)
    except BadRequest as e:
        if "parse" not in str(e).lower() and "entit" not in str(e).lower():
            raise
        plain = re.sub(r"<[^>]+>", "", text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        if status:
            return await status.edit_text(plain, disable_web_page_preview=True, **kwargs)
        return await message.reply_text(plain, disable_web_page_preview=True, **kwargs)


async def start_interview(message: Message, page_id: str) -> None:
    if not await ai_allowed(message):
        return
    status = await message.reply_text("✨ Читаю заметку…")
    try:
        item = await own_page(message.chat_id, page_id)
        note = await notion.read_note(page_id)
        images = []
        for url in note["images"][:4]:
            try:
                images.append(await notion.download(url))
            except Exception:
                log.exception("image download failed")
        titles = await notion.project_titles(item["project"], page_id, message.chat_id) if item["project"] else []
        project_text = await project_context(item["project"])
    except Exception as e:
        log.exception("interview start failed")
        await status.edit_text(f"❌ Не получилось прочитать заметку: {e}"[:4000])
        return
    _interviews[message.chat_id] = {
        "page": page_id,
        "item": item,
        "type": item["type"] or "Заметка",
        "note": "\n\n".join(p for p in (f"# {item['title']}", note["summary"], note["details"]) if p),
        "images": images,
        "titles": titles,
        "project": project_text,
        "qa": [],
        "question": None,
        "draft": "",
    }
    await _next_step(message, status)


def _interview_header(state: dict) -> str:
    item = state["item"]
    return f'{EXPAND_MARK}{escape(state["type"])} · <a href="{item["url"]}">{escape(item["title"])}</a>\n\n'


async def _next_step(message: Message, status: Message | None = None) -> None:
    state = _interviews.get(message.chat_id)
    if not state:
        return
    if status is None:
        status = await message.reply_text("✨ Думаю над следующим вопросом…")
    else:
        await status.edit_text("✨ Думаю над вопросом…")
    try:
        question = await ai.next_question(
            state["type"], state["note"], state["project"], state["titles"], state["images"], state["qa"]
        )
    except Exception as e:
        log.exception("next question failed")
        await status.edit_text(
            f"❌ ИИ не ответил: {e}"[:3500],
            reply_markup=InlineKeyboardMarkup(
                [[Btn("🔄 Ещё раз", callback_data="xi:retry"), Btn("✅ Собрать по тому, что есть", callback_data="xi:done")]]
            ),
        )
        return
    if question is None:
        await _compose(message, status)
        return
    state["question"] = question
    n = len(state["qa"]) + 1
    await _send_html(
        message,
        _interview_header(state)
        + f"<b>Вопрос {n}:</b> {escape(question)}\n\n✍️ Просто напишите ответ следующим сообщением."
        + ("" if n > 1 else f" Обычно вопросов 3–5, не больше {ai.MAX_QUESTIONS}.")
        + await _hint(message.chat_id, "interview"),
        status=status,
        reply_markup=InlineKeyboardMarkup(
            [
                [Btn("⏭ Пропустить", callback_data="xi:skip"), Btn("✅ Хватит, собрать", callback_data="xi:done")],
                [Btn("✖️ Стоп", callback_data="xi:stop"), Btn("❔", callback_data="hp:interview")],
            ]
        ),
    )


async def _compose(message: Message, status: Message | None = None) -> None:
    state = _interviews.get(message.chat_id)
    if not state:
        return
    state["question"] = None
    if status is None:
        status = await message.reply_text("✨ Собираю описание…")
    else:
        await status.edit_text("✨ Собираю описание…")
    try:
        description = await ai.compose(
            state["type"], state["note"], state["project"], state["titles"], state["images"], state["qa"], state["draft"]
        )
    except Exception as e:
        log.exception("compose failed")
        await status.edit_text(
            f"❌ ИИ не собрал описание: {e}"[:3500],
            reply_markup=InlineKeyboardMarkup([[Btn("🔄 Ещё раз", callback_data="xi:done")]]),
        )
        return
    state["draft"] = description
    body = tg_html(description)
    header = _interview_header(state)
    tail = "\n\n✍️ Хотите что-то поправить — напишите следующим сообщением."
    if len(header) + len(body) + len(tail) > 4000:
        body = body[: 4000 - len(header) - len(tail) - 60].rsplit("\n", 1)[0] + "\n… (полностью — после сохранения в Notion)"
        body = re.sub(r"<pre>(?![\s\S]*</pre>)[\s\S]*$", "", body)  # не оставляем незакрытый <pre>
    sent = await _send_html(
        message,
        header + body + tail,
        status=status,
        reply_markup=InlineKeyboardMarkup(
            [
                [Btn("✅ Сохранить в заметку", callback_data=f"xs:{state['page']}")],
                [Btn("❓ Ещё вопрос", callback_data="xi:more"), Btn("✖️ Не надо", callback_data=f"xc:{state['page']}")],
            ]
        ),
    )
    _drafts[getattr(sent, "message_id", status.message_id)] = (state["type"], description)


async def interview_answer(message: Message) -> bool:
    """Если идёт интервью, сообщение — это ответ на вопрос или правка собранного описания. True, если обработали."""
    state = _interviews.get(message.chat_id)
    if not state:
        return False
    if state["question"]:
        state["qa"].append((state["question"], message.text))
        state["question"] = None
        await _next_step(message)
    else:
        state["qa"].append(("Правка к описанию", message.text))
        await _compose(message)
    return True


async def on_interview_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not is_member(q.from_user.id):
        return
    action = q.data.removeprefix("xi:")
    state = _interviews.get(q.message.chat_id)
    if not state:
        await q.edit_message_reply_markup(None)
        await q.message.reply_text("Этот разговор уже закончился. Начните заново из разбора: тип → «✨ Раскрыть».")
        return
    await q.edit_message_reply_markup(None)
    if action == "stop":
        _interviews.pop(q.message.chat_id, None)
        await q.message.reply_text("Ок, остановились. Заметка осталась как была.")
    elif action == "skip":
        state["qa"].append((state["question"] or "вопрос", "(пропущено)"))
        state["question"] = None
        await _next_step(q.message)
    elif action in ("more", "retry"):
        await _next_step(q.message)
    else:  # done
        await _compose(q.message)


async def on_expand_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_member(q.from_user.id):
        await q.answer()
        return
    action, page_id = q.data.split(":")[:2]
    if action == "xc":
        await q.answer()
        _drafts.pop(q.message.message_id, None)
        _interviews.pop(q.message.chat_id, None)
        await q.edit_message_reply_markup(None)
        return
    try:
        await own_page(q.from_user.id, page_id)
        type_name, draft = _draft_from_message(q.message)
        await notion.add_expansion(page_id, type_name, to_blocks(draft))
    except Exception as e:
        log.exception("save expansion failed")
        await _fail(q, e)
        return
    await _ack(q)
    _drafts.pop(q.message.message_id, None)
    _interviews.pop(q.message.chat_id, None)
    await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("✅ Сохранено в заметке", callback_data="noop")]]))


# ---------- ⏰ сроки и напоминания ----------
# callback_data: w:<page>:<номер|-> (меню срока)  |  wv:<page>:<номер|->:<t|d1|w1> (быстрый срок)
#                wc:<page>:<номер|-> (своя дата)  |  wx:<page>:<номер|-> (без срока)
#                dl:ok:<page> (готово / закрыта)  |  dl:sn:<page> (перенести)  |  dl:p1h / dl:p1d / dl:p7d:<page>
#                dl:x:<page> (неактуально — убрать срок)  |  ov (просроченные)  |  hd:… (🔥 горящие дедлайны, см. ниже)
# «номер» — позиция в разборе, куда вернуться; «-» — сообщение после сохранения заметки.

WHEN_PROMPT_MARK = "⏰ Срок для "


def _quick_when(code: str, now: datetime, settings: dict, current: str | None = None) -> str:
    if code == "t":
        hh, mm = map(int, settings["evening"].split(":"))
        at = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return (at if at > now else now + timedelta(hours=1)).replace(second=0, microsecond=0).isoformat()
    if code == "p1h":
        return (now + timedelta(hours=1)).replace(second=0, microsecond=0).isoformat()
    days = {"d1": 1, "p1d": 1, "w1": 7, "p7d": 7}[code]
    if current and "T" in current:
        # У срока было время: переносим на тот же час
        at = datetime.fromisoformat(current).astimezone(now.tzinfo)
        return datetime.combine(now.date() + timedelta(days=days), at.time(), now.tzinfo).isoformat()
    return (now.date() + timedelta(days=days)).isoformat()


async def _after_when(q, page_id: str, where: str, uid: int) -> None:
    """Вернуть экран, откуда пришли: карточку разбора, карточку заметки (c) или сообщение о сохранённой заметке."""
    if where in ("c", "sw"):
        text, kb = await (_note_card(uid, page_id) if where == "c" else _sweep_view(uid))
        await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    if where != "-":
        text, kb = await _review_view(uid, int(where))
        await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    item = await notion.page_info(page_id)
    lines = [ln for ln in (q.message.text_html or "").split("\n") if not ln.startswith("⏰")]
    if item["when"]:
        lines.insert(min(2, len(lines)), f"⏰ Напомню: {escape(await _when_label(uid, item['when']))}")
    await _edit(q, 
        "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        reply_markup=_panel(page_id, item["project"], item["when"]),
    )


async def on_when_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, page_id, where, *rest = q.data.split(":") + [""]
    try:
        item = await own_page(uid, page_id)
        settings = await scheduler.get_settings(uid)
        now = scheduler.local_now(settings)
        if action == "w":
            await q.answer()
            rows = [
                [Btn("Сегодня вечером", callback_data=f"wv:{page_id}:{where}:t"), Btn("Завтра", callback_data=f"wv:{page_id}:{where}:d1")],
                [Btn("Через неделю", callback_data=f"wv:{page_id}:{where}:w1"), Btn("✍️ Своя дата", callback_data=f"wc:{page_id}:{where}")],
            ]
            back = {"-": f"nx:{page_id}", "c": f"nc:{page_id}", "sw": "sw:go"}.get(where, f"r:{where}")
            tail = [Btn("↩️ Назад", callback_data=back)]
            if item["when"]:
                tail.insert(0, Btn("✖️ Без срока", callback_data=f"wx:{page_id}:{where}"))
            rows.append(tail)
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
            return
        if action == "wc":
            await q.answer()
            await q.message.reply_text(
                f'{WHEN_PROMPT_MARK}<a href="{item["url"]}">{escape(item["title"])}</a>: напишите ответом на это сообщение.\n'
                "Например: «завтра в 15», «пятница 18:00», «15.10», «через 2 часа».",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=ForceReply(input_field_placeholder="пятница 18:00"),
            )
            return
        when = None if action == "wx" else _quick_when(rest[0], now, settings, item["when"])
        await notion.set_when(page_id, when)
        await q.answer(f"⏰ {await _when_label(uid, when)}" if when else "Срок убран")
        await _after_when(q, page_id, where, uid)
    except Exception as e:
        log.exception("when button failed")
        await _fail(q, e)


async def _when_reply(message: Message, page_id: str) -> None:
    """Ответ на «⏰ Срок для …»: разбираем сами, что не поняли — отдаём ИИ."""
    uid = message.chat_id
    try:
        item = await own_page(uid, page_id)
        now = scheduler.local_now(await scheduler.get_settings(uid))
        parsed = whenparse.parse(message.text, now)
        when = parsed.iso() if parsed else await ai.parse_when(message.text, now)
        if not when:
            await message.reply_text("Не понял срок. Пример: «завтра в 15», «пятница 18:00», «15.10».")
            return
        await notion.set_when(page_id, when)
    except Exception as e:
        log.exception("when reply failed")
        await message.reply_text(f"❌ Не получилось поставить срок: {e}"[:4000])
        return
    await message.reply_text(
        f'⏰ Срок для «{escape(item["title"])}»: {escape(await _when_label(uid, when))} ✓',
        parse_mode=ParseMode.HTML,
        reply_markup=_panel(page_id, item["project"], when),
    )


async def on_deadline_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    try:
        if parts[0] == "ov":
            await q.answer()
            await send_overdue(q.get_bot(), uid)
            return
        action, page_id = parts[1], parts[2]
        item = await own_page(uid, page_id)
        if action == "ok":
            await notion.set_done(page_id)
            await q.answer((await styles.line(uid, "praise")) or "Готово ✓")
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("✅ Готово", callback_data="noop")]]))
            return
        if action == "x":
            await notion.set_when(page_id, None)
            await q.answer("Срок убран, больше не напомню")
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("🗑 Неактуально: срок убран", callback_data="noop")]]))
            return
        if action == "sn":
            await q.answer()
            await q.edit_message_reply_markup(
                InlineKeyboardMarkup(
                    [
                        [Btn("+1 час", callback_data=f"dl:p1h:{page_id}"), Btn("Завтра", callback_data=f"dl:p1d:{page_id}")],
                        [Btn("Через неделю", callback_data=f"dl:p7d:{page_id}"), Btn("✍️ Своя дата", callback_data=f"wc:{page_id}:-")],
                    ]
                )
            )
            return
        settings = await scheduler.get_settings(uid)
        when = _quick_when(action, scheduler.local_now(settings), settings, item["when"])
        await notion.set_when(page_id, when)
        label = await _when_label(uid, when)
        await q.answer(f"Перенесено: {label}")
        await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn(f"⏰ Перенесено: {label}", callback_data="noop")]]))
    except Exception as e:
        log.exception("deadline button failed")
        await _fail(q, e)


async def send_overdue(bot, uid: int) -> None:
    """Просроченные невыполненные заметки — каждая отдельным сообщением с кнопками."""
    settings = await scheduler.get_settings(uid)
    items = await scheduler.overdue(uid, settings)
    if not items:
        await bot.send_message(uid, await styles.wrap(uid, "empty", "🎉 Просроченного нет!", replace=True))
        return
    for item in items[:10]:
        await bot.send_message(
            uid,
            f'🔥 <a href="{item["url"]}">{escape(item["title"])}</a> — срок был {escape(await _when_label(uid, item["when"]))}',
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=scheduler.reminder_markup(item["id"]),
        )


# ---------- 🧹 навести порядок: разложить заметки по сферам и проектам ----------
# ИИ предлагает план (заметкам без проекта — проект, при необходимости новые проекты, проектам без сферы — сферу),
# человек подтверждает всё сразу или по группам. Ничего не удаляется: только ставятся проекты и сферы.
# callback_data: td:plan | td:all | td:step | td:y | td:s | td:no

TIDY_LIMIT = 80  # заметок за один раз
_tidy: dict[int, dict] = {}


def tidy_offer_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[Btn("🧹 Показать план", callback_data="td:plan"), Btn("Не сейчас", callback_data="td:no")]])


async def _tidy_build(uid: int) -> dict | None:
    notes = await notion.notes_without_project(uid, TIDY_LIMIT)
    projects = await notion.project_list(uid)
    areas = await notion.spheres()
    area_name = {a["id"]: a["name"] for a in areas}
    plan = await ai.tidy_plan(
        [a["name"] for a in areas],
        [(p["name"], area_name.get(p["sphere_id"] or "", "")) for p in projects],
        [(n["title"], n.get("type") or n.get("ai_type") or "") for n in notes],
    ) if notes or any(not p["sphere_id"] for p in projects) else {"notes": [], "new_projects": [], "spheres": []}  # fmt: skip
    new = dict(plan["new_projects"])
    sphere_of = {p["name"]: area_name.get(p["sphere_id"] or "", "") for p in projects} | new
    groups: dict[str, list[dict]] = {}
    for n, project in plan["notes"]:
        groups.setdefault(project, []).append(notes[n - 1])
    # сферы по алфавиту, проекты без сферы — в конце
    ordered = sorted(groups, key=lambda name: (not sphere_of.get(name), (sphere_of.get(name) or "").lower(), name.lower()))
    steps = [{"project": name, "sphere": sphere_of.get(name, ""), "new": name in new, "notes": groups[name]} for name in ordered]
    manageable = {p["name"] for p in projects if _can_manage(uid, p)}
    sphere_steps = [(p, a) for p, a in plan["spheres"] if p in manageable]
    if sphere_steps:
        steps.append({"spheres": sphere_steps})
    if not steps:
        return None
    return {"steps": steps, "i": 0, "left": len(notes) - len(plan["notes"]), "applied": [0, 0, 0]}


def _titles(notes: list[dict], limit: int = 3) -> str:
    shown = ", ".join(f"«{escape(n['title'][:40])}»" for n in notes[:limit])
    return shown + (f" и ещё {len(notes) - limit}" if len(notes) > limit else "")


def _tidy_overview(plan: dict) -> str:
    lines, current = [], None
    for step in plan["steps"]:
        if "spheres" in step:
            lines.append("\n🗂 <b>Сферы проектам:</b> " + ", ".join(f"«{escape(p)}» → {escape(a)}" for p, a in step["spheres"]))
            continue
        if step["sphere"] != current:
            current = step["sphere"]
            lines.append(f"\n<b>{escape(current or '📁 Без сферы')}</b>")
        mark = "🆕" if step["new"] else "📁"
        lines.append(f"{mark} {escape(step['project'])} ← {len(step['notes'])}: {_titles(step['notes'])}")
    left = f"\n\nНе нашла, куда положить: {plan['left']} — останутся во входящих." if plan["left"] else ""
    return (
        "🧹 <b>План: как разложить заметки</b>\nНичего не удаляю — только ставлю проекты и сферы. 🆕 — новый проект.\n"
        + "\n".join(lines) + left
    )[:3900]


def _tidy_step_view(plan: dict) -> tuple[str, InlineKeyboardMarkup]:
    i, steps = plan["i"], plan["steps"]
    step = steps[i]
    head = f"🧹 <b>Шаг {i + 1} из {len(steps)}</b>\n\n"
    if "spheres" in step:
        body = "🗂 Поставить сферы проектам?\n" + "\n".join(f"• «{escape(p)}» → {escape(a)}" for p, a in step["spheres"])
    else:
        where = f"{escape(step['sphere'] or '📁 Без сферы')} → {'🆕 новый проект ' if step['new'] else '📁 '}{escape(step['project'])}"
        body = f"{where}\n\n" + "\n".join(f"• {escape(n['title'])}" for n in step["notes"][:20])
        if len(step["notes"]) > 20:
            body += f"\n…и ещё {len(step['notes']) - 20}"
    kb = InlineKeyboardMarkup([
        [Btn("✅ Да", callback_data="td:y"), Btn("⏭ Пропустить", callback_data="td:s")],
        [Btn("✋ Хватит", callback_data="td:no")],
    ])  # fmt: skip
    return (head + body)[:3900], kb


async def _tidy_apply(bot, uid: int, step: dict, applied: list[int]) -> None:
    areas = {a["name"]: a["id"] for a in await notion.spheres()}
    if "spheres" in step:
        for name, area in step["spheres"]:
            project = await notion.get_project(name)
            if project and _can_manage(uid, project) and area in areas:
                await notion.update_project(project["id"], sphere_id=areas[area])
                applied[2] += 1
        return
    if step["new"]:
        await notion.add_projects([step["project"]], uid)
        project = await notion.get_project(step["project"])
        if project and step["sphere"] in areas:
            await notion.update_project(project["id"], sphere_id=areas[step["sphere"]])
        applied[1] += 1
    for note in step["notes"]:
        await own_page(uid, note["id"])
        await _file(bot, uid, note["id"], step["project"])
        applied[0] += 1


def _tidy_summary(applied: list[int]) -> str:
    notes, new, areas = applied
    if not any(applied):
        return "Ничего не меняла. Захочешь — /tidy."
    parts = [f"заметок разложено: {notes}"] + ([f"новых проектов: {new}"] if new else []) + ([f"сфер проставлено: {areas}"] if areas else [])
    return "✅ Готово!\n" + ", ".join(parts) + ".\nВсё видно в /projects и в Notion.\nПроверить, не повторяют ли цели друг друга: /overlaps"


async def tidy_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🧹 Разложить заметки без проекта по сферам и проектам? Сначала покажу план — без твоего ✅ ничего не трону.",
        reply_markup=tidy_offer_markup(),
    )


async def on_tidy_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action = q.data.split(":")[1]
    try:
        if action == "no":
            _tidy.pop(uid, None)
            await q.answer()
            await _edit(q, "Хорошо, в другой раз. Навести порядок: /tidy", reply_markup=None)
            return
        if action == "plan":
            await q.answer()
            if not await ai_allowed(q.message):
                return
            await _edit(q, "🧹 Смотрю заметки и проекты…", reply_markup=None)
            plan = await _tidy_build(uid)
            if not plan:
                await _edit(q, await styles.wrap(uid, "empty", "🎉 Всё уже разложено.\nЗаметки по проектам и сферам — менять нечего.", replace=True), reply_markup=None)
                return
            _tidy[uid] = plan
            kb = InlineKeyboardMarkup([
                [Btn("✅ Разложить всё", callback_data="td:all"), Btn("👀 По шагам", callback_data="td:step")],
                [Btn("✖️ Не сейчас", callback_data="td:no")],
            ])  # fmt: skip
            await _edit(q, _tidy_overview(plan), reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        plan = _tidy.get(uid)
        if not plan:
            await q.answer("План устарел — покажу заново: /tidy", show_alert=True)
            return
        if action == "all":
            await q.answer()
            await _edit(q, "🧹 Раскладываю…", reply_markup=None)
            for step in plan["steps"][plan["i"]:]:
                await _tidy_apply(q.get_bot(), uid, step, plan["applied"])
            _tidy.pop(uid, None)
            await _edit(q, await styles.wrap(uid, "ok", _tidy_summary(plan["applied"]), replace=True), reply_markup=None)
            return
        if action in ("y", "s"):
            if action == "y":
                await _tidy_apply(q.get_bot(), uid, plan["steps"][plan["i"]], plan["applied"])
            plan["i"] += 1
            await q.answer("Готово ✓" if action == "y" else "Пропущено")
            if plan["i"] >= len(plan["steps"]):
                _tidy.pop(uid, None)
                await _edit(q, await styles.wrap(uid, "ok", _tidy_summary(plan["applied"]), replace=True), reply_markup=None)
                return
        else:
            await q.answer()
        text, kb = _tidy_step_view(plan)
        await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.exception("tidy failed")
        await _fail(q, e)


# ---------- 📒 все заметки: список с фильтрами и карточка заметки ----------
# Список своих заметок (по сфере, проекту, типу, открытые или закрытые) по 8 на страницу; номер — карточка заметки,
# где её можно закрыть, поставить срок, положить в проект, задать тип, показать, спросить ИИ, раскрыть или удалить.
# callback_data: nb:a | nb:np (без проекта) | nb:s:<сфера> | nb:p:<проект> | nb:t:<тип> | nb:pg:<страница> | nb:cl | nb:f | nb:back
#                nc:<page> | nc:<page>:<dn|un|pj|ty|x|del|delok> | nc:<page>:pg:<группа> | nc:<page>:pp:<проект> | nc:<page>:tt:<тип>

BROWSE_PAGE = 8
_browse: dict[int, dict] = {}


async def _browse_load(uid: int, state: dict) -> None:
    done = True if state["closed"] else False
    state["items"] = await notion.browse_notes(uid, state.get("project_ids"), state.get("type"), done)
    state["page"] = 0


async def _browse_set(uid: int, kind: str, arg: str | None) -> dict:
    """Новый фильтр списка: a — все, np — без проекта, s — сфера (номер), p — проект (id), t — тип (номер)."""
    state = {"closed": (_browse.get(uid) or {}).get("closed", False)}
    if kind == "np":
        state.update(title="без проекта", project_ids=[])
    elif kind == "s":
        areas = await notion.spheres()
        area = areas[int(arg)] if arg != "-" else None
        projects = [p for p in await notion.project_list(uid, include_closed=True) if p["sphere_id"] == (area["id"] if area else None)]
        state.update(title=area["name"] if area else "📁 Без сферы", project_ids=[p["id"] for p in projects], kind=("s", arg))
        if not projects:
            state["project_ids"] = ["0" * 32]  # проектов в сфере нет — и заметок нет
    elif kind == "p":
        project = await notion.get_project(arg)
        if not project or not notion.can_see(project, uid):
            raise PermissionError("Этот проект недоступен.")
        state.update(title=f"📁 {project['name']}", project_ids=[project["id"]])
    elif kind == "t":
        name = (await notion.types())[int(arg)]
        state.update(title=name, type=name)
    else:
        state.update(title="все")
    await _browse_load(uid, state)
    _browse[uid] = state
    return state


def _note_line(item: dict, uid_now) -> str:
    mark = "✅" if item.get("done") else ("⏰" if item.get("when") else "▫️")
    bits = [f"📁 {escape(item['project'])}" if item.get("project") else "", escape(item.get("type") or "")]
    tail = " · ".join(b for b in bits if b)
    return f"{mark} {escape(item['title'])}" + (f" — {tail}" if tail else "")


async def _browse_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    state = _browse[uid]
    items, page = state["items"], state["page"]
    pages = max(1, -(-len(items) // BROWSE_PAGE))
    chunk = items[page * BROWSE_PAGE : (page + 1) * BROWSE_PAGE]
    status = "закрытые" if state["closed"] else "открытые"
    head = f"📒 <b>Заметки: {escape(state['title'])}</b> · {status} · {len(items)}{'+' if len(items) >= 100 else ''}"
    if not chunk:
        text = head + "\n\n" + await styles.wrap(uid, "empty", "Здесь пока пусто.", html=True, replace=True)
    else:
        lines = [f"{page * BROWSE_PAGE + k}. {_note_line(it, None)}" for k, it in enumerate(chunk, 1)]
        text = head + (f" · стр. {page + 1}/{pages}" if pages > 1 else "") + "\n\n" + "\n".join(lines) + "\n\nНажми номер — карточка заметки."
    buttons = [Btn(str(page * BROWSE_PAGE + k), callback_data=f"nc:{it['id']}") for k, it in enumerate(chunk, 1)]
    rows = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
    nav = []
    if page > 0:
        nav.append(Btn("◀️", callback_data=f"nb:pg:{page - 1}"))
    if page + 1 < pages:
        nav.append(Btn("▶️", callback_data=f"nb:pg:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([Btn("🔎 Фильтр", callback_data="nb:f"), Btn("▫️ Открытые" if state["closed"] else "✅ Закрытые", callback_data="nb:cl")])
    rows.append([Btn("↩️ В меню", callback_data="m:home")])
    return text, InlineKeyboardMarkup(rows)


async def _filter_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    areas = await notion.spheres()
    types = await notion.types()
    rows = [[Btn("📒 Все", callback_data="nb:a"), Btn("📭 Без проекта", callback_data="nb:np")]]
    sb = [Btn(a["name"], callback_data=f"nb:s:{i}") for i, a in enumerate(areas)] + [Btn("📁 Без сферы", callback_data="nb:s:-")]
    rows += [sb[i : i + 2] for i in range(0, len(sb), 2)]
    tb = [Btn(t, callback_data=f"nb:t:{i}") for i, t in enumerate(types)]
    rows += [tb[i : i + 2] for i in range(0, len(tb), 2)]
    rows.append([Btn("↩️ К списку", callback_data="nb:back")])
    return "🔎 Какие заметки показать? Сфера, тип — или все. Заметки одного проекта: карточка проекта → «📒 Заметки».", InlineKeyboardMarkup(rows)


async def _note_card(uid: int, page_id: str) -> tuple[str, InlineKeyboardMarkup]:
    item = await own_page(uid, page_id)
    body = await notion.preview(page_id, 400)
    when = f"\n⏰ {escape(await _when_label(uid, item['when']))}" if item.get("when") else ""
    text = (
        f'<a href="{item["url"]}">{escape(item["title"])}</a>\n'
        f"{'✅ закрыта' if item.get('done') else '▫️ открыта'} · 📁 {escape(item.get('project') or 'без проекта')}"
        f" · 🏷 {escape(item.get('type') or 'без типа')}{when}\n\n{escape(body)}"
    )
    pid = page_id
    rows = [
        [Btn("↩️ Открыть снова" if item.get("done") else "✅ Закрыть", callback_data=f"nc:{pid}:{'un' if item.get('done') else 'dn'}"),
         Btn("⏰ Срок", callback_data=f"w:{pid}:c")],
        [Btn("📁 Проект", callback_data=f"nc:{pid}:pj"), Btn("🏷 Тип", callback_data=f"nc:{pid}:ty")],
        [Btn("👁 Показать", callback_data=f"v:{pid}"), Btn("🤖 Спросить ИИ", callback_data=f"a:{pid}")],
        [Btn("✨ Раскрыть", callback_data=f"nc:{pid}:x"), Btn("🗑 Удалить", callback_data=f"nc:{pid}:del")],
    ]  # fmt: skip
    if uid in _browse:
        rows.append([Btn("↩️ К списку", callback_data="nb:back")])
    return text, InlineKeyboardMarkup(rows)


async def notes_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    await _browse_set(uid, "a", None)
    text, kb = await _browse_view(uid)
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_browse_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, *rest = q.data.split(":")[1:]
    try:
        await q.answer()
        if action == "f":
            text, kb = await _filter_view(uid)
            await _edit(q, text, reply_markup=kb)
            return
        if action in ("a", "np", "s", "p", "t"):
            await _browse_set(uid, action, rest[0] if rest else None)
        elif uid not in _browse:
            await _browse_set(uid, "a", None)
        elif action == "pg":
            _browse[uid]["page"] = int(rest[0])
        elif action == "cl":
            _browse[uid]["closed"] = not _browse[uid]["closed"]
            await _browse_load(uid, _browse[uid])
        elif action == "back":
            await _browse_load(uid, _browse[uid])
        text, kb = await _browse_view(uid)
    except Exception as e:
        log.exception("browse failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_card_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    page_id, *rest = q.data.split(":")[1:]
    action = rest[0] if rest else "show"
    try:
        await own_page(uid, page_id)
        if action in ("dn", "un"):
            await notion.set_done(page_id, action == "dn")
            await q.answer(((await styles.line(uid, "praise")) or "Закрыта ✓") if action == "dn" else "Снова открыта")
        elif action == "pj":
            groups = await _project_groups(uid)
            if not groups:
                await q.answer("Проектов пока нет: /addproject", show_alert=True)
                return
            await q.answer()
            if len(groups) > 1:
                buttons = [Btn(f"{name} ({len(ps)})", callback_data=f"nc:{page_id}:pg:{g}") for g, (name, ps) in enumerate(groups)]
            else:
                buttons = [Btn(f"📁 {p}", callback_data=f"nc:{page_id}:pp:{i}") for i, p in groups[0][1]]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)] + [[Btn("↩️ Назад", callback_data=f"nc:{page_id}")]]
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
            return
        elif action == "pg":
            await q.answer()
            groups = await _project_groups(uid)
            g = min(int(rest[1]), len(groups) - 1)
            buttons = [Btn(f"📁 {p}", callback_data=f"nc:{page_id}:pp:{i}") for i, p in groups[g][1]]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)] + [[Btn("↩️ Сферы", callback_data=f"nc:{page_id}:pj")]]
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
            return
        elif action == "pp":
            projects = await notion.projects(uid)
            if int(rest[1]) >= len(projects):
                await q.answer("Список проектов изменился, попробуйте ещё раз")
                return
            await _file(q.get_bot(), uid, page_id, projects[int(rest[1])])
            await _ack(q, f"→ {projects[int(rest[1])]}")
        elif action == "ty":
            await q.answer()
            buttons = [Btn(t, callback_data=f"nc:{page_id}:tt:{i}") for i, t in enumerate(await notion.types())]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)] + [[Btn("↩️ Назад", callback_data=f"nc:{page_id}")]]
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
            return
        elif action == "tt":
            name = (await notion.types())[int(rest[1])]
            await notion.set_type(page_id, name)
            await _ack(q, f"{name} ✓")
        elif action == "x":
            await q.answer()
            await start_interview(q.message, page_id)
            return
        elif action == "del":
            await q.answer()
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[
                Btn("Да, удалить", callback_data=f"nc:{page_id}:delok"), Btn("Отмена", callback_data=f"nc:{page_id}")]]))  # fmt: skip
            return
        elif action == "delok":
            await notion.trash(page_id)
            await q.answer("Удалено (можно восстановить из корзины Notion)")
            if uid in _browse:
                await _browse_load(uid, _browse[uid])
                text, kb = await _browse_view(uid)
                await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            else:
                await _edit(q, "🗑 Заметка удалена.", reply_markup=None)
            return
        else:
            await q.answer()
        text, kb = await _note_card(uid, page_id)
    except Exception as e:
        log.exception("note card failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- 🧽 перебрать все заметки: по одной, от самых старых, закрыть или удалить ----------
# Как вечерний разбор, но по всем открытым заметкам. Место, где остановились, хранится в «Служебном» (sweep:<uid>):
# это время создания последней просмотренной заметки, следующий раз продолжаем с более новых.
# callback_data: sw:go (показать текущую) | sw:re (с самой старой) | sw:x (хватит) | sw:<dn|del|k>:<page>

_sweep: dict[int, list[dict]] = {}  # открытые заметки человека, загруженные на этот проход


async def _sweep_cursor(uid: int) -> str:
    return await notion.get_value(f"sweep:{uid}") or ""


async def _sweep_view(uid: int, reload: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    if reload or uid not in _sweep:
        _sweep[uid] = await notion.open_notes(uid)
    items, cursor = _sweep[uid], await _sweep_cursor(uid)
    rest = [i for i in items if i.get("created_at", "") > cursor]
    if not rest:
        _sweep.pop(uid, None)
        if not items:
            return await styles.wrap(uid, "all_done", "🎉 Открытых заметок нет — всё закрыто!", html=True, replace=True), None
        return (
            f"🧽 Дошли до самой новой заметки 🎉\nОткрытыми остались {len(items)} — это те, что ты решила оставить.",
            InlineKeyboardMarkup([[Btn("🔁 Пройти снова с самой старой", callback_data="sw:re")]]),
        )
    item = rest[0]
    k = len(items) - len(rest) + 1
    body = await notion.preview(item["id"], 400)
    kids = await notion.children(item["id"])
    bits = [f"📁 {escape(item['project'])}" if item.get("project") else "📭 без проекта", f"🏷 {escape(item.get('type') or 'без типа')}"]
    if item.get("when"):
        bits.append(f"⏰ {escape(await _when_label(uid, item['when']))}")
    created = ".".join(reversed(item.get("created", "").split("-")))
    text = (
        f"🧽 <b>Перебираем заметки</b> · {k} из {len(items)} · от {created}\n\n"
        f'<a href="{item["url"]}">{escape(item["title"])}</a>\n{" · ".join(bits)}'
        + ("\n🧩 часть большой заметки" if item.get("parent_id") else "")
    )
    if kids:
        ready = sum(1 for x in kids if x["done"])
        text += f"\n🧩 Подзадачи: {ready} из {len(kids)} готово\n" + "\n".join(f"{'✅' if x['done'] else '▫️'} {escape(x['title'])}" for x in kids)
    text += f"\n\n{escape(body)}"
    pid = item["id"]
    rows = [
        [Btn("✅ Сделано, закрыть", callback_data=f"sw:dn:{pid}"), Btn("🗑 Удалить" + (" всё" if kids else ""), callback_data=f"sw:del:{pid}")],
        [Btn("👍 Оставить", callback_data=f"sw:k:{pid}"), Btn("⏰ Срок", callback_data=f"w:{pid}:sw")],
        [Btn("👁 Целиком", callback_data=f"v:{pid}"), Btn("✖️ Хватит", callback_data="sw:x")],
    ]
    if k > 1:  # до этой заметки остались те, что решили оставить: можно пройти их ещё раз
        rows.append([Btn("🔁 Начать с самой старой", callback_data="sw:re")])
    return text, InlineKeyboardMarkup(rows)


async def _sweep_done(uid: int, page_id: str, ids: set[str]) -> None:
    """Заметку (и её подзадачи) закрыли, удалили или оставили: убираем из прохода и двигаем место, где остановились."""
    item = next((i for i in _sweep.get(uid, []) if i["id"] == page_id), None) or await notion.page_info(page_id)
    if item.get("created_at", "") > await _sweep_cursor(uid):
        await notion.set_value(f"sweep:{uid}", item["created_at"])
    if uid in _sweep:
        _sweep[uid] = [i for i in _sweep[uid] if i["id"] not in ids]


async def sweep_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    text, kb = await _sweep_view(uid, reload=True)
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_sweep_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, *rest = q.data.split(":")[1:]
    try:
        if action == "x":
            await q.answer()
            left = len([i for i in _sweep.pop(uid, []) if i.get("created_at", "") > await _sweep_cursor(uid)])
            await _edit(q, f"🧽 Остановились. Осталось посмотреть: {left}. Продолжу с этого места — /sweep или меню → «📒 Все заметки» → «🧽 Перебрать все».")
            return
        if action == "re":
            await notion.set_value(f"sweep:{uid}", "")
            await q.answer()
            text, kb = await _sweep_view(uid, reload=True)
        elif action in ("dn", "del", "k"):
            page_id = rest[0]
            await own_page(uid, page_id)
            ids = {page_id}
            if action != "k":
                kids = [x["id"] for x in await notion.children(page_id)]
                for kid in kids:  # большая заметка закрывается или удаляется вместе со своими подзадачами
                    await (notion.set_done(kid, True) if action == "dn" else notion.trash(kid))
                await (notion.set_done(page_id, True) if action == "dn" else notion.trash(page_id))
                ids.update(kids)
            await _sweep_done(uid, page_id, ids)
            if action == "dn":
                await q.answer((await styles.line(uid, "praise")) or "Закрыта ✓")
            elif action == "del":
                await q.answer("🗑 Удалено (можно восстановить из корзины Notion)")
            else:
                await q.answer("Оставили 👍")
            text, kb = await _sweep_view(uid)
        else:
            await q.answer()
            text, kb = await _sweep_view(uid, reload=action == "st")
    except Exception as e:
        log.exception("sweep failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- 🖨 все заметки в PDF для печати и ✏️ зачёркнутое по фото ----------
# Печать: открытые заметки по сферам и проектам, большие заметки — с подзадачами, у каждой номер «#12». Какой номер какой
# заметке соответствует, хранится в «Служебном» (print:<uid>), пока не распечатаешь заново.
# Зачёркнутое: /crossed → фото листов (или номера текстом) → ИИ находит вычеркнутые → подтвердить: удалить или закрыть.
# callback_data: pf:make | cr:go | cr:<del|dn|pick|show|x> | cr:t:<номер>

CROSSED_WAIT = 30 * 60  # сколько минут после /crossed фото считаются распечаткой, а не новой заметкой
NUMBERS_RE = re.compile(r"[#№\d\s,;.и]+")
_crossing: dict[int, float] = {}  # кто сейчас присылает фото распечатки: до какого времени (unix), копия — crossing:<uid>
_crossed: dict[int, dict] = {}  # найденные номера: {"map": {номер: id}, "titles": {номер: название}, "sel": {номера}}


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many


async def _print_groups(uid: int) -> tuple[list, dict[int, str], int]:
    """Открытые заметки для печати: [(сфера, [(проект, [заметка с подзадачами])])], номер → id, сколько всего."""
    items = await notion.open_notes(uid)
    open_ids = {i["id"] for i in items}
    sem = asyncio.Semaphore(6)

    async def summary(item: dict) -> None:
        async with sem:
            item["summary"] = await notion.preview(item["id"], 300)
        item["when_label"] = (await _when_label(uid, item["when"])) if item.get("when") else ""

    await asyncio.gather(*(summary(i) for i in items))
    kids: dict[str, list[dict]] = {}
    for i in items:
        if i.get("parent_id") in open_ids:
            kids.setdefault(i["parent_id"], []).append(i)
    projects = {p["id"]: p for p in await notion.project_list(uid, include_closed=True)}
    areas = await notion.spheres()
    area_names = {a["id"]: a["name"] for a in areas}
    tree: dict[str, dict[str, list[dict]]] = {}
    for i in items:
        if i.get("parent_id") in open_ids:
            continue
        project = projects.get(i.get("project_id") or "")
        sphere = area_names.get((project or {}).get("sphere_id") or "") or ("📁 Без сферы" if project else "📭 Без проекта")
        tree.setdefault(sphere, {}).setdefault(project["name"] if project else "", []).append(i)
    order = [a["name"] for a in areas if a["name"] in tree] + [s for s in ("📁 Без сферы", "📭 Без проекта") if s in tree]
    numbers: dict[int, str] = {}
    groups = []
    for sphere in order:
        block = []
        for project in sorted(tree[sphere], key=lambda p: (not p, p.lower())):
            notes = []
            for i in tree[sphere][project]:
                numbers[len(numbers) + 1] = i["id"]
                entry = {**i, "num": len(numbers), "children": []}
                for k in kids.get(i["id"], []):
                    numbers[len(numbers) + 1] = k["id"]
                    entry["children"].append({**k, "num": len(numbers), "children": []})
                if entry["children"]:
                    ready = len([x for x in await notion.children(i["id"]) if x["done"]])
                    total = ready + len(entry["children"])
                    entry["type"] = f"{ready} из {total} готово"
                notes.append(entry)
            block.append((project, notes))
        groups.append((sphere, block))
    return groups, numbers, len(items)


async def _send_print(message: Message, uid: int) -> None:
    status = await message.reply_text("🖨 Собираю все заметки в PDF…")
    try:
        groups, numbers, total = await _print_groups(uid)
        if not total:
            await status.edit_text(await styles.wrap(uid, "empty", "Открытых заметок нет — печатать нечего 🎉", replace=True))
            return
        today = scheduler.local_now(await scheduler.get_settings(uid)).date()
        layout: list[dict] = []
        data = pdf.notes_pdf(groups, f"Все мои заметки · {today:%d.%m.%Y}", f"открытых: {total}", layout)
        await notion.set_value(f"printlayout:{uid}", paper.pack(layout))
        titles = {}  # названия — подсказка ИИ, к какой заметке относится пометка от руки
        for _, block in groups:
            for _, notes in block:
                for e in notes:
                    for x in [e] + e["children"]:
                        titles[x["num"]] = x["title"][:50]
        stored = {"date": f"{today:%d.%m}", "map": numbers, "titles": dict(list(titles.items())[:300])}
        await notion.set_value(f"print:{uid}", json.dumps(stored, ensure_ascii=False))
    except Exception as e:
        log.exception("print failed")
        await status.edit_text(f"❌ Не получилось собрать PDF: {e}"[:4000])
        return
    await status.delete()
    await message.reply_document(
        io.BytesIO(data), filename=f"заметки-{today:%d.%m}.pdf",
        caption=f"🖨 {total} {_plural(total, 'заметка', 'заметки', 'заметок')} на A4. Вычеркни ненужное ручкой и пришли фото: /crossed "
        "(или меню → «📒 Все заметки» → «✏️ Зачёркнутое»).",
    )  # fmt: skip


# ✂️ Карточки для вырезания: одна открытая заметка — одна карточка, по порядку важности. Большая заметка — одной
# карточкой с подзадачами чек-листом (отдельных карточек у подзадач нет). Без распознавания по фото.

async def _cards(uid: int) -> list[dict]:
    items = await notion.open_notes(uid)
    open_ids = {i["id"] for i in items}
    today = scheduler.local_now(await scheduler.get_settings(uid)).date()
    projects = {p["id"]: p for p in await notion.project_list(uid, include_closed=True)}
    areas = {a["id"]: a["name"] for a in await notion.spheres()}
    sem = asyncio.Semaphore(6)

    async def card(i: dict) -> dict:
        async with sem:
            summary = await notion.preview(i["id"], 400)
            kids = await notion.children(i["id"])
        project = projects.get(i.get("project_id") or "")
        sphere = areas.get((project or {}).get("sphere_id") or "")
        when, urgency = whenparse.urgency(i["when"], today) if i.get("when") else ("", "later")
        return {
            "title": i["title"], "type": i.get("type") or i.get("ai_type") or "", "summary": summary,
            "where": " › ".join(x for x in (sphere, project["name"] if project else "") if x),
            "when_label": when, "urgency": urgency, "when": i.get("when") or "", "created": ".".join(reversed(i["created"].split("-")[1:])),
            "steps": [(k["title"], k["done"]) for k in kids],
        }  # fmt: skip

    # подзадачи открытой большой заметки — внутри её карточки
    cards = await asyncio.gather(*(card(i) for i in items if i.get("parent_id") not in open_ids))
    rank = {"fire": 0, "soon": 1, "later": 2}
    cards = sorted(cards, key=lambda x: (rank[x["urgency"]], x["when"] or "9999"))  # без срока — от старых к новым (sorted устойчива)
    for n, x in enumerate(cards, 1):
        x["order"] = n
    return cards


async def _send_cards(message: Message, uid: int) -> None:
    status = await message.reply_text("✂️ Собираю карточки…")
    try:
        cards = await _cards(uid)
        if not cards:
            await status.edit_text(await styles.wrap(uid, "empty", "Открытых заметок нет — вырезать нечего 🎉", replace=True))
            return
        today = scheduler.local_now(await scheduler.get_settings(uid)).date()
        data = pdf.cards_pdf(cards, f"Карточки задач · {today:%d.%m.%Y}")
    except Exception as e:
        log.exception("cards failed")
        await status.edit_text(f"❌ Не получилось собрать карточки: {e}"[:4000])
        return
    await status.delete()
    sheets = -(-len(cards) // (pdf.CARD_COLS * pdf.CARD_ROWS))
    await message.reply_document(
        io.BytesIO(data), filename=f"карточки-{today:%d.%m}.pdf",
        caption=f"✂️ {len(cards)} {_plural(len(cards), 'карточка', 'карточки', 'карточек')} на {sheets} "
        f"{_plural(sheets, 'листе', 'листах', 'листах')} A4 — режь по пунктиру. Номер на карточке — порядок важности: сначала то, что горит.",
    )  # fmt: skip


async def widget_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """🖥 Папка виджета для Übersicht с секретным адресом внутри (только владелице). /widget new — новый адрес."""
    if not is_owner(update.effective_user.id):
        return
    new = bool(ctx.args) and ctx.args[0].lower() in ("new", "новый")
    token = await widget.secret(new=new)
    await update.message.reply_document(
        io.BytesIO(widget.package(token, ctx.bot.username or "")), filename="organizer.widget.zip",
        caption=("🔄 Новый адрес: старый виджет перестал работать, поставь этот. " if new else "")
        + "🖥 Виджет «Мой день» для рабочего стола Mac: расписание на день и планы, «＋» и «☐».\n\n"
        "1. Поставь Übersicht (бесплатно): tracesof.net/uebersicht\n"
        "2. Распакуй архив, значок Übersicht в строке меню → «Open Widgets Folder» → перетащи туда папку organizer.widget.\n\n"
        "Ещё в архиве: «Горячая клавиша для заметки.txt» и виджет для iPhone (Scriptable). "
        "Подробности — в README.txt внутри. Адрес бота в файлах секретный: не пересылай архив.",
    )  # fmt: skip


# ---------- ⏱ техники самоорганизации и автоплан (bot/focus.py) ----------
# ap:redo:<дата> — переставить задачи автоплана заново

FOCUS_TEXT = (
    "⏱ Техники — страница с таймером, твоей задачей и музыкой из Spotify. Когда отрезок кончается — звук и «Перерыв 🌿» / «За работу 🔥».\n\n"
    "🍅 Помодоро — сама выбираешь длительность и соотношение работы и отдыха\n"
    "⏳ 52/17 — 52 минуты работы и 17 отдыха (или 112/26)\n"
    "🌊 Поток — работаешь, пока идёт; отдых считается сам\n"
    "🧱 Блоки времени — задачи сами встают в свободные окна расписания (/autoplan)\n"
    "🎯 Матрица — важно/срочно, ИИ раскладывает сам\n"
    "🐸 Лягушка · 📝 Айви Ли · 1-3-5 — на той же странице"
)


def _focus_markup() -> InlineKeyboardMarkup:
    tab = lambda t: WebAppInfo(focus.page_url({"tab": t}))  # noqa: E731
    return InlineKeyboardMarkup([
        [Btn("⏱ Таймер", web_app=tab("timer")), Btn("🗓 План дня", web_app=tab("plan"))],
        [Btn("🎯 Матрица", web_app=tab("matrix")), Btn("🐸 Лягушка", web_app=tab("frog"))],
        [Btn("📝 Айви Ли", web_app=tab("ivy")), Btn("1-3-5", web_app=tab("ott"))],
    ])  # fmt: skip


async def focus_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Техники пока только у владелицы бота.")
        return
    await update.message.reply_text(FOCUS_TEXT, reply_markup=_focus_markup())


AP_UNTIL_PROMPT = "📅 До какого дня разложить задачи? Напиши словами: «до пятницы», «20 декабря», «25.12»."
AP_DUE_PROMPT = "📅 Новый срок для задачи"


async def _show_draft(target, uid: int, start: date, end: date, edit: bool = False) -> None:
    """Черновик плана на период: по дням, без точного времени. target — сообщение (ответить) или кнопка (изменить)."""
    now = scheduler.local_now(await scheduler.get_settings(uid))
    old = await focus._get(f"autoplan_draft:{uid}", {})
    keep = old.get("est") if old.get("start") == start.isoformat() else None
    if edit:
        await target.edit_message_text("🧠 Смотрю окна по дням и прикидываю, сколько времени на что нужно…")
        msg = None
    else:
        msg = await target.reply_text("🧠 Смотрю окна по дням и прикидываю, сколько времени на что нужно…")
    draft = await focus.make_draft(uid, start, end, now, keep_est=keep)
    text, kb = focus.draft_text(draft, now.date()), focus.draft_markup()
    if edit:
        await target.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await msg.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def autoplan_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/autoplan — выбрать период → черновик по дням → поправить → «✅ Нормально» → по времени.
    «/autoplan завтра» — сразу черновик на завтра; «8:30» — время утреннего плана; «выкл»."""
    uid = update.effective_user.id
    if not is_owner(uid):
        await update.message.reply_text("Автоплан пока только у владелицы бота.")
        return
    arg = " ".join(ctx.args or []).strip().lower()
    if arg in ("выкл", "off", "нет", "стоп"):
        await scheduler.update_settings(uid, autoplan="")
        await update.message.reply_text("🧠 Утренний автоплан выключен. Включить: /autoplan 7:30")
        return
    if at := scheduler.parse_time(arg):
        await scheduler.update_settings(uid, autoplan=at)
        await update.message.reply_text(f"🧠 Каждое утро в {at} буду сама вставлять задачи в свободные окна дня.")
        return
    now = scheduler.local_now(await scheduler.get_settings(uid))
    if arg.startswith(("завтр", "сегодн")):
        day = now.date() + timedelta(days=1 if arg.startswith("завтр") else 0)
        await _show_draft(update.message, uid, day, day)
        return
    await update.message.reply_text("🗓 На какой период разложить задачи? Сначала покажу по дням — поправишь, потом расставлю по времени.",
                                    reply_markup=focus.period_markup())  # fmt: skip


async def _until_reply(message: Message, uid: int) -> None:
    now = scheduler.local_now(await scheduler.get_settings(uid))
    found = whenparse.parse(message.text.replace("до ", " "), now)
    if not found or found.at.date() < now.date():
        await _ask(message, AP_UNTIL_PROMPT)
        return
    end = min(found.at.date(), now.date() + timedelta(days=focus.PERIOD_MAX - 1))
    await _show_draft(message, uid, now.date(), end)


async def _due_reply(message: Message, uid: int, bot_text: str) -> None:
    m = re.search(r"№(\d+)", bot_text)
    draft = await focus._get(f"autoplan_draft:{uid}", {})
    if not m or int(m.group(1)) >= len(draft.get("order") or []):
        await message.reply_text("Черновик устарел — /autoplan заново.")
        return
    now = scheduler.local_now(await scheduler.get_settings(uid))
    found = whenparse.parse(message.text, now)
    if not found:
        await _ask(message, f"{AP_DUE_PROMPT} №{m.group(1)}: не поняла дату. Например: «в пятницу», «15.12».")
        return
    await focus.set_task(uid, draft["order"][int(m.group(1))], "date", now.date(), found.at.date().isoformat())
    await _show_draft(message, uid, date.fromisoformat(draft["start"]), date.fromisoformat(draft["end"]))


async def on_autoplan_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """ap:redo:<дата> — переставить день; ap:p:<сдвиг>:<дней> — период; ap:per — выбрать период; ap:until — до даты;
    ap:ok — одобрить черновик; ap:ed — список задач; ap:t:<n> — карточка; ap:s:<n>:<0|1|d|x|l|n> — срок / позже;
    ap:m:<n>:<мин> — сколько времени; ap:back — к черновику."""
    q = update.callback_query
    uid = q.from_user.id
    if not is_owner(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    action = parts[1]
    now = scheduler.local_now(await scheduler.get_settings(uid))
    draft = await focus._get(f"autoplan_draft:{uid}", {})
    if action in ("ok", "ed", "t", "s", "m", "back") and not draft.get("order"):
        await q.answer("Черновик устарел — /autoplan заново", show_alert=True)
        return
    if action == "redo":
        day = date.fromisoformat(parts[2])
        await q.answer("Переставляю…")
        before = await focus._get(f"autoplan:{uid}:{day.isoformat()}", {})
        plan = await focus.make_plan(uid, day, now)
        same = [(b["start"], b["task"]) for b in before.get("blocks") or []] == [(b["start"], b["task"]) for b in plan["blocks"]]
        # подпись со временем: сообщение всегда меняется (Telegram не даёт «изменить» на тот же самый текст)
        stamp = f"\n\n🔄 {now:%H:%M} — " + ("лучше не получается: окна и задачи те же." if same else "переставила.")
        try:
            await q.edit_message_text(focus.plan_text(plan, day, now.date()) + stamp,
                                      reply_markup=focus.plan_markup(day, plan["blocks"]) if plan["blocks"] else None)  # fmt: skip
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
        return
    if action == "per":
        await q.answer()
        await q.edit_message_text("🗓 На какой период разложить задачи?", reply_markup=focus.period_markup())
        return
    if action == "until":
        await q.answer()
        await _ask(q.message, AP_UNTIL_PROMPT)
        return
    if action == "p":
        await q.answer("Раскладываю…")
        start = now.date() + timedelta(days=int(parts[2]))
        await _show_draft(q, uid, start, start + timedelta(days=int(parts[3]) - 1), edit=True)
        return
    if action == "ok":
        await q.answer("Расставляю по времени…")
        plans = await focus.approve(uid, now)
        first = next(((d, p) for d, p in plans if p["blocks"]), None)
        await q.edit_message_text(focus.approved_text(plans, now.date()), parse_mode=ParseMode.HTML,
                                  reply_markup=focus.plan_markup(first[0], first[1]["blocks"]) if first else None)  # fmt: skip
        return
    if action in ("ed", "back"):
        await q.answer()
        if action == "ed":
            await q.edit_message_text("✏️ Какую задачу поправить?", reply_markup=focus.edit_markup(draft))
        else:
            await q.edit_message_text(focus.draft_text(draft, now.date()), reply_markup=focus.draft_markup(), parse_mode=ParseMode.HTML)
        return
    n = int(parts[2])
    if n >= len(draft["order"]):
        await q.answer("Черновик устарел — /autoplan заново", show_alert=True)
        return
    if action == "t":
        await q.answer()
        text, kb = focus.task_card(draft, n, now.date())
        await q.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return
    task_id = draft["order"][n]
    if action == "s" and parts[3] == "d":
        await q.answer()
        await _ask(q.message, f"{AP_DUE_PROMPT} №{n} «{draft['titles'][task_id][:60]}»: напиши словами — «в пятницу», «15.12».")
        return
    await q.answer("Пересчитываю…")
    await focus.set_task(uid, task_id, parts[3], now.date())
    await _show_draft(q, uid, date.fromisoformat(draft["start"]), date.fromisoformat(draft["end"]), edit=True)


async def spotify_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    """🎵 Подключить Spotify: таймер включает её плейлист на работе и ставит на паузу на перерыве (нужен Premium)."""
    if not is_owner(update.effective_user.id):
        return
    if not focus.spotify_ready():
        await update.message.reply_text(
            "🎵 Чтобы таймер управлял твоим Spotify, один раз нужно приложение Spotify (бесплатно, 5 минут):\n\n"
            "1. developer.spotify.com/dashboard → войти своим Spotify → «Create app».\n"
            "2. Название любое, Redirect URI — вставь:\n" + focus.redirect_uri() + "\n"
            "3. Галочка «Web API» → Save → Settings: там Client ID и Client secret.\n"
            "4. Render → твой сервис → Environment → добавь SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET (в чат не присылай!).\n"
            "5. После деплоя снова /spotify.\n\nНужен Spotify Premium: без него Spotify не даёт управлять музыкой."
        )  # fmt: skip
        return
    await update.message.reply_text(
        "🎵 Нажми и разреши доступ в Spotify. Ссылка одноразовая, действует 15 минут.",
        reply_markup=InlineKeyboardMarkup([[Btn("🎵 Подключить Spotify", url=await focus.login_link())]]),
    )


async def playlist_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_owner(update.effective_user.id):
        return
    uri = focus.playlist_uri(" ".join(ctx.args or []))
    if not uri:
        await update.message.reply_text("Пришли так: /playlist https://open.spotify.com/playlist/… (Spotify → плейлист → «Поделиться» → «Скопировать ссылку»).")
        return
    await notion.set_value("spotify:playlist", uri)
    await update.message.reply_text("🎵 Плейлист запомнила: на работе таймер включает его, на перерыве — пауза." +
                                    ("" if await notion.get_value("spotify:refresh") else "\nОсталось подключить Spotify: /spotify"))


async def cards_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_cards(update.message, update.effective_user.id)


async def print_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_print(update.message, update.effective_user.id)


CROSSED_PROMPT = "✏️ Отлично, фиксирую твои зачёркнутые!"


async def _start_crossing(message: Message, uid: int) -> None:
    stored = await notion.get_value(f"print:{uid}")
    if not stored:
        await message.reply_text("Сначала распечатай заметки: /printnotes — у каждой будет номер, по нему я пойму, что вычеркнуто.")
        return
    await _set_crossing(uid, time.time() + CROSSED_WAIT)
    printed = json.loads(stored)
    await message.reply_text(
        f"{CROSSED_PROMPT} Пришли фото листов распечатки от {printed['date']} — можно несколько сразу.\n"
        "Или просто напиши номера: «3 7 12». Ничего не удалю, пока не подтвердишь."
    )


async def _set_crossing(uid: int, until: float) -> None:
    """Режим «присылаю фото распечатки» до until. Хранится и в Notion: Render засыпает и забывает память."""
    _crossing[uid] = until
    await notion.set_value(f"crossing:{uid}", str(int(until)))


_crossing_checked: dict[int, float] = {}


async def _crossing_on(uid: int) -> bool:
    """Режим фото распечатки включают /crossed, кнопка и утренняя просьба планировщика (пишет прямо в Notion),
    поэтому выключенный режим перечитываем из Notion, но не чаще раза в минуту."""
    if time.time() >= _crossing.get(uid, 0) and time.time() - _crossing_checked.get(uid, 0) > 60:
        _crossing_checked[uid] = time.time()
        try:
            _crossing[uid] = float(await notion.get_value(f"crossing:{uid}") or 0)
        except Exception:
            _crossing[uid] = 0
    return time.time() < _crossing.get(uid, 0)


async def crossed_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await _start_crossing(update.message, update.effective_user.id)


async def _crossed_found(message: Message, uid: int, numbers: list[int], comments: list[dict] | None = None) -> None:
    stored = await notion.get_value(f"print:{uid}")
    if not stored:
        await message.reply_text("Не нашла распечатку: /printnotes")
        return
    mapping = {int(k): v for k, v in json.loads(stored)["map"].items()}
    found = [n for n in numbers if n in mapping]
    missing = [n for n in numbers if n not in mapping]
    # пометка к вычеркнутой заметке не нужна: её всё равно удаляют или закрывают
    notes = [x for x in comments or [] if x["num"] not in found]
    if not found and not notes:
        extra = f" (номеров {', '.join(map(str, missing))} в распечатке нет)" if missing else ""
        await message.reply_text(f"🤷 Не нашла ни вычеркнутых, ни пометок{extra}. Пришли фото поближе и при хорошем свете или напиши номера: «3 7 12».")
        return
    if found:
        titles = {}
        for n in found:
            try:
                titles[n] = (await notion.page_info(mapping[n]))["title"]
            except Exception:
                titles[n] = "(уже удалена)"
        _crossed[uid] = {"map": {n: mapping[n] for n in found}, "titles": titles, "sel": set(found), "missing": missing}
        text, kb = _crossed_view(uid)
        await message.reply_text(text, reply_markup=kb)
    if notes:
        await _comments_start(message, uid, mapping, notes)


def _crossed_view(uid: int, pick: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    st = _crossed[uid]
    sel = sorted(st["sel"])
    lines = [f"{'☑️' if n in st['sel'] else '⬜'} #{n} {st['titles'][n][:60]}" for n in sorted(st["titles"])][:60]
    more = len(st["titles"]) - len(lines)
    text = f"✏️ Вычеркнуто: {len(sel)}\n\n" + "\n".join(lines) + (f"\n… и ещё {more}" if more > 0 else "")
    if st["missing"]:
        text += f"\n\nНомеров {', '.join(map(str, st['missing']))} в распечатке нет — их пропускаю."
    if pick:
        buttons = [Btn(f"{'☑️' if n in st['sel'] else '⬜'} {n}", callback_data=f"cr:t:{n}") for n in sorted(st["titles"])][:90]
        rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)] + [[Btn("✔️ Готово", callback_data="cr:show")]]
        return text + "\n\nСними галочки с того, что я приняла за вычеркнутое по ошибке.", InlineKeyboardMarkup(rows)
    rows = [
        [Btn(f"🗑 Удалить ({len(sel)})", callback_data="cr:del"), Btn(f"✅ Закрыть ({len(sel)})", callback_data="cr:dn")],
        [Btn("✋ Выбрать", callback_data="cr:pick"), Btn("✖️ Отмена", callback_data="cr:x")],
    ]
    return text + "\n\n🗑 Удалить — запись не нужна совсем (в корзину Notion), ✅ Закрыть — дело сделано.", InlineKeyboardMarkup(rows)


async def _crossed_photos(message: Message, uid: int, images: list[bytes]) -> None:
    status = await message.reply_text("🔎 Ищу вычеркнутое и пометки…")
    await _set_crossing(uid, max(_crossing.get(uid, 0), time.time() + CROSSED_WAIT))  # листки можно присылать по одному
    try:
        printed = json.loads(await notion.get_value(f"print:{uid}") or "{}")
        titles = {int(k): v for k, v in (printed.get("titles") or {}).items()}
        if not titles and printed.get("map"):  # распечатка старой версии: названия берём из Notion
            sem = asyncio.Semaphore(6)

            async def title(n: int, page_id: str) -> None:
                async with sem:
                    try:
                        titles[n] = (await notion.page_info(page_id))["title"][:50]
                    except Exception:
                        pass
            await asyncio.gather(*(title(int(n), pid) for n, pid in printed["map"].items()))
        numbers, comments = await ai.read_printout(images, titles)
        # новые распечатки с метками по углам: зачёркнутое ищется по месту заметки на листе, даже без читаемого номера
        layout = await notion.get_value(f"printlayout:{uid}")
        if layout:
            numbers = sorted(set(numbers) | await asyncio.to_thread(paper.find_crossed, images, paper.unpack(layout)))
    except Exception as e:
        log.exception("crossed failed")
        await status.edit_text(f"❌ Не получилось прочитать фото: {e}"[:4000])
        return
    await status.delete()
    await _crossed_found(message, uid, numbers, comments)


# ---------- ✍️ пометки от руки: заметка переписывается под нынешний контекст ----------
# По одной пометке: превью «было → станет», ✅ применить / ✏️ поправить словами / ⏭ пропустить.
# Старая суть остаётся в заметке свёрнутым блоком «🕘 Было до правки» (notion.rewrite).
# callback_data: cm:<ok|ed|sk>

COMMENT_EDIT_PROMPT = "✏️ Как поправить заметку"
_comments: dict[int, dict] = {}  # {"items": [{"num", "id", "text", "proposal"}], "i": номер текущей, "done": сколько применено}


async def _comments_start(message: Message, uid: int, mapping: dict[int, str], notes: list[dict]) -> None:
    items = [{"num": x["num"], "id": mapping.get(x["num"]), "text": x["text"]} for x in notes]
    _comments[uid] = {"items": items, "i": 0, "done": 0}
    word = _plural(len(items), "пометку", "пометки", "пометок")
    await message.reply_text(f"✍️ Нашла {len(items)} {word} от руки. Покажу по одной, что поменяю в заметке, — без тебя ничего не трогаю.")
    await _comment_show(message, uid)


async def _comment_propose(uid: int, item: dict, extra: str = "") -> None:
    note = await own_page(uid, item["id"])
    kids = [k for k in await notion.children(item["id"]) if not k["done"]]
    today = scheduler.local_now(await scheduler.get_settings(uid)).strftime("%d.%m")
    comment = item["text"] + (f". Уточнение: {extra}" if extra else "")
    proposal = await ai.revise_note(note["title"], await notion.preview(item["id"], 3000), comment, today, [k["title"] for k in kids])
    item.update(title=note["title"], proposal=proposal, kids=[(k["id"], k["title"]) for k in kids], today=today)


async def _comment_show(message: Message, uid: int, edit_q=None) -> None:
    st = _comments.get(uid)
    while st and st["i"] < len(st["items"]):
        item = st["items"][st["i"]]
        head = f"✍️ <b>Пометка {st['i'] + 1} из {len(st['items'])}</b> · #{item['num']}\n«{escape(item['text'])}»\n\n"
        if not item["id"]:
            text = head + "Такого номера в распечатке нет — пропускаю. Если пометка важная, напиши её в заметку сама."
            await message.reply_text(text, parse_mode=ParseMode.HTML)
            st["i"] += 1
            continue
        try:
            if "proposal" not in item:
                await _comment_propose(uid, item)
        except Exception as e:
            log.exception("revise failed")
            await message.reply_text(head + f"❌ Не получилось переписать: {escape(str(e)[:300])}", parse_mode=ParseMode.HTML)
            st["i"] += 1
            continue
        p = item["proposal"]
        close = [item["kids"][n - 1][1] for n in p["close"]]
        text = (
            head + f"<b>Было:</b> {escape(item['title'])}\n<b>Станет:</b> {escape(p['title'])}\n{escape(p['text'])}"
            + ("\n\n✅ Закрою подзадачи: " + ", ".join(f"«{escape(t)}»" for t in close) if close else "")
            + "\n\nСтарый текст останется в заметке свёрнутым блоком «🕘 Было до правки»."
        )
        kb = InlineKeyboardMarkup([
            [Btn("✅ Применить", callback_data="cm:ok"), Btn("✏️ Поправить словами", callback_data="cm:ed")],
            [Btn("⏭ Пропустить", callback_data="cm:sk")],
        ])  # fmt: skip
        if edit_q:
            await _edit(edit_q, text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return
    if st:
        _comments.pop(uid, None)
        done = f"Поправила {st['done']} {_plural(st['done'], 'заметку', 'заметки', 'заметок')}." if st["done"] else "Ничего не меняла."
        if edit_q:
            await _edit(edit_q, f"✍️ Пометки разобраны. {done}")
        else:
            await message.reply_text(f"✍️ Пометки разобраны. {done}")


async def on_comment_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    st = _comments.get(uid)
    if not is_member(uid) or not st or st["i"] >= len(st["items"]):
        await q.answer("Устарело — пришли фото ещё раз: /crossed" if is_member(uid) else None)
        return
    action = q.data.split(":")[1]
    item = st["items"][st["i"]]
    try:
        if action == "ed":
            await q.answer()
            await _ask(q.message, f"{COMMENT_EDIT_PROMPT} #{item['num']}? Напиши ответом, что учесть.", input_field_placeholder="оставь ещё про PDF")
            return
        if action == "ok":
            p = item["proposal"]
            await notion.rewrite(item["id"], p["title"], to_blocks(p["text"]), item["today"])
            for n in p["close"]:
                await notion.set_done(item["kids"][n - 1][0], True)
            st["done"] += 1
            await _ack(q, "Поправила ✓")
        else:
            await q.answer("Пропустила")
        st["i"] += 1
        await _comment_show(q.message, uid, edit_q=q)
    except Exception as e:
        log.exception("comment button failed")
        await _fail(q, e)


async def _comment_reply(message: Message) -> None:
    """Ответ на «✏️ Как поправить заметку #N?»: ИИ переписывает ещё раз с уточнением."""
    uid = message.chat_id
    st = _comments.get(uid)
    if not st or st["i"] >= len(st["items"]):
        await message.reply_text("Устарело — пришли фото ещё раз: /crossed")
        return
    try:
        await _comment_propose(uid, st["items"][st["i"]], message.text)
    except Exception as e:
        log.exception("revise again failed")
        await message.reply_text(f"❌ Не получилось переписать: {e}"[:4000])
        return
    await _comment_show(message, uid)


async def on_print_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    head, action, *rest = q.data.split(":")
    try:
        if head == "pf":
            await q.answer("Собираю PDF…")
            await (_send_cards if action == "cards" else _send_print)(q.message, uid)
            return
        if action == "go":
            await q.answer()
            await _start_crossing(q.message, uid)
            return
        if uid not in _crossed:
            await q.answer("Устарело — пришли фото ещё раз: /crossed", show_alert=True)
            return
        st = _crossed[uid]
        if action == "x":
            _crossed.pop(uid, None)
            await q.answer()
            await _edit(q, "✏️ Ничего не трогала.")
            return
        if action in ("pick", "show", "t"):
            if action == "t":
                st["sel"] ^= {int(rest[0])}
            await q.answer()
            text, kb = _crossed_view(uid, pick=action != "show")
            await _edit(q, text, reply_markup=kb)
            return
        if not st["sel"]:
            await q.answer("Ничего не отмечено", show_alert=True)
            return
        await q.answer("Удаляю…" if action == "del" else "Закрываю…")
        count = 0
        for n in sorted(st["sel"]):
            page_id = st["map"][n]
            try:
                await own_page(uid, page_id)
                # вычеркнута большая заметка — вместе с её подзадачами
                for kid in [x["id"] for x in await notion.children(page_id)] + [page_id]:
                    await (notion.trash(kid) if action == "del" else notion.set_done(kid, True))
                count += 1
            except Exception:
                log.exception("crossed item failed")
        _crossed.pop(uid, None)
        word = _plural(count, "заметку", "заметки", "заметок")
        more = "\n\nЕсть ещё листки — присылай фото."
        await _edit(q, (f"🗑 Удалила {count} {word}. Вернуть можно из корзины Notion (30 дней)." if action == "del"
                        else f"✅ Закрыла {count} {word}.") + more)  # fmt: skip
    except Exception as e:
        log.exception("print button failed")
        await _fail(q, e)


# ---------- 📰 лента по сферам ----------
# Лента сферы — последние заметки во всех её проектах (в командных — от всех участников). Оттуда — в ленту проекта.
# callback_data: fd:all (выбор сферы) | fd:s:<номер сферы | -> | fd:<проект> (лента проекта, см. командные проекты)


async def _spheres_feed_menu(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    areas = await notion.spheres()
    buttons = [Btn(a["name"], callback_data=f"fd:s:{i}") for i, a in enumerate(areas)] + [Btn("📁 Без сферы", callback_data="fd:s:-")]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return "📰 Ленту какой сферы показать?", InlineKeyboardMarkup(rows)


async def _sphere_feed_view(uid: int, key: str) -> tuple[str, InlineKeyboardMarkup]:
    areas = await notion.spheres()
    area = areas[int(key)] if key != "-" else None
    projects = [p for p in await notion.project_list(uid, include_closed=True) if p["sphere_id"] == (area["id"] if area else None)]
    by_id = {p["id"]: p for p in projects}
    notes = []
    for it in await notion.notes_in_projects(list(by_id), limit=60):
        project = by_id.get(it.get("project_id") or "")
        mine = it.get("author_id") == uid or is_owner(uid)
        if mine or (project and notion.is_team_member(project, uid)):
            notes.append({**it, "mine": mine})
    notes = notes[:FEED_SIZE]
    title = area["name"] if area else "📁 Без сферы"
    if not notes:
        text = f"📰 <b>{escape(title)}</b>\n\n" + await styles.wrap(uid, "empty", "Пусто.\nЗаметок в проектах этой сферы пока нет.", html=True, replace=True)
    else:
        lines = [
            f'{i}. <a href="{it["url"]}">{escape(it["title"])}</a> — 📁 {escape(it.get("project") or "")}'
            + (f", {escape(it['author'])}" if it.get("author") and not it["mine"] else "") + f", {it['created'][8:10]}.{it['created'][5:7]}"
            for i, it in enumerate(notes, 1)
        ]
        text = f"📰 <b>{escape(title)}</b> — последние заметки\n\n" + "\n".join(lines) + "\n\nНомер — открыть заметку."
    buttons = [Btn(str(i), callback_data=f"nc:{it['id']}" if it["mine"] else f"fv:{it['id']}") for i, it in enumerate(notes[:10], 1)]
    rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
    pb = [Btn(f"📁 {p['name']}", callback_data=f"fd:{p['id']}") for p in projects if p["status"] != notion.STATUS_CLOSED][:6]
    rows += [pb[i : i + 2] for i in range(0, len(pb), 2)]
    rows.append([Btn("📒 Заметки сферы", callback_data=f"nb:s:{key}"), Btn("↩️ Все сферы", callback_data="fd:all")])
    return text, InlineKeyboardMarkup(rows)


# ---------- 🎒 моё расписание (только владелица) ----------
# Уроки по дням с кабинетами и преподавателями, уроки через неделю («ИЛИ»), звонок за 5 минут до конца урока,
# PDF недели и строки в основном расписании. Данные — в Notion («Служебное»), не в коде: репозиторий публичный.
# callback_data: tt:pdf:<0|1> | tt:alt | tt:sw:<пара> | tt:save | tt:bell | tt:new | tt:no

TIMETABLE_PROMPT = (
    "🎒 Пришлите своё расписание ответом на это сообщение — как пишете обычно: день недели, "
    "«9:00-9:45 • 410», номер и предмет, преподаватель, «ИЛИ» между уроками через неделю, "
    "«До 16:00 — …», «19:30 - 20:45 - танцы»."
)
_tt_draft: dict[int, dict] = {}


async def _tt_local_today(uid: int) -> date:
    return scheduler.local_now(await scheduler.get_settings(uid)).date()


def _alt_rows(data: dict, today: date, prefix: str) -> tuple[str, list]:
    """Какой урок из пары «через неделю» идёт на этой неделе — с кнопкой поменять."""
    week = timetable.week_index(data, today)
    lines, rows = [], []
    for k, (a, b) in enumerate(timetable.alternatives(data)):
        now_item, later = (a, b) if week == 0 else (b, a)
        where = f"{', '.join(a['days'])} {a['start']}"
        lines.append(f"• {where}: на этой неделе — {now_item['title']}, на следующей — {later['title']}")
        rows.append([Btn(f"🔄 {where}: на этой — {later['title'][:20]}", callback_data=f"{prefix}:sw:{k}")])
    return "\n".join(lines), rows


async def _tt_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    data = await timetable.load(uid)
    today = await _tt_local_today(uid)
    week = "А" if timetable.week_index(data, today) == 0 else "Б"
    alt_text, _ = _alt_rows(data, today, "tt")
    text = (
        f"🎒 <b>Моё расписание</b> · эта неделя ({week})\n\n" + escape(timetable.week_text(data, today))
        + (f"\n\n🔄 Через неделю:\n{escape(alt_text)}" if alt_text else "")
        + f"\n\n🔔 Звонок за 5 минут до конца урока: {'включён' if data.get('bells', True) else 'выключен'}"
    )
    kb = InlineKeyboardMarkup([
        [Btn("📄 PDF эта неделя", callback_data="tt:pdf:0"), Btn("📄 PDF следующая", callback_data="tt:pdf:1")],
        [Btn("🔄 Что на этой неделе", callback_data="tt:alt"), Btn("🔔 Звонки: вкл/выкл", callback_data="tt:bell")],
        [Btn("✏️ Загрузить заново", callback_data="tt:new")],
    ])  # fmt: skip
    return text, kb


def _tt_draft_view(data: dict, today: date) -> tuple[str, InlineKeyboardMarkup]:
    lessons = sum(1 for i in data["items"] if i["lesson"])
    alt_text, rows = _alt_rows(data, today, "td2")
    text = (
        f"🎒 Вот что я поняла: занятий {len(data['items'])}, из них уроков {lessons}.\n\n"
        + timetable.week_text(data, today)
        + (f"\n\n🔄 Уроки через неделю — проверь, что идёт на этой:\n{alt_text}" if alt_text else "")
        + "\n\nВсё верно?"
    )[:4000]
    rows.append([Btn("✅ Сохранить", callback_data="td2:save"), Btn("✖️ Отмена", callback_data="td2:no")])
    return text, InlineKeyboardMarkup(rows)


async def timetable_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not await timetable.load(uid):
        await _ask(update.message, TIMETABLE_PROMPT, input_field_placeholder="вторник: 9:00-9:45 • 410 …")
        return
    text, kb = await _tt_view(uid)
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def _timetable_reply(message: Message) -> None:
    uid = message.chat_id
    items = timetable.parse(message.text)
    if not items:
        await message.reply_text("Не поняла расписание. Пример строки урока: «9:00-9:45 • 410», ниже — предмет и преподаватель.")
        return
    today = await _tt_local_today(uid)
    data = {"anchor": timetable.monday(today).isoformat(), "items": items, "bells": True}
    _tt_draft[uid] = data
    text, kb = _tt_draft_view(data, today)
    await message.reply_text(text, reply_markup=kb)


async def on_timetable_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_owner(uid):
        await q.answer()
        return
    prefix, action, *rest = q.data.split(":")
    try:
        today = await _tt_local_today(uid)
        if prefix == "td2":
            data = _tt_draft.get(uid)
            if not data:
                await q.answer("Черновик устарел — пришлите расписание ещё раз: /timetable", show_alert=True)
                return
            if action == "sw":
                timetable.swap(data, int(rest[0]))
                await q.answer("Поменяла")
                text, kb = _tt_draft_view(data, today)
                await _edit(q, text, reply_markup=kb)
                return
            if action == "no":
                _tt_draft.pop(uid, None)
                await q.answer()
                await _edit(q, "Не сохраняю. Загрузить: /timetable", reply_markup=None)
                return
            # save
            await q.answer()
            await _edit(q, "🎒 Сохраняю и переношу уроки в основное расписание…", reply_markup=None)
            await timetable.save(uid, data)
            slots = await timetable.sync_main_schedule(uid, data)
            _tt_draft.pop(uid, None)
            done = (
                f"✅ Расписание сохранено. В основное расписание (/schedule) добавлено строк: {slots} — с пометкой 🎒, "
                "уроки через неделю одной строкой «… / … (чередуются через неделю)».\n"
                "🔔 За 5 минут до конца каждого урока пришлю, где следующий урок, кто ведёт и сколько перемена."
            )
            await _edit(q, await styles.wrap(uid, "ok", done), reply_markup=None)
            text, kb = await _tt_view(uid)
            await q.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        data = await timetable.load(uid)
        if action == "new" or not data:
            await q.answer()
            await _ask(q.message, TIMETABLE_PROMPT, input_field_placeholder="вторник: 9:00-9:45 • 410 …")
            return
        if action == "pdf":
            await q.answer()
            day = today + timedelta(days=7 * int(rest[0]))
            start = timetable.monday(day)
            await q.message.reply_document(
                io.BytesIO(timetable.week_pdf(data, day)), filename=f"moe-raspisanie-{start:%d.%m}.pdf",
                caption=f"🎒 Моё расписание на неделю с {start:%d.%m}",
            )  # fmt: skip
            return
        if action == "bell":
            data["bells"] = not data.get("bells", True)
            await timetable.save(uid, data)
            await _ack(q, "🔔 Звонки включены" if data["bells"] else "🔕 Звонки выключены")
        elif action == "alt":
            await q.answer()
            alt_text, rows = _alt_rows(data, today, "tt")
            rows.append([Btn("↩️ Назад", callback_data="tt:back")])
            await _edit(q, "🔄 Уроки через неделю:\n" + (alt_text or "таких нет"), reply_markup=InlineKeyboardMarkup(rows))
            return
        elif action == "sw":
            timetable.swap(data, int(rest[0]))
            await timetable.save(uid, data)
            await timetable.sync_main_schedule(uid, data)
            await _ack(q, "Поменяла")
        else:
            await q.answer()
        text, kb = await _tt_view(uid)
    except Exception as e:
        log.exception("timetable failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)


# ---------- 📚 «сделала домашку?» после занятия с репетитором ----------
# callback_data: hw:y:<ЧЧММ> | hw:n:<ЧЧММ> | hw:l:<ЧЧММ>:<2h|ev> (напомнить) | hw:x (не напоминать)


async def on_homework_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_owner(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    action = parts[1]
    try:
        data = await timetable.load_cached(uid) or {"items": []}
        start = f"{parts[2][:2]}:{parts[2][2:]}" if len(parts) > 2 else ""
        title = next((i["title"] for i in data["items"] if i["start"] == start and i.get("homework")), "занятие")
        if action == "y":
            await q.answer()
            praise = await styles.line(uid, "praise")
            await _edit(q, f"✅ Домашка по «{title}» сделана. {praise or 'Умница!'}", reply_markup=None)
        elif action == "n":
            await q.answer()
            await q.edit_message_reply_markup(InlineKeyboardMarkup([
                [Btn("⏰ Напомнить через 2 часа", callback_data=f"hw:l:{parts[2]}:2h")],
                [Btn("🌙 Напомнить вечером", callback_data=f"hw:l:{parts[2]}:ev"), Btn("Не надо", callback_data="hw:x")],
            ]))  # fmt: skip
        elif action == "l":
            settings = await scheduler.get_settings(uid)
            now = scheduler.local_now(settings)
            when = (now + timedelta(hours=2)).replace(second=0, microsecond=0).isoformat() if parts[3] == "2h" else _quick_when("t", now, settings)
            page_id, url = await notion.create_idea(
                f"Домашка: {title}", "Текст", ["задача"], [], [], uid, q.from_user.full_name, when=when, ai_type="⏰ Напоминание"
            )
            await notion.set_type(page_id, "⏰ Напоминание")
            await q.answer("Напомню ⏰")
            await _edit(q, f"⏰ Напомню про домашку по «{title}»: {await _when_label(uid, when)}.", reply_markup=None)
        else:
            await q.answer()
            await _edit(q, "Хорошо, не напоминаю.", reply_markup=None)
    except Exception as e:
        log.exception("homework button failed")
        await _fail(q, e)


# ---------- 🔗 пересекающиеся цели: найти и объединить ----------
# ИИ ищет среди открытых целей, задач и идей группы, которые повторяют друг друга (same) или где одна — часть
# другой (parent). По каждой группе: объединить в одну новую заметку (старые помечаются «Объединено», не удаляются),
# сделать одну главной, а остальные её шагами, или «это разное» (больше не предлагать). Можно отметить самой.
# callback_data: og:find | og:man | og:t:<номер> | og:mm / og:mp (объединить / главная — по отмеченным)
#                og:m / og:p (объединить / главная — текущая группа) | og:d (это разное) | og:s (пропустить) | og:no

OVERLAP_MANUAL_LIMIT = 20
_overlaps: dict[int, dict] = {}


def overlaps_offer_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [Btn("🔗 Найти похожие", callback_data="og:find"), Btn("✋ Отмечу сама", callback_data="og:man")],
        [Btn("Не сейчас", callback_data="og:no")],
    ])  # fmt: skip


def _signature(ids: list[str]) -> str:
    return "distinct:" + hashlib.sha1(",".join(sorted(ids)).encode()).hexdigest()[:12]


async def _goal_labels(uid: int, items: list[dict]) -> list[str]:
    areas = {a["id"]: a["name"] for a in await notion.spheres()}
    sphere_of = {p["name"]: areas.get(p["sphere_id"] or "", "") for p in await notion.project_list(uid, include_closed=True)}
    labels = []
    for it in items:
        kind = it.get("type") or it.get("ai_type") or ""
        where = " / ".join(x for x in (it.get("project"), sphere_of.get(it.get("project") or "")) if x)
        labels.append(it["title"] + (f" [{kind}]" if kind else "") + (f" {{{where}}}" if where else ""))
    return labels


def _short(title: str, n: int = 28) -> str:
    return title if len(title) <= n else title[: n - 1] + "…"


def _group_view(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    i, groups = state["i"], state["groups"]
    g = groups[i]
    items = [state["items"][n - 1] for n in g["n"]]
    main_item = state["items"][g["main"] - 1]
    kind = "повторяют друг друга" if g["kind"] == "same" else "цель и её шаги"
    lines = [f"{k}. {escape(it['title'])}" + (f" · 📁 {escape(it['project'])}" if it.get("project") else "") for k, it in enumerate(items, 1)]
    text = (
        f"🔗 <b>Группа {i + 1} из {len(groups)}</b> · {kind}\n\n" + "\n".join(lines)
        + (f"\n\n💬 {escape(g['why'])}" if g["why"] else "") + "\n\nЧто сделать?"
    )
    merge = Btn("🧩 Объединить в одну", callback_data="og:m")
    parent = Btn(f"🌳 Главная — «{_short(main_item['title'])}»", callback_data="og:p")
    first = [parent, merge] if g["kind"] == "parent" else [merge, parent]
    kb = InlineKeyboardMarkup([
        [first[0]], [first[1]],
        [Btn("Это разное", callback_data="og:d"), Btn("⏭ Пропустить", callback_data="og:s")],
        [Btn("✋ Хватит", callback_data="og:no")],
    ])  # fmt: skip
    return text, kb


def _manual_view(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    picked = state["picked"]
    rows = [
        [Btn(("☑️ " if i in picked else "▫️ ") + _short(it["title"], 40), callback_data=f"og:t:{i}")]
        for i, it in enumerate(state["items"][:OVERLAP_MANUAL_LIMIT])
    ]
    rows.append([Btn("🧩 Объединить отмеченные", callback_data="og:mm")])
    rows.append([Btn("🌳 Первая отмеченная — главная", callback_data="og:mp")])
    rows.append([Btn("✋ Хватит", callback_data="og:no")])
    text = (
        "✋ Отметь записи, которые пересекаются (две и больше), и выбери:\n"
        "🧩 объединить — соберу одну общую запись, старые останутся с пометкой «Объединено»;\n"
        "🌳 главная — первая отмеченная станет целью, остальные — её шагами."
        + (f"\n\nОтмечено: {len(picked)}" if picked else "")
    )
    return text, InlineKeyboardMarkup(rows)


async def _merge(bot, uid: int, author: str, items: list[dict]) -> tuple[str, str]:
    """Новая общая заметка из нескольких. Старые не удаляются: пометка «Объединено» и ссылка на новую."""
    texts = []
    for it in items:
        await own_page(uid, it["id"])
        note = await notion.read_note(it["id"])
        texts.append("\n".join(x for x in (f"### «{it['title']}»", note["summary"], note["details"]) if x))
    title, body = await ai.merge_notes(texts)
    whens = sorted(it["when"] for it in items if it.get("when"))
    kind = next((it["type"] for it in items if it.get("type")), None)
    sources = "**Собрано из:**\n" + "\n".join(f"- {it['title']}" for it in items)
    page_id, url = await notion.create_idea(
        title, "Объединение", [], to_blocks(body) + to_blocks(sources), [], uid, author,
        when=whens[0] if whens else None, ai_type=kind,
    )  # fmt: skip
    if kind:
        await notion.set_type(page_id, kind)
    project = next((it["project"] for it in items if it.get("project")), None)
    if project:
        await _file(bot, uid, page_id, project)
    for it in items:
        await notion.add_section(it["id"], "🔗 Объединено", to_blocks(f"Эта запись вошла в «{title}»: {url}"))
        await notion.mark_merged(it["id"])
    return title, url


async def _make_parent(uid: int, main_item: dict, subs: list[dict]) -> None:
    """Главная цель и её шаги: взаимные ссылки в Notion, группа больше не предлагается."""
    for it in [main_item, *subs]:
        await own_page(uid, it["id"])
    steps = "\n".join(f"- [ ] {it['title']} — {it['url']}" for it in subs)
    await notion.add_section(main_item["id"], "🌳 Шаги этой цели", to_blocks(steps))
    for it in subs:
        await notion.add_section(it["id"], "🌳 Шаг цели", to_blocks(f"Главная цель: «{main_item['title']}» — {main_item['url']}"))
    await notion.set_value(_signature([it["id"] for it in [main_item, *subs]]), "parent")


async def overlaps_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "🔗 Проверим, не повторяют ли цели и планы друг друга? Я найду похожие и предложу объединить их "
        "или сделать одну главной, а остальные — её шагами. Без твоего выбора ничего не меняю.",
        reply_markup=overlaps_offer_markup(),
    )


async def _overlap_next(q, state: dict, uid: int, done: str) -> None:
    state["i"] += 1
    if state["i"] >= len(state["groups"]):
        _overlaps.pop(uid, None)
        await _edit(q, f"{done}\n\nВсё, групп больше нет. Проверить снова: /overlaps".strip(), reply_markup=None, parse_mode=ParseMode.HTML)
        return
    text, kb = _group_view(state)
    await _edit(q, (f"{done}\n\n" if done else "") + text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_overlap_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, *rest = q.data.split(":")[1:]
    try:
        if action == "no":
            _overlaps.pop(uid, None)
            await q.answer()
            await _edit(q, "Хорошо. Проверить похожие цели: /overlaps", reply_markup=None)
            return
        if action == "find":
            await q.answer()
            if not await ai_allowed(q.message):
                return
            await _edit(q, "🔗 Ищу пересечения среди целей и планов…", reply_markup=None)
            items = await notion.open_goals(uid)
            if len(items) < 2:
                await _edit(q, "Открытых целей и задач пока меньше двух — сравнивать нечего.", reply_markup=None)
                return
            groups = await ai.find_overlaps(await _goal_labels(uid, items))
            fresh = [g for g in groups if not await notion.get_value(_signature([items[n - 1]["id"] for n in g["n"]]))]
            if not fresh:
                await _edit(q, await styles.wrap(uid, "empty", "🎉 Пересечений не нашла.\nЦели не повторяют друг друга. Если заметила сама — «✋ Отмечу сама».", replace=True),
                            reply_markup=InlineKeyboardMarkup([[Btn("✋ Отмечу сама", callback_data="og:man")]]))  # fmt: skip
                return
            state = _overlaps[uid] = {"items": items, "groups": fresh, "i": 0, "picked": set()}
            text, kb = _group_view(state)
            await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        if action == "man":
            await q.answer()
            items = await notion.open_goals(uid, OVERLAP_MANUAL_LIMIT)
            if len(items) < 2:
                await _edit(q, "Открытых целей и задач пока меньше двух.", reply_markup=None)
                return
            state = _overlaps[uid] = {"items": items, "groups": [], "i": 0, "picked": set(), "manual": True}
            text, kb = _manual_view(state)
            await _edit(q, text, reply_markup=kb)
            return
        state = _overlaps.get(uid)
        if not state:
            await q.answer("Список устарел — начните заново: /overlaps", show_alert=True)
            return
        if action == "t":
            i = int(rest[0])
            state["picked"] ^= {i}
            await q.answer()
            text, kb = _manual_view(state)
            await _edit(q, text, reply_markup=kb)
            return
        if action in ("mm", "mp"):
            picked = sorted(state["picked"])
            if len(picked) < 2:
                await q.answer("Отметь хотя бы две записи", show_alert=True)
                return
            chosen = [state["items"][i] for i in picked]
            await q.answer()
            if action == "mm":
                await _edit(q, "🧩 Собираю общую запись…", reply_markup=None)
                title, url = await _merge(q.get_bot(), uid, q.from_user.full_name, chosen)
                done = f'🧩 Готово: <a href="{url}">{escape(title)}</a>. Старые записи помечены «Объединено».'
            else:
                await _make_parent(uid, chosen[0], chosen[1:])
                done = f"🌳 «{escape(chosen[0]['title'])}» — главная цель, остальные стали её шагами (ссылки в Notion)."
            _overlaps.pop(uid, None)
            await _edit(q, done, reply_markup=None, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        g = state["groups"][state["i"]]
        group_items = [state["items"][n - 1] for n in g["n"]]
        if action == "m":
            await q.answer()
            await _edit(q, "🧩 Собираю общую запись…", reply_markup=None)
            title, url = await _merge(q.get_bot(), uid, q.from_user.full_name, group_items)
            done = f'🧩 Объединено в <a href="{url}">{escape(title)}</a>.'
        elif action == "p":
            main_item = state["items"][g["main"] - 1]
            await _make_parent(uid, main_item, [it for it in group_items if it is not main_item])
            await q.answer("Готово ✓")
            done = f"🌳 «{escape(main_item['title'])}» — главная, остальные — её шаги."
        elif action == "d":
            await notion.set_value(_signature([it["id"] for it in group_items]), "distinct")
            await q.answer("Запомнила: это разное")
            done = ""
        else:
            await q.answer("Пропущено")
            done = ""
        await _overlap_next(q, state, uid, done)
    except Exception as e:
        log.exception("overlaps failed")
        await _fail(q, e)


# ---------- 🔥 горящие дедлайны ----------
# Сводка по утрам (scheduler.hot_view) и по кнопке «🔥 Горящие дедлайны» в разделе «📥 Заметки».
# callback_data: hd:show | hd:ok:<page> (закрыта) | hd:sn:<page> (меню переноса) | hd:p1d / hd:p7d:<page> | hd:back


async def on_hot_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, *rest = q.data.split(":")[1:]
    try:
        settings = await scheduler.get_settings(uid)
        now = scheduler.local_now(settings)
        if action == "show":
            await q.answer()
            text, kb = await scheduler.hot_view(uid, now)
            await q.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        if action != "back":
            page_id = rest[0]
            item = await own_page(uid, page_id)
            if action == "sn":
                await q.answer()
                short = item["title"] if len(item["title"]) <= 30 else item["title"][:29] + "…"
                await q.edit_message_reply_markup(InlineKeyboardMarkup([
                    [Btn(f"⏰ «{short}» — на когда?", callback_data="noop")],
                    [Btn("Завтра", callback_data=f"hd:p1d:{page_id}"), Btn("Через неделю", callback_data=f"hd:p7d:{page_id}")],
                    [Btn("✍️ Своя дата", callback_data=f"wc:{page_id}:-"), Btn("🗑 Неактуально", callback_data=f"hd:x:{page_id}")],
                    [Btn("↩️ Назад", callback_data="hd:back")],
                ]))  # fmt: skip
                return
            if action == "ok":
                await notion.set_done(page_id)
                await q.answer((await styles.line(uid, "praise")) or f"✅ «{item['title'][:40]}» закрыта")
            elif action == "x":
                await notion.set_when(page_id, None)
                await q.answer("Срок убран")
            else:
                when = _quick_when(action, now, settings, item["when"])
                await notion.set_when(page_id, when)
                await q.answer(f"Перенесено: {await _when_label(uid, when)}")
        else:
            await q.answer()
        text, kb = await scheduler.hot_view(uid, now)
    except Exception as e:
        log.exception("hot deadlines button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- ☀️ дневные чек-ины ----------
# callback_data: ci:quick / ci:batch / ci:later / ci:off — ответ на чек-ин
#   ⚡ быстро: kq (следующая карточка) | ka:<page> (актуально) | kn:<page> (неактуально → в корзину)
#   📦 пачкой: bt:<номер> (галочка) | ba (все/никто) | bp → bpp:<проект> | by → byy:<тип> | bd → bdd (удалить) | br | bx

BATCH_SIZE = 10
# Состояние «пачки» по сообщению: id заметок списка и отмеченные. Если бот перезапустился — просим открыть заново.
_batches: dict[tuple[int, int], dict] = {}


async def _quick_seen(uid: int) -> tuple[str, list[str]]:
    """Заметки, уже отмеченные «актуально» сегодня в быстром режиме: второй раз их не показываем."""
    today = scheduler.local_now(await scheduler.get_settings(uid)).date().isoformat()
    key = f"quick:{uid}:{today}"
    return key, json.loads(await notion.get_value(key) or "[]")


async def _quick_view(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    _, seen = await _quick_seen(uid)
    items = [i for i in await notion.review_items(uid) if i["id"] not in seen]
    if not items:
        return "⚡ Готово! Всё актуальное ждёт вечернего разбора.", None
    item = items[0]
    return (
        f"⚡ Ещё {len(items)}. Актуально?\n\n<b>{escape(item['title'])}</b>",
        InlineKeyboardMarkup(
            [
                [Btn("✅ Актуально", callback_data=f"ka:{item['id']}"), Btn("🗑 Неактуально", callback_data=f"kn:{item['id']}")],
                [Btn("⏸ Хватит", callback_data="ci:later")],
            ]
        ),
    )


def _batch_view(state: dict) -> tuple[str, InlineKeyboardMarkup]:
    items, picked = state["items"], state["picked"]
    lines = [f"📦 Отметьте заметки и выберите, что с ними сделать. Отмечено: {len(picked)}"]
    rows = []
    for i, item in enumerate(items):
        mark = "☑️" if item["id"] in picked else "⬜"
        where = f" · 📁 {item['project']}" if item["project"] else ""
        rows.append([Btn(f"{mark} {item['title'][:40]}{where}", callback_data=f"bt:{i}")])
    rows.append([Btn("☑️ Все" if len(picked) < len(items) else "⬜ Никто", callback_data="ba")])
    if picked:
        rows.append([Btn("📁 В проект", callback_data="bp"), Btn("🏷 Задать тип", callback_data="by"), Btn("🗑 Удалить", callback_data="bd")])
    rows.append([Btn("🔄 Обновить", callback_data="br"), Btn("✖️ Закрыть", callback_data="bx")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def _new_batch(uid: int) -> dict:
    return {"items": (await notion.review_items(uid))[:BATCH_SIZE], "picked": set()}


async def on_checkin_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action = q.data.split(":")[1]
    try:
        if action == "later":
            await q.answer("Ок, вечером разберём")
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("🌙 Отложено на вечер", callback_data="noop")]]))
        elif action == "off":
            await scheduler.checkins_off_today(uid)
            await q.answer("Сегодня больше не спрошу")
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("🔕 Сегодня больше не спрашиваю", callback_data="noop")]]))
        elif action == "quick":
            await q.answer()
            text, kb = await _quick_view(uid)
            await q.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:  # batch
            await q.answer()
            state = await _new_batch(uid)
            if not state["items"]:
                await q.message.reply_text(await styles.wrap(uid, "empty", "🎉 Разбирать нечего!", replace=True))
                return
            text, kb = _batch_view(state)
            sent = await q.message.reply_text(text, reply_markup=kb)
            _batches[(uid, sent.message_id)] = state
    except Exception as e:
        log.exception("checkin button failed")
        await _fail(q, e)


async def on_quick_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, _, page_id = q.data.partition(":")
    try:
        if page_id:
            await own_page(uid, page_id)
        if action == "ka":
            key, seen = await _quick_seen(uid)
            await notion.set_value(key, json.dumps(seen + [page_id]))
            await q.answer("Ждёт вечера ✓")
        elif action == "kn":
            await notion.trash(page_id)
            await q.answer("В корзине (можно восстановить в Notion)")
        else:
            await q.answer()
        text, kb = await _quick_view(uid)
    except Exception as e:
        log.exception("quick button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def on_batch_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    key = (uid, q.message.message_id)
    action, _, arg = q.data.partition(":")
    state = _batches.get(key)
    try:
        if action == "bx":
            _batches.pop(key, None)
            await q.answer()
            await _edit(q, "📦 Закрыто.")
            return
        if state is None or action == "br":
            # Бот перезапускался или просили обновить — собираем список заново
            state = _batches[key] = await _new_batch(uid)
            await q.answer("Список обновлён" if action == "br" else "Список устарел, вот свежий")
        elif action == "bt":
            item_id = state["items"][int(arg)]["id"]
            state["picked"] ^= {item_id}
            await q.answer()
        elif action == "ba":
            all_ids = {i["id"] for i in state["items"]}
            state["picked"] = set() if state["picked"] == all_ids else all_ids
            await q.answer()
        elif action in ("bp", "by"):
            names = await (notion.projects(uid) if action == "bp" else notion.types())
            code = "bpp" if action == "bp" else "byy"
            buttons = [Btn(f"📁 {n}" if action == "bp" else n, callback_data=f"{code}:{i}") for i, n in enumerate(names)]
            rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)] + [[Btn("↩️ Назад", callback_data="bb")]]
            await q.answer()
            title = "В какой проект отправить отмеченные?" if action == "bp" else "Какой тип у отмеченных? После этого они разобраны."
            await _edit(q, title, reply_markup=InlineKeyboardMarkup(rows))
            return
        elif action == "bd":
            await q.answer()
            await _edit(q, 
                f"Удалить отмеченные ({len(state['picked'])})? Их можно будет восстановить из корзины Notion.",
                reply_markup=InlineKeyboardMarkup([[Btn("Да, удалить", callback_data="bdd"), Btn("↩️ Назад", callback_data="bb")]]),
            )
            return
        elif action in ("bpp", "byy", "bdd"):
            picked = list(state["picked"])
            for page_id in picked:
                await own_page(uid, page_id)
            if action == "bpp":
                name = (await notion.projects(uid))[int(arg)]
                for page_id in picked:
                    await _file(q.get_bot(), uid, page_id, name)
                await q.answer(f"→ {name}: {len(picked)}")
            elif action == "byy":
                name = (await notion.types())[int(arg)]
                for page_id in picked:
                    await notion.set_type(page_id, name)
                await q.answer(f"{name}: {len(picked)} ✓")
            else:
                for page_id in picked:
                    await notion.trash(page_id)
                await q.answer(f"Удалено: {len(picked)}")
            state = _batches[key] = await _new_batch(uid)
        else:  # bb — назад к списку
            await q.answer()
        if not state["items"]:
            _batches.pop(key, None)
            await _edit(q, await styles.wrap(uid, "all_done", "🎉 Всё разобрано!", replace=True))
            return
        text, kb = _batch_view(state)
    except Exception as e:
        log.exception("batch button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


# ---------- 🗓 расписание ----------
# callback_data: sc:week:<0|1> (эта/следующая неделя текстом) | sc:pdfw:<0|1> | sc:pdfm:<0|1> (этот/следующий месяц)
#                sc:base (задать базовое) | sc:edit → «Что это?» → sc:ek:<tutor|me|lesson|task|other> (изменить словами)
#                sc:rev → sc:rev:<week|2weeks|month|off>
#                sc:keep (пересмотр: всё как есть) | sca (применить понятое) | scx (отмена)

ROUTINE_PROMPT = (
    "🗓 Опишите свой обычный распорядок на неделю ответом на это сообщение, своими словами. Например:\n"
    "«пн, ср, пт 10–14 работа в студии; вт и чт 19:00–20:30 зал; каждый день 23:00 сон»"
)
CHANGE_PROMPT = (
    "✏️ Что изменить или добавить? Ответьте на это сообщение своими словами. Например:\n"
    "«в эту среду зала не будет», «стоматолог 15.10 в 14:00 на час», «работа теперь с 11 до 15»"
)
# Перед изменением бот спрашивает, что это, — и под каждый ответ свой вопрос с примерами
KIND_QUESTION = "✏️ Что это?"
KIND_HEADS = {"tutor": "🧑‍🏫 Репетитор", "me": "🔖 Засечка под личные дела", "lesson": "📚 Доп. урок", "task": "📝 Доп. дело"}
KIND_ASKS = {"tutor": "какой предмет и когда?", "me": "на какое время?", "lesson": "какой и когда?", "task": "что и когда?"}
KIND_EXAMPLES = {
    ("tutor", True): "«в пятницу 19:00–20:00 китайский», «завтра в 10 математика»",
    ("tutor", False): "«по вторникам 17:00–18:00 английский»",
    ("me", True): "«в субботу 12–14 — время для себя»",
    ("me", False): "«каждый день 22:00–23:00 без дел»",
    ("lesson", True): "«в четверг 16:00–17:00 консультация по химии»",
    ("lesson", False): "«по средам 16:00 консультация по химии»",
    ("task", True): "«в среду в 18:00 забрать посылку», «25.10 весь день съёмка»",
    ("task", False): "«по субботам в 10:00 уборка»",
}
# (что это, разово ли) → вопрос; ответ на него бот узнаёт по началу текста. «other» — отменить или перенести
CHANGE_PROMPTS: dict = {
    (kind, once): f"{KIND_HEADS[kind]}, {'разово' if once else 'каждую неделю'}: {KIND_ASKS[kind]} "
    f"Ответьте на это сообщение. Например:\n{KIND_EXAMPLES[(kind, once)]}"
    for kind in KIND_HEADS for once in (True, False)
}
CHANGE_PROMPTS["other"] = CHANGE_PROMPT
ONCE_QUESTION = "Это разово или каждую неделю?"
TUTOR_LINK_PROMPT = changes.TUTOR_LINK_PROMPT
REVIEW_OPTIONS = {"week": "раз в неделю", "2weeks": "раз в две недели", "month": "раз в месяц", "off": "не напоминать"}
# Понятые ИИ планы изменений по id сообщения с предпросмотром
_schedule_plans: dict[int, tuple[dict, str]] = {}  # id сообщения → (понятое изменение из changes.prepare, текст)


def _monday(day, weeks: int = 0):
    return day - timedelta(days=day.weekday()) + timedelta(weeks=weeks)


async def _schedule_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    st = await scheduler.get_settings(uid)
    base = schedule.base_text(await notion.schedule_slots(uid))
    review = REVIEW_OPTIONS.get(st.get("schedule_review", "week"), "раз в неделю")
    return (
        f"🗓 Расписание\n\n<b>Базовое (каждую неделю):</b>\n{escape(base)}\n\nПересмотр: {review}",
        InlineKeyboardMarkup(
            [
                [Btn("📅 Эта неделя", callback_data="sc:week:0"), Btn("📅 Следующая", callback_data="sc:week:1")],
                [Btn("📄 PDF недели", callback_data="sc:pdfw:0"), Btn("📄 PDF месяца", callback_data="sc:pdfm:0")],
                [Btn("✍️ Задать базовое", callback_data="sc:base"), Btn("✏️ Изменить / добавить", callback_data="sc:edit")],
                [Btn("🔁 Как часто пересматривать", callback_data="sc:rev")],
            ]
        ),
    )


async def schedule_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _schedule_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


def _kind_markup() -> InlineKeyboardMarkup:
    rows = [[Btn(f"{icon} {label[0].upper()}{label[1:]}", callback_data=f"sc:ek:{key}")] for key, (icon, label) in schedule.CATEGORIES.items()]
    rows.append([Btn("✏️ Другое (отменить, перенести)", callback_data="sc:ek:other")])
    return InlineKeyboardMarkup(rows)


async def _schedule_reply(message: Message, routine: bool, category: str | None = None, once: bool | None = None) -> None:
    uid = message.chat_id
    if not await ai_allowed(message):
        return
    status = await message.reply_text("🗓 Разбираю…")
    known = schedule.CATEGORIES.get(category or "")
    try:
        now = scheduler.local_now(await scheduler.get_settings(uid))
        if routine:
            base = schedule.base_text(await notion.schedule_slots(uid))
            plan = await ai.parse_schedule(message.text, base, now, True)
            change = {"route": "schedule", "plan": plan, "text": changes.plan_text(plan), "no_link": []}
        else:
            # что это — видно по значку в названии; репетиторы и доп. уроки владелицы — в «🎒 Моё расписание»
            change = await changes.prepare(uid, message.text, category, once, now, is_owner(uid))
    except Exception as e:
        log.exception("schedule parse failed")
        await status.edit_text(f"❌ Не получилось разобрать: {e}"[:4000])
        return
    text = change["text"]
    if not text:
        await status.edit_text("🤷 Не понял, что поменять. Попробуйте сформулировать иначе.")
        return
    when = {True: " · разово", False: " · каждую неделю", None: ""}[once]
    head = f"Что это: {known[0]} {known[1]}{when}\n\n" if known else ""
    sent = await status.edit_text(
        f"Вот что я понял:\n\n{head}{text}\n\nПрименить?",
        reply_markup=InlineKeyboardMarkup([[Btn("✅ Применить", callback_data="sca"), Btn("✖️ Отмена", callback_data="scx")]]),
    )
    _schedule_plans[getattr(sent, "message_id", status.message_id)] = (change, text)


async def _tutor_link_reply(message: Message, prompt: str) -> None:
    """Ответ на «🔗 Ссылка на занятия «…»»: запоминаем постоянную ссылку репетитора."""
    title = prompt[len(TUTOR_LINK_PROMPT):].split("»")[0]
    link = re.search(r"https?://\S+", message.text or "")
    if not link:
        await message.reply_text("Ссылки не нашла — без неё тоже работает, просто не будет напоминания со входом.")
        return
    count = await timetable.remember_link(message.chat_id, title, link.group(0))
    await message.reply_text(f"🔗 Запомнила ссылку для «{title}»: пришлю её за 5 минут до каждого занятия ({count} в расписании).",
                             disable_web_page_preview=True)  # fmt: skip


async def _send_schedule_pdf(message: Message, uid: int, kind: str, offset: int) -> None:
    today = scheduler.local_now(await scheduler.get_settings(uid)).date()
    if kind == "pdfw":
        start = _monday(today, offset)
        items = await schedule.occurrences(uid, start, start + timedelta(days=6))
        data, name = pdf.week_pdf(items, start, today), f"неделя-{start.strftime('%d.%m')}.pdf"
    else:
        first = (today.replace(day=1) + timedelta(days=32 * offset)).replace(day=1)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        items = await schedule.occurrences(uid, first, last)
        data, name = pdf.month_pdf(items, first.year, first.month, today), f"месяц-{first.strftime('%m.%Y')}.pdf"
    await message.reply_document(io.BytesIO(data), filename=name, caption="🗓 Для печати на A4")


async def on_schedule_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    try:
        if parts[0] == "scx":
            _schedule_plans.pop(q.message.message_id, None)
            await q.answer()
            await q.edit_message_reply_markup(None)
            return
        if parts[0] == "sca":
            stored = _schedule_plans.pop(q.message.message_id, None)
            if not stored:
                await q.answer("Устарело — опишите изменение ещё раз", show_alert=True)
                return
            await q.answer("Применяю…")
            today = scheduler.local_now(await scheduler.get_settings(uid)).date()
            done = await changes.apply(uid, stored[0], today)
            await _edit(q, "✅ Расписание обновлено:\n\n" + (stored[1] if done else "ничего не поменялось"))
            for title in stored[0].get("no_link", []):
                await _ask(q.message, changes.link_question(title), input_field_placeholder="https://…")
            return
        action = parts[1]
        if action == "week":
            await q.answer()
            today = scheduler.local_now(await scheduler.get_settings(uid)).date()
            start = _monday(today, int(parts[2]))
            items = await schedule.occurrences(uid, start, start + timedelta(days=6))
            await q.message.reply_text(
                f"🗓 Неделя {start.strftime('%d.%m')}–{(start + timedelta(days=6)).strftime('%d.%m')}\n\n"
                + schedule.week_text(items, start),
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[Btn("📄 В PDF", callback_data=f"sc:pdfw:{parts[2]}")]]),
            )
        elif action in ("pdfw", "pdfm"):
            await q.answer("Собираю PDF…")
            await _send_schedule_pdf(q.message, uid, action, int(parts[2]))
        elif action == "base":
            await q.answer()
            await q.message.reply_text(ROUTINE_PROMPT, reply_markup=ForceReply(input_field_placeholder="своими словами"))
        elif action == "edit":
            await q.answer()
            await q.message.reply_text(KIND_QUESTION, reply_markup=_kind_markup())
        elif action == "ek" and parts[2] == "other":
            await q.answer()
            await _edit(q, f"{KIND_QUESTION} — ✏️ другое изменение")
            await q.message.reply_text(CHANGE_PROMPTS["other"], reply_markup=ForceReply(input_field_placeholder="своими словами"))
        elif action == "ek" and parts[2] in KIND_HEADS:
            # следом — разово или каждую неделю (у репетитора с плавающим графиком — разово, ссылка всё равно постоянная)
            await q.answer()
            icon, label = schedule.CATEGORIES[parts[2]]
            await _edit(q, f"{KIND_QUESTION} — {icon} {label}\n\n{ONCE_QUESTION}", reply_markup=InlineKeyboardMarkup([[
                Btn("1️⃣ Разово", callback_data=f"sc:eo:{parts[2]}:1"), Btn("🔁 Каждую неделю", callback_data=f"sc:eo:{parts[2]}:w")]]))  # fmt: skip
        elif action == "eo" and parts[2] in KIND_HEADS:
            await q.answer()
            once = parts[3] == "1"
            icon, label = schedule.CATEGORIES[parts[2]]
            await _edit(q, f"{KIND_QUESTION} — {icon} {label} · {'разово' if once else 'каждую неделю'}")
            await q.message.reply_text(CHANGE_PROMPTS[(parts[2], once)], reply_markup=ForceReply(input_field_placeholder="своими словами"))
        elif action == "keep":
            await q.answer("Оставляем как есть ✓")
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("✅ Оставили как есть", callback_data="noop")]]))
        elif action == "rev" and len(parts) == 2:
            await q.answer()
            rows = [[Btn(label, callback_data=f"sc:rev:{key}")] for key, label in REVIEW_OPTIONS.items()]
            await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
        elif action == "rev":
            await scheduler.update_settings(uid, schedule_review=parts[2])
            await q.answer(f"Пересмотр: {REVIEW_OPTIONS[parts[2]]} ✓")
            text, kb = await _schedule_view(uid)
            await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.exception("schedule button failed")
        await _fail(q, e)


# ---------- 😊 настроение и 📊 отчёт ----------
# callback_data: md:<день>:<1-5> (оценка)  |  rp:cur / rp:prev (отчёт за эту / прошлую неделю)

MOOD_COMMENT_MARK = "💬 Пара слов о дне "


async def on_mood_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    _, day, score = q.data.split(":")
    try:
        await notion.set_mood(uid, day, score=int(score))
    except Exception as e:
        log.exception("mood failed")
        await _fail(q, e)
        return
    emoji = dict((n, e) for e, n in scheduler.MOOD_BUTTONS)[int(score)]
    await q.answer(f"Записала {emoji}")
    await _edit(q, f"😊 Настроение {day[8:10]}.{day[5:7]}: {emoji} {score} из 5")
    await q.message.reply_text(
        f"{MOOD_COMMENT_MARK}{day[8:10]}.{day[5:7]}? Ответьте на это сообщение — или просто ничего не пишите.",
        reply_markup=ForceReply(input_field_placeholder="как прошёл день"),
    )


async def _mood_comment(message: Message, prompt: str) -> None:
    m = re.search(r"(\d{2})\.(\d{2})", prompt)
    today = scheduler.local_now(await scheduler.get_settings(message.chat_id)).date()
    day = today.replace(month=int(m.group(2)), day=int(m.group(1))) if m else today
    if day > today:  # запись прошлогодняя — например, ответили 1 января на 31 декабря
        day = day.replace(year=day.year - 1)
    await notion.set_mood(message.chat_id, day.isoformat(), comment=message.text)
    await message.reply_text("💬 Записала ✓")


def _report_view() -> tuple[str, InlineKeyboardMarkup]:
    return (
        "📊 Отчёт за какую неделю? Сам он приходит по понедельникам в 10:00 за прошедшую.",
        InlineKeyboardMarkup([[Btn("Эта неделя", callback_data="rp:cur"), Btn("Прошлая", callback_data="rp:prev")]]),
    )


async def report_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = _report_view()
    await update.message.reply_text(text, reply_markup=kb)


async def on_report_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    await q.answer("Собираю отчёт…")
    if not await ai_allowed(q.message):
        return
    now = scheduler.local_now(await scheduler.get_settings(uid))
    monday = now.date() - timedelta(days=now.weekday()) - timedelta(days=7 if q.data == "rp:prev" else 0)
    try:
        await weekly.send_report(ctx.bot, uid, monday, now.tzinfo)
    except Exception as e:
        log.exception("report failed")
        await q.message.reply_text(f"❌ Не получилось собрать отчёт: {e}"[:4000])


# ---------- 🏷 типы (общие, как проекты: добавлять могут все, удалять — только владелица) ----------
# callback_data: ta:<номер> (спросить про удаление)  |  tk:<номер> (удалить)  |  tl (список)

TYPE_PROMPT = "🏷 Напишите названия новых типов ответом на это сообщение: через запятую, можно с эмодзи, например «🎵 Трек»."


async def _types_view(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    names = await notion.types()
    text = "Типы записей:\n" + "\n".join(f"• {n}" for n in names) + "\n\nДобавить: /addtype"
    if not is_owner(uid) or not names:
        return text, None
    return text, InlineKeyboardMarkup([[Btn(f"🗑 {n}", callback_data=f"ta:{i}")] for i, n in enumerate(names)])


async def types_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _types_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def _add_types_text(raw: str) -> str:
    names = [n.strip()[:100] for n in re.split(r"[\n,]", raw) if n.strip()]
    if not names:
        return "Напишите название после команды, например: /addtype 🎵 Трек"
    added = await notion.add_types(names)
    skipped = [n for n in names if n not in added]
    text = ("✅ Добавлено: " + ", ".join(added)) if added else "Ничего нового не добавлено."
    return text + (("\nУже были: " + ", ".join(skipped)) if skipped else "") + "\n\n/types — все типы"


async def addtype(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    raw = re.sub(r"^/addtype(@\w+)?", "", update.message.text, count=1)
    if not raw.strip():
        await _ask(update.message, TYPE_PROMPT, input_field_placeholder="🎵 Трек")
        return
    await update.message.reply_text(await styles.wrap(update.effective_user.id, "ok", await _add_types_text(raw)))


async def on_type_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_owner(q.from_user.id):
        await q.answer()
        return
    action, _, arg = q.data.partition(":")
    try:
        names = await notion.types()
        if action in ("ta", "tk") and int(arg) >= len(names):
            await q.answer("Список изменился")
        elif action == "ta":
            await q.answer()
            await _edit(q, 
                f"Удалить тип «{names[int(arg)]}»?\nУ заметок с этим типом поле «Тип» станет пустым, и они вернутся в разбор.",
                reply_markup=InlineKeyboardMarkup([[Btn("Да, удалить", callback_data=f"tk:{arg}"), Btn("Отмена", callback_data="tl")]]),
            )
            return
        elif action == "tk":
            await notion.delete_type(names[int(arg)])
            await q.answer(f"Удалено: {names[int(arg)]}")
        else:
            await q.answer()
        text, kb = await _types_view(q.from_user.id)
    except Exception as e:
        log.exception("type button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


# ---------- 📁 проекты и сферы ----------
# callback_data: pl (список) | plc (закрытые) | pr:<id> (карточка) | pr:<id>:<действие> (close, open, desc, kind, sph, del, delok)
#                ps:<проект>:<номер сферы|new|none>[:n] (выбор сферы; n — только что созданный проект: потом иконка)

PROJECT_DESC_MARK = "✏️ Описание проекта «"
AREA_PROMPT = (
    "🗂 Напишите сферу деятельности и коротко о ней ответом на это сообщение, например:\n"
    "«📷 Фотограф — портреты и репортажи, обрабатываю в Capture One и Photoshop, люблю тёплый плёночный цвет»"
)


async def project_context(name: str | None) -> str | None:
    """«Сайт студии — описание. Сфера: 📷 Фотограф — описание» — чтобы ИИ понимал, о чём проект и в какой он сфере."""
    if not name:
        return None
    project = await notion.get_project(name)
    if not project:
        return name
    text = project["name"] + (f" — {project['description']}" if project["description"] else "")
    if project["sphere_id"]:
        area = next((a for a in await notion.spheres() if a["id"] == project["sphere_id"]), None)
        if area:
            text += f". Сфера деятельности: {area['name']}" + (f" — {area['description']}" if area["description"] else "")
    return text


def _can_manage(uid: int, project: dict) -> bool:
    return is_owner(uid) or project["creator"] == uid


async def _projects_view(uid: int, closed: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    rows_all = await notion.project_list(uid, include_closed=True)
    shown = [p for p in rows_all if (p["status"] == notion.STATUS_CLOSED) == closed]
    areas = {a["id"]: a["name"] for a in await notion.spheres()}
    if not shown:
        text = "Закрытых проектов нет." if closed else "Проектов пока нет. Добавить: /addproject"
    else:
        text = ("✅ Закрытые проекты:" if closed else "📁 Проекты") + " — нажмите, чтобы открыть карточку."
    # Сгруппированы по сферам: сначала со сферой, потом без
    shown.sort(key=lambda p: (areas.get(p["sphere_id"] or "", "яяя"), p["name"].lower()))
    rows, current = [], None
    for p in shown:
        area = areas.get(p["sphere_id"] or "")
        if area != current and area:
            rows.append([Btn(f"— {area} —", callback_data="noop")])
        current = area
        mark = {notion.KIND_PERSONAL: "👤 ", notion.KIND_TEAM: "👥 "}.get(p["kind"], "")
        rows.append([Btn(f"{mark}{p['name']}", callback_data=f"pr:{p['id']}")])
    has_closed = any(p["status"] == notion.STATUS_CLOSED for p in rows_all)
    nav = [Btn("📁 Открытые", callback_data="pl")] if closed else ([Btn("✅ Закрытые", callback_data="plc")] if has_closed else [])
    nav.append(Btn("➕ Новый", callback_data="m:add"))
    rows.append(nav)
    return text, InlineKeyboardMarkup(rows)


async def _project_card(uid: int, project: dict) -> tuple[str, InlineKeyboardMarkup]:
    areas = {a["id"]: a for a in await notion.spheres()}
    area = areas.get(project["sphere_id"] or "")
    count = await notion.project_note_count(project["id"])
    team_line = ""
    if project["kind"] == notion.KIND_TEAM:
        names = {m["tg"]: m["name"] for m in await notion.members()}
        names.setdefault(c.OWNER_ID, "владелица")
        people = [names.get(t, str(t)) for t in notion.team_people(project)]
        team_line = "👥 В проекте: " + escape(", ".join(people)) + "\n"
    pinned = (await scheduler.get_settings(uid)).get("active_project") == project["id"]
    text = (
        f"📁 <b>{escape(project['name'])}</b>\n"
        f"{project['status']} · {project['kind']} · сфера: {escape(area['name']) if area else '—'}\n"
        f"Заметок: {count}\n{team_line}" + ("📌 Новые заметки сразу идут сюда\n" if pinned else "") + "\n"
        + (escape(project["description"]) if project["description"] else "<i>Описания пока нет. ИИ учитывает его при раскрытии заметок.</i>")
    )
    pid = project["id"]
    rows = []
    if _can_manage(uid, project):
        closed = project["status"] == notion.STATUS_CLOSED
        rows.append([
            Btn("🟢 Открыть заново" if closed else "✅ Закрыть", callback_data=f"pr:{pid}:{'open' if closed else 'close'}"),
            Btn("✏️ Описание", callback_data=f"pr:{pid}:desc"),
        ])  # fmt: skip
        row = [Btn("🗂 Сфера", callback_data=f"pr:{pid}:sph")]
        if is_owner(uid) and project["kind"] != notion.KIND_TEAM:
            to_shared = project["kind"] == notion.KIND_PERSONAL
            row.append(Btn("🌐 Сделать общим" if to_shared else "👤 Сделать личным", callback_data=f"pr:{pid}:kind"))
        rows.append(row)
        if project["kind"] == notion.KIND_TEAM:
            rows.append([Btn("👥 Участники", callback_data=f"tm:{pid}"), Btn("🎨 Иконка", callback_data=f"ic:{pid}:new")])
        else:
            rows.append(
                ([Btn("👥 Сделать командным", callback_data=f"pr:{pid}:team")] if can_create_team(uid) else [])
                + [Btn("🎨 Иконка", callback_data=f"ic:{pid}:new")]
            )
    if project["status"] != notion.STATUS_CLOSED:
        rows.append([Btn("📌 Пишу сюда ✓ — выключить" if pinned else "📌 Писать сюда", callback_data=f"pr:{pid}:pin")])
    rows.append([Btn("📰 Лента", callback_data=f"fd:{pid}"), Btn("📒 Заметки", callback_data=f"nb:p:{pid}")])
    rows.append([Btn("🔎 Спросить по проекту", callback_data=f"pr:{pid}:ask")])
    if project["kind"] == notion.KIND_TEAM:
        rows.append([Btn("🤖 Сводка сейчас", callback_data=f"fs:{pid}")])
    if is_owner(uid) or (project["creator"] == uid and project["kind"] == notion.KIND_PERSONAL):
        rows.append([Btn("🗑 Удалить проект", callback_data=f"pr:{pid}:del")])
    rows.append([Btn("↩️ Все проекты", callback_data="pl")])
    return text, InlineKeyboardMarkup(rows)


async def projects_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _projects_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def _add_projects_reply(message: Message, raw: str) -> None:
    """Добавляет проекты, отвечает списком и рисует новым проектам иконки."""
    text, added = await _add_projects_text(raw, message.chat_id)
    await message.reply_text(await styles.wrap(message.chat_id, "ok" if added else "empty", text))
    for name in added:
        if project := await notion.get_project(name):
            await _ask_sphere(message, project)


async def _ask_sphere(message: Message, project: dict) -> None:
    """Новый проект: «К какой сфере?» кнопками; иконка — после ответа. Сфер нет — сразу иконка."""
    areas = await notion.spheres()
    if not areas:
        await auto_icon(message, project)
        return
    buttons = [Btn(a["name"], callback_data=f"ps:{project['id']}:{i}:n") for i, a in enumerate(areas)]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append([Btn("Без сферы", callback_data=f"ps:{project['id']}:none:n")])
    await message.reply_text(
        f"🗂 К какой сфере относится «{project['name']}»? Новая сфера: /addarea", reply_markup=InlineKeyboardMarkup(rows)
    )


async def _add_projects_text(raw: str, uid: int) -> tuple[str, list[str]]:
    # Проекты разделяются переносом строки или запятой
    names = [n.strip()[:100] for n in re.split(r"[\n,]", raw) if n.strip()]
    if not names:
        return "Напишите название после команды, например:\n/addproject Сайт-портфолио", []
    added = await notion.add_projects(names, uid)
    skipped = [n for n in names if n not in added]
    text = ("✅ Добавлено: " + ", ".join(added)) if added else "Ничего нового не добавлено."
    if added and not is_owner(uid):
        text += "\n👤 Это ваши личные проекты: их видите только вы."
    if skipped:
        text += "\nУже были: " + ", ".join(skipped)
    return text + "\n\n/projects — список проектов", added


async def addproject(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    raw = re.sub(r"^/addproject(@\w+)?", "", update.message.text, count=1)
    if not raw.strip():
        await _ask_project_names(update.message)
        return
    await _add_projects_reply(update.message, raw)


async def on_project_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    parts = q.data.split(":")
    try:
        if parts[0] in ("pl", "plc"):
            await q.answer()
            text, kb = await _projects_view(uid, closed=parts[0] == "plc")
            await _edit(q, text, reply_markup=kb)
            return
        if parts[0] == "ps":
            project = await notion.get_project(parts[1])
            if not project or not _can_manage(uid, project):
                raise PermissionError("Этот проект менять нельзя.")
            if parts[2] == "new":
                await q.answer()
                await _ask(q.message, AREA_PROMPT, input_field_placeholder="📷 Фотограф — …")
                return
            areas = await notion.spheres()
            if parts[2] != "none" and int(parts[2]) >= len(areas):
                await q.answer("Список сфер изменился, попробуйте ещё раз")
                return
            area = None if parts[2] == "none" else areas[int(parts[2])]
            await notion.update_project(project["id"], sphere_id=area["id"] if area else "")
            await _ack(q)
            project = await notion.get_project(project["id"])
            if parts[3:] == ["n"]:
                # Только что созданный проект: сфера выбрана — теперь иконка (ИИ учтёт сферу)
                await _edit(q, f"📁 «{project['name']}» → {area['name'] if area else 'без сферы'} ✓", reply_markup=None)
                await auto_icon(q.message, project)
                return
        else:
            project = await notion.get_project(parts[1])
            if not project or not notion.can_see(project, uid):
                raise PermissionError("Этот проект недоступен.")
            action = parts[2] if len(parts) > 2 else "show"
            manage = _can_manage(uid, project)
            if action in ("close", "open", "desc", "sph", "team") and not manage:
                raise PermissionError("Менять проект может только его автор или владелица.")
            if action == "close":
                await notion.update_project(project["id"], status=notion.STATUS_CLOSED)
                await q.answer("Проект закрыт: он пропал из кнопок, заметки остались")
            elif action == "open":
                await notion.update_project(project["id"], status=notion.STATUS_ACTIVE)
                await q.answer("Проект снова открыт")
            elif action == "kind" and is_owner(uid):
                new = notion.KIND_SHARED if project["kind"] == notion.KIND_PERSONAL else notion.KIND_PERSONAL
                await notion.update_project(project["id"], kind=new)
                await q.answer(new)
            elif action == "pin":
                pinned = (await scheduler.get_settings(uid)).get("active_project") == project["id"]
                if not pinned and project["status"] == notion.STATUS_CLOSED:
                    raise PermissionError("Проект закрыт: сначала откройте его.")
                await scheduler.update_settings(uid, active_project=None if pinned else project["id"])
                await q.answer("📌 Выключено: заметки снова во входящие" if pinned else f"📌 Новые заметки сразу в «{project['name']}»", show_alert=not pinned)
            elif action == "team":
                if not can_create_team(uid):
                    raise PermissionError("Командные проекты пока создаёт только владелица.")
                await notion.update_project(project["id"], kind=notion.KIND_TEAM)
                await q.answer("Теперь проект командный")
                text, kb = await _team_members_view(await notion.get_project(project["id"]))
                await _edit(q, text, reply_markup=kb)
                return
            elif action == "desc":
                await q.answer()
                await q.message.reply_text(
                    f"{PROJECT_DESC_MARK}{project['name']}»: напишите ответом на это сообщение — о чём проект, цель, стиль, для кого.",
                    reply_markup=ForceReply(input_field_placeholder="о чём проект"),
                )
                return
            elif action == "sph":
                areas = await notion.spheres()
                rows = [[Btn(a["name"], callback_data=f"ps:{project['id']}:{i}")] for i, a in enumerate(areas)]
                rows.append([Btn("➕ Новая сфера", callback_data=f"ps:{project['id']}:new"), Btn("Без сферы", callback_data=f"ps:{project['id']}:none")])
                await q.answer()
                await q.edit_message_reply_markup(InlineKeyboardMarkup(rows))
                return
            elif action == "ask":
                await q.answer()
                await q.message.reply_text(
                    f"{NOTES_PROMPT_MARK}{_scope_label(('p', project['name']))}: напишите вопрос ответом на это сообщение.",
                    reply_markup=ForceReply(input_field_placeholder="ваш вопрос"),
                )
                return
            elif action == "del":
                if not (is_owner(uid) or (project["creator"] == uid and project["kind"] == notion.KIND_PERSONAL)):
                    raise PermissionError("Удалить проект может только владелица.")
                await q.answer()
                await _edit(q, 
                    f"Удалить проект «{project['name']}»? Заметки останутся, но без проекта.\n"
                    "Если проект просто закончился — лучше «✅ Закрыть».",
                    reply_markup=InlineKeyboardMarkup([[Btn("Да, удалить", callback_data=f"pr:{project['id']}:delok"), Btn("Отмена", callback_data=f"pr:{project['id']}")]]),
                )
                return
            elif action == "delok":
                if not (is_owner(uid) or (project["creator"] == uid and project["kind"] == notion.KIND_PERSONAL)):
                    raise PermissionError("Удалить проект может только владелица.")
                await notion.delete_project(project["id"])
                await q.answer("Проект удалён")
                text, kb = await _projects_view(uid)
                await _edit(q, text, reply_markup=kb)
                return
            else:
                await q.answer()
            project = await notion.get_project(project["id"])
        text, kb = await _project_card(uid, project)
    except Exception as e:
        log.exception("project button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def _project_desc_reply(message: Message, prompt: str) -> None:
    name = prompt[len(PROJECT_DESC_MARK):].split("»")[0]
    project = await notion.get_project(name)
    if not project or not _can_manage(message.chat_id, project):
        await message.reply_text("Этот проект менять нельзя.")
        return
    await notion.update_project(project["id"], description=message.text)
    text, kb = await _project_card(message.chat_id, await notion.get_project(project["id"]))
    await message.reply_text(await styles.wrap(message.chat_id, "ok", "Описание сохранено ✓\n\n" + text, html=True, replace=True), reply_markup=kb, parse_mode=ParseMode.HTML)


async def _area_reply(message: Message, raw: str) -> str:
    # «Название — описание» (или через двоеточие); описание необязательно
    m = re.match(r"\s*(.+?)(?:\s+[—–-]\s+|:\s+)(.+)", raw, re.S)
    name, description = (m.group(1), m.group(2)) if m else (raw, "")
    name, description = name.strip()[:100], description.strip()
    if not name:
        return "Напишите название сферы, например: /addarea 📷 Фотограф — портреты и репортажи"
    existing = next((a for a in await notion.spheres() if a["name"].lower() == name.lower()), None)
    if existing:
        if description:
            await notion.update_sphere(existing["id"], description)
            return f"✏️ Описание сферы «{existing['name']}» обновлено."
        return f"Сфера «{existing['name']}» уже есть."
    await notion.add_sphere(name, description)
    return f"✅ Сфера «{name}» добавлена. Привязать к ней проект: /projects → проект → «🗂 Сфера»."


async def addarea(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    raw = re.sub(r"^/addarea(@\w+)?", "", update.message.text, count=1)
    if not raw.strip():
        await _ask(update.message, AREA_PROMPT, input_field_placeholder="📷 Фотограф — …")
        return
    await update.message.reply_text(await styles.wrap(update.effective_user.id, "ok", await _area_reply(update.message, raw)))


async def areas_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    items = await notion.spheres()
    if not items:
        await update.message.reply_text("Сфер пока нет. Добавить: /addarea 📷 Фотограф — чем занимаюсь")
        return
    lines = [f"🗂 <b>{escape(a['name'])}</b>" + (f" — {escape(a['description'])}" if a["description"] else "") for a in items]
    await update.message.reply_text("Сферы деятельности:\n\n" + "\n".join(lines) + "\n\nОбновить описание: /addarea Название — новое описание", parse_mode=ParseMode.HTML)


# ---------- 🎨 Арт-директор (ИИ-студия, этап 13) ----------
# /artdirector → фото-референс ответом (или фото с подписью /ad) → карточка палитры в HEX и разбор света, цвета,
# ретуши и «как повторить». У заметки-референса кнопка «🎨 Арт-директор»: разбор дописывается в саму заметку.
# callback_data: ad:<page_id>

AD_PROMPT = "🎨 Пришлите фото-референс ответом на это сообщение — разберу палитру, свет, цвет и как это повторить."
AD_CAPTION = re.compile(r"^/(ad|artdirector)(@\w+)?\b", re.I)


async def artdirector_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    await _ask(update.message, AD_PROMPT, input_field_placeholder="фото")


async def _art_director(message: Message, image: bytes, context: str = "", page_id: str | None = None) -> None:
    if not await ai_allowed(message):
        return
    try:
        colors = studio.palette(image)
        await message.reply_photo(studio.palette_card(colors), caption="🎨 Палитра: " + "  ".join(h for h, _ in colors))
    except Exception as e:
        log.exception("palette failed")
        await message.reply_text(f"❌ Не получилось прочитать картинку: {e}"[:4000])
        return
    status = await message.reply_text("🎨 Арт-директор разбирает свет и цвет…")
    try:
        analysis = await ai.art_director(image, colors, context)
    except Exception as e:
        log.exception("art director failed")
        await status.edit_text(f"❌ ИИ не ответил: {e}"[:4000])
        return
    saved = ""
    if page_id:
        try:
            await notion.add_section(page_id, "🎨 Арт-директор", to_blocks("**Палитра:**\n" + studio.palette_markdown(colors) + "\n\n" + analysis))
            saved = "\n\n📄 Разбор дописан в заметку."
        except Exception as e:
            log.exception("art director to notion failed")
            saved = f"\n\n⚠️ В заметку не записалось: {escape(str(e)[:300])}"
    parts = _chunks(tg_html(analysis))
    for i, part in enumerate(parts):
        text = ("🎨 <b>Арт-директор</b>\n\n" if i == 0 else "") + part + (saved if i == len(parts) - 1 else "")
        if i == 0:
            await status.edit_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        else:
            await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_ad_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    page_id = q.data.split(":")[1]
    try:
        item = await own_page(uid, page_id)
        note = await notion.read_note(page_id)
        if not note["images"]:
            await q.answer("В заметке нет фото: пришлите референс через /artdirector", show_alert=True)
            return
        await q.answer()
        image = await notion.download(note["images"][0])
    except Exception as e:
        log.exception("art director button failed")
        await _fail(q, e)
        return
    context = await project_context(item.get("project")) or ""
    await _art_director(q.message, image, context, page_id)


# ---------- 🎭 стиль бота ----------
# Тон реплик у каждого свой: встроенные стили, «Эминемовна» (когда заполним профиль) или свой персонаж из Character.AI.
# callback_data: sy:<стиль> (выбрать) | sy:new (перенести своего персонажа) | sy:redo (переписать реплики) | sy:ok

PERSONA_STEPS = [
    ("name", "🧩 Шаг 1 из 4. Как зовут персонажа? Напишите ответом на это сообщение."),
    ("description", "🧩 Шаг 2 из 4. Характер и описание: скопируйте со страницы персонажа в Character.AI или опишите своими словами."),
    ("greeting", "🧩 Шаг 3 из 4. Приветствие персонажа — его первая реплика."),
    ("examples", "🧩 Шаг 4 из 4. 2–3 примера его реплик, каждая с новой строки."),
]
PERSONA_PROMPTS = {prompt: i for i, (_, prompt) in enumerate(PERSONA_STEPS)}
PERSONA_LIMIT = 3  # новых наборов реплик своего персонажа в день у участника (у владелицы без лимита)
_persona_drafts: dict[int, dict] = {}


async def _style_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    st = await scheduler.get_settings(uid)
    current = st.get("style") or "standard"
    mine = await styles.persona(uid)
    sample = await styles.line(uid, "saved")
    text = (
        "🎭 Как мне с тобой разговаривать?\nСтиль меняет только мои реплики: заметки и кнопки остаются как есть.\n\n"
        f"Сейчас: {styles.style_name(current, mine and mine['name'])}" + (f"\nНапример: «{sample}»" if sample else "")
    )
    if is_owner(uid) and not styles.eminemovna_profile():
        text += f"\n\n{styles.EMINEMOVNA_NAME} появится здесь, когда заполним профиль в styles/eminemovna.md."
    buttons = [Btn(("✓ " if key == current else "") + v["name"], callback_data=f"sy:{key}") for key, v in styles.BUILTIN.items()]
    if styles.eminemovna_profile():
        mark = "✓ " if current == styles.EMINEMOVNA else ""
        buttons.append(Btn(mark + styles.EMINEMOVNA_NAME, callback_data=f"sy:{styles.EMINEMOVNA}"))
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    if mine:
        rows.append([Btn(("✓ " if current == styles.CUSTOM else "") + f"🧩 {mine['name']}", callback_data=f"sy:{styles.CUSTOM}")])
    rows.append([Btn("🧩 Другой персонаж" if mine else "🧩 Свой персонаж из Character.AI", callback_data="sy:new")])
    return text, InlineKeyboardMarkup(rows)


async def style_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _style_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=kb)


async def _persona_allowed(message: Message) -> bool:
    """Не больше PERSONA_LIMIT наборов реплик в день: каждый — запрос к ИИ на токене владелицы."""
    uid = message.chat_id
    if is_owner(uid):
        return True
    key = f"persona_gen:{uid}:{datetime.now(timezone.utc):%Y-%m-%d}"
    used = int(await notion.get_value(key) or 0)
    if used >= PERSONA_LIMIT:
        await message.reply_text(f"⛔ Персонажа можно менять {PERSONA_LIMIT} раза в день, продолжим завтра.")
        return False
    await notion.set_value(key, str(used + 1))
    return True


async def _persona_sample(message: Message, p: dict) -> None:
    pack = p.get("pack") or {}
    lines = [styles._pick(pack, k) for k in ("greeting", "saved", "all_done")]
    text = f"🧩 Вот как я буду с тобой говорить в роли «{p['name']}»:\n\n" + "\n".join(f"— {x}" for x in lines if x)
    await message.reply_text(
        text,
        reply_markup=InlineKeyboardMarkup([
            [Btn("✅ Оставить", callback_data="sy:ok"), Btn("🔄 Переделать", callback_data="sy:redo")],
            [Btn("↩️ Обычный стиль", callback_data="sy:standard")],
        ]),  # fmt: skip
    )


async def _build_persona(message: Message, p: dict) -> None:
    uid = message.chat_id
    if not await _persona_allowed(message) or not await ai_allowed(message):
        return
    status = await message.reply_text(f"🧩 Пишу реплики персонажа «{p['name']}»…")
    try:
        p["pack"] = await styles.generate_pack(styles.persona_card(p))
    except PermissionError as e:
        await status.edit_text(f"🙅 {e}")
        return
    except Exception as e:
        log.exception("persona failed")
        await status.edit_text(f"❌ Не получилось: {e}"[:4000])
        return
    await styles.save_persona(uid, p)
    await scheduler.update_settings(uid, style=styles.CUSTOM)
    try:
        await status.delete()
    except Exception:
        pass
    await _persona_sample(message, p)


async def _persona_step(message: Message, prompt: str) -> None:
    uid = message.chat_id
    step = PERSONA_PROMPTS[prompt]
    draft = _persona_drafts.get(uid)
    if draft is None or step != len(draft):
        await message.reply_text("Что-то сбилось. Начнём заново: /style → «🧩 Свой персонаж».")
        _persona_drafts.pop(uid, None)
        return
    draft[PERSONA_STEPS[step][0]] = message.text.strip()[:3000]
    if step + 1 < len(PERSONA_STEPS):
        await _ask(message, PERSONA_STEPS[step + 1][1])
        return
    _persona_drafts.pop(uid, None)
    await _build_persona(message, draft)


async def on_style_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    choice = q.data.split(":", 1)[1]
    try:
        if choice == "ok":
            await q.answer("Оставили ✓")
            await q.edit_message_reply_markup(None)
            return
        if choice == "new":
            await q.answer()
            _persona_drafts[uid] = {}
            await q.message.reply_text(
                "🧩 Перенесём персонажа к нам: я спрошу 4 вещи по очереди. Скопируйте их со страницы персонажа "
                "в Character.AI. Персонаж меняет только тон моих ответов.",
            )
            await _ask(q.message, PERSONA_STEPS[0][1])
            return
        if choice == "redo":
            p = await styles.persona(uid)
            await q.answer()
            if not p:
                await q.message.reply_text("Персонажа нет. Создать: /style → «🧩 Свой персонаж».")
                return
            await q.edit_message_reply_markup(None)
            await _build_persona(q.message, p)
            return
        if choice in styles.BUILTIN or (choice == styles.EMINEMOVNA and styles.eminemovna_profile()):
            await scheduler.update_settings(uid, style=choice)
        elif choice == styles.CUSTOM and await styles.persona(uid):
            await scheduler.update_settings(uid, style=choice)
        else:
            await q.answer("Этот стиль недоступен")
            return
        await _ack(q)
        text, kb = await _style_view(uid)
    except Exception as e:
        log.exception("style button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


# ---------- 🎨 ИИ-иконки проектов ----------
# При создании проекта ИИ придумывает образ, генератор картинок рисует иконку в стиле из design/icon_style.md,
# бот сразу ставит её на страницу проекта в Notion и показывает: оставить, другой вариант или без иконки.
# callback_data: ic:<проект>:ok | ic:<проект>:new | ic:<проект>:no

_icon_attempts: dict[str, int] = {}


def _icon_markup(pid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [Btn("✅ Оставить", callback_data=f"ic:{pid}:ok"), Btn("🔄 Другой вариант", callback_data=f"ic:{pid}:new")],
        [Btn("✖️ Без иконки", callback_data=f"ic:{pid}:no")],
    ])  # fmt: skip


async def make_icon(message: Message, project: dict) -> None:
    if not await ai_allowed(message):
        return
    attempt = _icon_attempts.get(project["id"], 0)
    _icon_attempts[project["id"]] = attempt + 1
    status = await message.reply_text(f"🎨 Рисую иконку для «{project['name']}»…")
    try:
        prompt = await ai.icon_prompt(project["name"], await project_context(project["name"]), attempt)
        image = await ai.draw(prompt)
        upload = await notion.upload_file(image, "icon.png", "image/png")
        await notion.set_icon(project["id"], upload)
    except Exception as e:
        log.exception("icon failed")
        await status.edit_text(
            f"🎨 Иконку нарисовать не получилось: {e}"[:3500]
            + "\nПопробовать ещё раз: /projects → проект → «🎨 Иконка»."
        )
        return
    try:
        await status.delete()
    except Exception:
        pass
    await message.reply_photo(
        image, caption=f"🎨 Иконка «{project['name']}» уже стоит в Notion.", reply_markup=_icon_markup(project["id"])
    )


async def auto_icon(message: Message, project: dict) -> None:
    """Иконка сама при создании проекта, если не выключено переменной AUTO_ICONS=0."""
    if c.AUTO_ICONS:
        await make_icon(message, project)


async def on_icon_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    _, pid, action = q.data.split(":")
    try:
        project = await notion.get_project(pid)
        if not project or not notion.can_see(project, uid) or not _can_manage(uid, project):
            raise PermissionError("Иконку меняет автор проекта или владелица.")
        if action == "ok":
            await q.answer("Оставили ✓")
            await q.edit_message_reply_markup(None)
        elif action == "no":
            await notion.set_icon(project["id"], None)
            await q.answer("Иконка убрана")
            await q.edit_message_caption(f"✖️ «{project['name']}» без иконки.", reply_markup=None)
        else:
            await q.answer()
            if q.message.photo:
                await q.edit_message_reply_markup(None)
            await make_icon(q.message, project)
    except Exception as e:
        log.exception("icon button failed")
        await _fail(q, e)


# ---------- 👥 командные проекты ----------
# Проект, в который несколько участников вместе вносят заметки. Создаёт владелица (или все, если TEAM_PROJECTS_BY_MEMBERS=1).
# Участники видят заметки друг друга в ленте и сводке, удалять могут только свои.
# callback_data: tm:<проект> (выбор участников) | tm:<проект>:<tg> (добавить/убрать) | fd:<проект> (лента)
#                fv:<page_id> (заметка из ленты целиком) | fs:<проект> (ИИ-сводка сейчас)

TEAM_PROMPT = "👥 Как назовём командный проект? Напишите название ответом на это сообщение."
FEED_SIZE = 15


def can_create_team(uid: int) -> bool:
    return is_owner(uid) or c.TEAM_PROJECTS_BY_MEMBERS


async def _pinned_project(uid: int) -> dict | None:
    """Проект режима «📌 Писать в», если он ещё открыт и человеку виден."""
    pid = (await scheduler.get_settings(uid)).get("active_project")
    if not pid:
        return None
    project = await notion.get_project(pid)
    if not project or not notion.can_see(project, uid) or project["status"] == notion.STATUS_CLOSED:
        return None
    return project


async def notify_team(bot, project: dict, page_id: str, author_id: int) -> None:
    """Остальным участникам командного проекта — короткое сообщение о новой заметке (если не выключили)."""
    item = await notion.page_info(page_id)
    who = item.get("author") or "Участник"
    text = (
        f"👥 «{escape(project['name'])}»: новая заметка\n"
        f'✍️ {escape(who)}: <a href="{item["url"]}">{escape(item["title"])}</a>'
    )
    kb = InlineKeyboardMarkup([[Btn("👁 Открыть", callback_data=f"fv:{page_id}"), Btn("📰 Лента", callback_data=f"fd:{project['id']}")]])
    for uid in notion.team_people(project):
        if uid == author_id or not is_member(uid):
            continue
        try:
            if not (await scheduler.get_settings(uid)).get("team_notify", True):
                continue
            await bot.send_message(uid, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb)
        except Exception:
            log.exception("team notify %s failed", uid)


async def _file(bot, uid: int, page_id: str, name: str, skip_review: bool = False) -> dict:
    """Кладёт заметку в проект; в командном проекте сообщает остальным участникам."""
    project = await notion.file_to_project(page_id, name, skip_review)
    if project["kind"] == notion.KIND_TEAM:
        try:
            await notify_team(bot, project, page_id, uid)
        except Exception:
            log.exception("team notify failed")
    return project


async def can_read(uid: int, page_id: str) -> dict:
    """Читать заметку можно свою, а в командном проекте — заметки всех его участников. Владелица — любые."""
    item = await notion.page_info(page_id)
    if is_owner(uid) or item.get("author_id") == uid:
        return item
    project = await notion.get_project(item["project_id"]) if item.get("project_id") else None
    if project and notion.is_team_member(project, uid):
        return item
    raise PermissionError("Эта заметка вам недоступна.")


async def _team_members_view(project: dict) -> tuple[str, InlineKeyboardMarkup]:
    people = [m for m in await notion.members() if m["tg"] != project["creator"]]
    pid = project["id"]
    if people:
        text = f"👥 Кто в проекте «{project['name']}»? Нажмите на человека, чтобы добавить или убрать."
    else:
        text = "Участников бота пока нет. Пригласите их: /invite — и потом добавьте в проект здесь."
    rows = [
        [Btn(("✅ " if m["tg"] in project["members"] else "▫️ ") + m["name"], callback_data=f"tm:{pid}:{m['tg']}")]
        for m in people
    ]
    rows.append([Btn("✔️ Готово", callback_data=f"pr:{pid}")])
    return text, InlineKeyboardMarkup(rows)


async def _create_team(message: Message, raw: str) -> None:
    uid = message.chat_id
    name = raw.strip().splitlines()[0][:100] if raw.strip() else ""
    if not name:
        await message.reply_text("Напишите название, например: /teamproject Сайт студии")
        return
    if await notion.get_project(name):
        await message.reply_text(f"Проект «{name}» уже есть. Сделать его командным: /projects → проект → «👥 Командный».")
        return
    project = await notion.create_project(name, notion.KIND_TEAM, uid, [])
    text, kb = await _team_members_view(project)
    await message.reply_text(f"✅ Командный проект «{name}» создан.\n\n" + text, reply_markup=kb)
    await _ask_sphere(message, project)


async def teamproject_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    if not can_create_team(update.effective_user.id):
        await update.message.reply_text("Командные проекты пока создаёт только владелица бота.")
        return
    raw = re.sub(r"^/teamproject(@\w+)?", "", update.message.text, count=1)
    if not raw.strip():
        await _ask(update.message, TEAM_PROMPT, input_field_placeholder="Сайт студии")
        return
    await _create_team(update.message, raw)


async def _feed_view(uid: int, project: dict) -> tuple[str, InlineKeyboardMarkup]:
    items = await notion.notes_in_scope(uid, project=project["name"], limit=FEED_SIZE)
    pid = project["id"]
    if not items:
        text = f"📰 «{escape(project['name'])}»: заметок пока нет."
    else:
        lines = [
            f'{i}. <a href="{it["url"]}">{escape(it["title"])}</a> — {escape(it.get("author") or "—")}, {it["created"][8:10]}.{it["created"][5:7]}'
            for i, it in enumerate(items, 1)
        ]
        text = f"📰 <b>«{escape(project['name'])}»</b> — последние заметки:\n\n" + "\n".join(lines) + "\n\n👁 Номер — открыть заметку здесь."
    buttons = [Btn(str(i), callback_data=f"fv:{it['id']}") for i, it in enumerate(items[:10], 1)]
    rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
    if project["kind"] == notion.KIND_TEAM:
        rows.append([Btn("🤖 Сводка сейчас", callback_data=f"fs:{pid}")])
    rows.append([Btn("↩️ Карточка проекта", callback_data=f"pr:{pid}")])
    return text, InlineKeyboardMarkup(rows)


async def feed_cmd(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    raw = re.sub(r"^/feed(@\w+)?", "", update.message.text, count=1).strip()
    if raw:
        # Сначала ищем сферу (без учёта эмодзи и регистра), потом проект
        areas = await notion.spheres()
        idx = next((i for i, a in enumerate(areas) if notion._bare(a["name"]) == notion._bare(raw)), None)
        if idx is not None:
            text, kb = await _sphere_feed_view(uid, str(idx))
        else:
            project = await notion.get_project(raw)
            if not project or not notion.can_see(project, uid):
                await update.message.reply_text(f"Сферы или проекта «{raw}» нет. Список сфер: /feed")
                return
            text, kb = await _feed_view(uid, project)
        await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    text, kb = await _spheres_feed_menu(uid)
    await update.message.reply_text(text, reply_markup=kb)


async def _send_summary(message: Message, uid: int, project: dict) -> None:
    if not await ai_allowed(message):
        return
    status = await message.reply_text(f"📚 Читаю заметки «{project['name']}»…")
    try:
        text, count, truncated = await team.summary(project, uid)
    except Exception as e:
        log.exception("summary failed")
        await status.edit_text(f"❌ ИИ не ответил: {e}"[:4000])
        return
    if not text:
        await status.edit_text("🤷 В проекте пока нет заметок.")
        return
    parts = team.summary_messages(project, text, count, "Сводка")
    if truncated:
        parts[-1] += "\n\n⚠️ Заметок очень много, ИИ прочитал не все."
    for i, part in enumerate(parts):
        if i == 0:
            await status.edit_text(part, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        else:
            await message.reply_text(part, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_team_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    if not is_member(uid):
        await q.answer()
        return
    action, key, *rest = q.data.split(":")
    try:
        if action == "fd" and key in ("all", "s"):
            await q.answer()
            text, kb = await (_spheres_feed_menu(uid) if key == "all" else _sphere_feed_view(uid, rest[0]))
            await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        if action == "fv":
            await can_read(uid, key)
            await q.answer()
            await show_note(q.message, key)
            return
        project = await notion.get_project(key)
        if not project or not notion.can_see(project, uid):
            raise PermissionError("Этот проект недоступен.")
        if action == "fd":
            await q.answer()
            text, kb = await _feed_view(uid, project)
            await q.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            return
        if action == "fs":
            await q.answer()
            await _send_summary(q.message, uid, project)
            return
        # tm — участники проекта
        if not _can_manage(uid, project) or project["kind"] != notion.KIND_TEAM:
            raise PermissionError("Состав проекта меняет его автор или владелица.")
        if rest:
            tg = int(rest[0])
            if tg not in {m["tg"] for m in await notion.members()}:
                raise PermissionError("Такого участника нет.")
            members = [m for m in project["members"] if m != tg] if tg in project["members"] else project["members"] + [tg]
            await notion.update_project(project["id"], members=members)
            added = tg in members
            await q.answer("Добавлен(а) ✓" if added else "Убран(а) из проекта")
            if added:
                try:
                    await q.get_bot().send_message(
                        tg,
                        f"👥 Вас добавили в командный проект «{project['name']}».\n"
                        "Заметки туда: кнопка «📁 В проект» под заметкой, или «📌 Писать сюда» в карточке проекта — "
                        "тогда все новые заметки сразу попадают в него.",
                        reply_markup=InlineKeyboardMarkup([[Btn("📁 Открыть проект", callback_data=f"pr:{project['id']}")]]),
                    )
                except Exception:
                    log.exception("could not tell %s about team", tg)
            project = await notion.get_project(project["id"])
        else:
            await q.answer()
        text, kb = await _team_members_view(project)
    except Exception as e:
        log.exception("team button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb)


async def razbor(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    text, kb = await _review_view(update.effective_user.id, 0)
    await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def on_button(update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_member(q.from_user.id):
        await q.answer()
        return
    action, *args = q.data.split(":")
    show_projects = types_step = False
    group = None
    try:
        if action != "r":
            await own_page(q.from_user.id, args[0])
        if action == "t":
            page_id, idx, k = args[0], int(args[1]), int(args[2])
            names = await notion.types()
            if idx >= len(names):
                await q.answer("Список типов изменился, попробуйте ещё раз")
            else:
                await notion.set_type(page_id, names[idx])
                await q.answer(f"{names[idx]} ✓")
                item = await notion.page_info(page_id)
                await _edit(q, 
                    f'<a href="{item["url"]}">{escape(item["title"])}</a> → {escape(names[idx])} ✓\n\n'
                    "Раскрыть заметку под этот тип? ИИ задаст несколько вопросов по одному и соберёт подробное описание."
                    + await _hint(q.from_user.id, "expand"),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=InlineKeyboardMarkup(
                        [[Btn("✨ Раскрыть", callback_data=f"x:{page_id}:{k}"), Btn("⏭ Следующая", callback_data=f"r:{k}")],
                         [Btn("❔ Что такое «раскрыть»", callback_data="hp:expand")]]
                        + (
                            [[Btn("⏰ Поставить срок", callback_data=f"w:{page_id}:{k}")]]
                            if not item.get("when") and re.search(r"напомин|событ|задач", names[idx].lower())
                            else []
                        )
                        + ([[Btn("🎨 Арт-директор", callback_data=f"ad:{page_id}")]] if "референс" in names[idx].lower() else [])
                    ),
                )
                return
        elif action == "x":
            # Карточка сразу переходит к следующей заметке, а черновик описания приходит отдельными сообщениями ниже
            page_id, k = args[0], int(args[1])
            # Карточка разбора ждёт, пока идёт разговор: после него вернётесь к ней кнопкой
            await q.answer()
            await q.edit_message_reply_markup(InlineKeyboardMarkup([[Btn("⏭ К следующей заметке", callback_data=f"r:{k}")]]))
            await start_interview(q.message, page_id)
            return
        elif action == "pj":
            page_id, k = args[0], int(args[1])
            show_projects = True
            await q.answer()
        elif action == "pn":
            page_id, k = args[0], int(args[1])
            types_step = True
            await q.answer("Без проекта — теперь тип")
        elif action == "ra":
            page_id, group, k = args[0], int(args[1]), int(args[2])
            await q.answer()
        elif action == "p":
            page_id, idx, k = args[0], int(args[1]), int(args[2])
            projects = await notion.projects(q.from_user.id)
            if idx >= len(projects):
                await q.answer("Список проектов изменился, попробуйте ещё раз")
            else:
                await _file(q.get_bot(), q.from_user.id, page_id, projects[idx])
                await q.answer(f"→ {projects[idx]}")
        elif action == "d":
            page_id, k = args[0], int(args[1])
            await notion.trash(page_id)
            await q.answer("Удалено (можно восстановить из корзины Notion)")
        elif action == "v":
            await q.answer()
            await show_note(q.message, args[0])
            return
        else:
            k = int(args[0])
            await q.answer()
        text, kb = await _review_view(q.from_user.id, k, show_projects, types_step, group)
    except Exception as e:
        log.exception("button failed")
        await _fail(q, e)
        return
    await _edit(q, text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ---------- запуск ----------

COMMANDS = [
    ("menu", "Меню: все разделы"),
    ("notes", "Все заметки"),
    ("sweep", "Перебрать все: закрыть или удалить"),
    ("printnotes", "Все заметки в PDF для печати"),
    ("cards", "Карточки задач для вырезания"),
    ("crossed", "Зачёркнутое на распечатке → удалить"),
    ("feed", "Лента по сферам"),
    ("start", "Знакомство с ботом"),
    ("help", "Помощь: /help и вопрос"),
    ("razbor", "Разобрать входящие"),
    ("projects", "Список проектов"),
    ("addproject", "Добавить проект"),
    ("tidy", "Навести порядок: разложить заметки"),
    ("overlaps", "Похожие цели: найти и объединить"),
    ("ask", "Спросить ИИ по заметкам"),
    ("settings", "Часовой пояс и время разбора"),
    ("style", "Стиль общения бота"),
    ("artdirector", "Арт-директор: палитра и свет референса"),
    ("schedule", "Расписание и PDF"),
    ("report", "Недельный отчёт"),
    ("types", "Типы записей"),
    ("areas", "Сферы деятельности"),
    ("addtype", "Добавить тип"),
]
OWNER_EXTRA = [
    ("invite", "Пригласить участника"),
    ("members", "Участники и приглашения"),
    ("teamproject", "Командный проект"),
    ("timetable", "Моё расписание уроков"),
    ("widget", "Виджет на рабочий стол Mac"),
    ("focus", "Техники: таймер, матрица, лягушка"),
    ("autoplan", "Задачи в свободные окна дня"),
    ("spotify", "Музыка для таймера"),
    ("banners", "Картинки разделов"),
]


async def set_commands(app: Application) -> None:
    """Меню «/» в Telegram (у владелицы в нём больше команд) и список участников из Notion."""
    await app.bot.set_my_commands(COMMANDS)
    if c.OWNER_ID:
        await app.bot.set_my_commands(COMMANDS + OWNER_EXTRA, scope=BotCommandScopeChat(c.OWNER_ID))
    try:
        log.info("projects: %s", await notion.ensure_projects())
        log.info("spheres: %s", await notion.seed_spheres())
        if c.OWNER_ID and not await notion.get_value("seed:printout_ask:1"):
            # владелица попросила: утром спросить фото последних распечатанных листков, чтобы синхронизироваться
            now = scheduler.local_now(await scheduler.get_settings(c.OWNER_ID))
            day = now.date() if now.time() < scheduler.PRINTOUT_ASK_AT else now.date() + timedelta(days=1)
            await scheduler.update_settings(c.OWNER_ID, printout_ask=day.isoformat())
            await notion.set_value("seed:printout_ask:1", day.isoformat())
        seeded = await timetable.seed_owner(c.OWNER_ID)
        log.info("timetable: %s", seeded)
        log.info("timetable upgrade: %s", await timetable.upgrade_owner(c.OWNER_ID))
        reloaded = await timetable.reload_owner(c.OWNER_ID)
        log.info("timetable reload: %s", reloaded)
        if reloaded.startswith("загружено"):
            seeded = "загружено (новое расписание)"
        today = scheduler.local_now(await scheduler.get_settings(c.OWNER_ID)).date()
        extra = await timetable.apply_owner_changes(c.OWNER_ID, today)
        log.info("timetable changes: %s", extra)
        if extra and not seeded.startswith("загружено"):
            await app.bot.send_message(c.OWNER_ID, "🎒 Внесла в твоё расписание:\n\n" + "\n".join(extra))
        if not await notion.get_value("seed:autoplan:1"):
            # владелица попросила: ИИ сам вставляет задачи в свободные окна — каждое утро
            await scheduler.update_settings(c.OWNER_ID, autoplan=focus.AUTOPLAN_AT)
            await notion.set_value("seed:autoplan:1", focus.AUTOPLAN_AT)
        reset = await notes_reset.run(app.bot, c.OWNER_ID)
        if reset:
            await app.bot.send_message(c.OWNER_ID, reset)
        updated = await notes_reset.run_updates(c.OWNER_ID, today.strftime("%d.%m"))
        if updated:
            await app.bot.send_message(c.OWNER_ID, "\n".join(updated))
        if seeded.startswith("загружено"):
            text, kb = await _tt_view(c.OWNER_ID)
            await app.bot.send_message(
                c.OWNER_ID, "🎒 Обновила твоё расписание: репетиторы — китайский (пн 10–11, ср 12–13), математика (пн и чт 15–16), Гетало (пт 17:30–18:30), русский язык с Евгением (пт 15:00–16:30, ссылка Zoom), обществознание (чт 10–11), английский (сб 13:20), разговорный английский (пн 12:30); танцы и уроки — как были."
                + ("\n\nИ разово:\n" + "\n".join(extra) if extra else "") + "\n\n" + text,
                reply_markup=kb, parse_mode=ParseMode.HTML,
            )  # fmt: skip
    except Exception:
        log.exception("could not prepare projects")
    try:
        member.add_user_ids([m["tg"] for m in await notion.members()])
    except Exception:
        # Без списка участников бот всё равно работает для владелицы
        log.exception("could not load members")


async def _announce_tick_link(app: Application) -> None:
    """Один раз присылает владелице ссылку планировщика для cron-job.org: команды, которая её показывает, нет."""
    try:
        if await notion.get_value("announced:tick") is not None:
            return
        url = f"{c.WEBHOOK_BASE.rstrip('/')}/tick/{c.secret('tick')}"
        await app.bot.send_message(
            c.OWNER_ID,
            "⏱ Новый планировщик готов. Одна настройка в cron-job.org:\n\n"
            f"1. Создайте задачу с адресом:\n{url}\n"
            "2. Расписание: каждые 5 минут (Every 5 minutes).\n"
            "3. Две старые задачи на 20:00 и 20:03 удалите.\n\n"
            "Ссылку никому не показывайте, это сообщение можно удалить после настройки. "
            "Время разбора и часовой пояс теперь меняются в /settings.",
            disable_web_page_preview=True,
        )
        await notion.set_value("announced:tick", datetime.now(timezone.utc).isoformat())
    except Exception:
        log.exception("could not announce tick link")


async def serve(app: Application) -> None:
    """Свой веб-сервер вместо run_webhook: кроме Telegram он принимает вечерний пинг от cron-job.org."""
    webhook_secret = c.secret("webhook")
    last_force = [-1e9]

    async def telegram(request: web.Request) -> web.Response:
        if not secrets.compare_digest(request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""), webhook_secret):
            return web.Response(status=403)
        await app.update_queue.put(Update.de_json(await request.json(), app.bot))
        return web.Response()

    async def tick_hook(request: web.Request) -> web.Response:
        # /tick/<секрет> — планировщик; старая ссылка /remind/<секрет> работает так же, пока её не заменят в cron-job.org
        purpose = "tick" if request.path.startswith("/tick/") else "remind"
        if not secrets.compare_digest(request.match_info["secret"], c.secret(purpose)):
            return web.Response(status=404)
        force = request.query.get("force")
        if force:
            # Ручная проверка — только для владелицы и не чаще раза в минуту
            now = asyncio.get_running_loop().time()
            if now - last_force[0] < 60:
                return web.Response(status=429, text="Не чаще раза в минуту")
            last_force[0] = now
        users = [c.OWNER_ID] if force else sorted(member.user_ids)
        try:
            result = await scheduler.tick(app.bot, users, force="evening" if force else None)
        except Exception as e:
            log.exception("tick failed")
            return web.Response(status=500, text=str(e))
        return web.Response(text=result)

    async def health(_: web.Request) -> web.Response:
        return web.Response(text="ok")

    server = web.Application()
    server.add_routes(
        [
            web.post("/telegram", telegram),
            web.get("/tick/{secret}", tick_hook),
            web.post("/tick/{secret}", tick_hook),
            web.get("/remind/{secret}", tick_hook),
            web.post("/remind/{secret}", tick_hook),
            web.get("/", health),
            *widget.routes(app.bot),  # 🖥 виджет на рабочем столе Mac (bot/widget.py)
            *focus.routes(app.bot),  # ⏱ страница техник, автоплан, Spotify (bot/focus.py)
        ]
    )
    runner = web.AppRunner(server)
    await runner.setup()
    async with app:
        await app.bot.set_webhook(
            f"{c.WEBHOOK_BASE.rstrip('/')}/telegram", secret_token=webhook_secret, allowed_updates=Update.ALL_TYPES
        )
        await app.start()
        await web.TCPSite(runner, "0.0.0.0", c.PORT).start()
        log.info("Сервер слушает порт %s", c.PORT)
        # Разовые дела при запуске (чистка заметок, расписание) бывают долгими — бот при этом уже отвечает
        startup = asyncio.create_task(_startup(app))
        try:
            await asyncio.Event().wait()
        finally:
            await runner.cleanup()
            await app.stop()


async def _startup(app: Application) -> None:
    try:
        await set_commands(app)
        await _announce_tick_link(app)
    except Exception:
        log.exception("startup tasks failed")


async def _ask(message: Message, prompt: str, **placeholder) -> Message:
    """Вопрос, на который отвечают сообщением. Реплика стиля — в конце: бот узнаёт ответ по началу текста вопроса."""
    phrase = await styles.line(message.chat_id, "ask")
    return await message.reply_text(prompt + (f"\n\n{phrase}" if phrase else ""), reply_markup=ForceReply(**placeholder))


async def _ack(q, default: str = "Сохранено ✓") -> None:
    """Короткое «готово» на нажатие кнопки — в стиле человека, если стиль выбран."""
    phrase = await styles.line(q.from_user.id, "ok")
    if not phrase:
        await q.answer(default)
    else:
        # «Сохранено» говорит то же, что реплика стиля, — оставляем одну; конкретику («→ Проект») — дописываем
        await q.answer(phrase if default == "Сохранено ✓" else f"{phrase} {default}")


async def _fail(q, error: Exception) -> None:
    """Показывает ошибку кнопки: всплывающим окном, а если на нажатие уже ответили — сообщением в чат."""
    try:
        await q.answer(f"Ошибка: {error}"[:200], show_alert=True)
    except Exception:
        await q.message.reply_text(f"❌ Ошибка: {error}"[:4000])


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Последняя линия: любая необработанная ошибка приходит владелице в чат, а не теряется молча."""
    log.error("unhandled error", exc_info=ctx.error)
    if not c.OWNER_ID:
        return
    where = ""
    if isinstance(update, Update):
        if update.callback_query:
            where = f" (кнопка {update.callback_query.data.split(':')[0]})"
        elif update.message:
            where = " (сообщение)"
    try:
        user = update.effective_user if isinstance(update, Update) else None
        who = f" у {user.full_name}" if user and not is_owner(user.id) else ""
        await ctx.bot.send_message(c.OWNER_ID, f"⚠️ Что-то пошло не так{who}{where}: {type(ctx.error).__name__}: {ctx.error}"[:4000])
        if user and not is_owner(user.id) and is_member(user.id):
            await ctx.bot.send_message(user.id, "⚠️ Что-то пошло не так. Владелица уже получила сообщение об ошибке.")
    except Exception:
        log.exception("could not report error")


def build_app(webhook: bool) -> Application:
    builder = Application.builder().token(c.TELEGRAM_TOKEN).concurrent_updates(True).post_init(set_commands)
    if webhook:
        builder = builder.updater(None)  # обновления приходят в наш сервер, встроенный не нужен
    app = builder.build()
    app.add_handler(TypeHandler(Update, private_only), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_menu, pattern=r"^m:"))
    # Люди без доступа: что бы ни прислали, бот просит код приглашения
    app.add_handler(MessageHandler(~member, stranger))
    app.add_handler(CommandHandler("razbor", razbor, filters=member))
    app.add_handler(CommandHandler("projects", projects_cmd, filters=member))
    app.add_handler(CommandHandler("ask", ask_cmd, filters=member))
    app.add_handler(CommandHandler("addproject", addproject, filters=member))
    app.add_handler(CommandHandler("teamproject", teamproject_cmd, filters=member))
    app.add_handler(CommandHandler("feed", feed_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_team_button, pattern=r"^(tm|fd|fv|fs):"))
    app.add_handler(CallbackQueryHandler(on_icon_button, pattern=r"^ic:"))
    app.add_handler(CommandHandler("style", style_cmd, filters=member))
    app.add_handler(CommandHandler("help", help_cmd, filters=member))
    app.add_handler(CommandHandler("tour", tour_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_tour_button, pattern=r"^tour:"))
    app.add_handler(CallbackQueryHandler(on_hint_button, pattern=r"^hp:"))
    app.add_handler(CommandHandler(["artdirector", "ad"], artdirector_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_ad_button, pattern=r"^ad:"))
    app.add_handler(CommandHandler("banners", banners_cmd, filters=owner))
    app.add_handler(CallbackQueryHandler(on_banner_button, pattern=r"^bn:"))
    app.add_handler(CallbackQueryHandler(on_style_button, pattern=r"^sy:"))
    app.add_handler(CommandHandler("settings", settings_cmd, filters=member))
    app.add_handler(CommandHandler("types", types_cmd, filters=member))
    app.add_handler(CommandHandler("addtype", addtype, filters=member))
    app.add_handler(CallbackQueryHandler(on_type_button, pattern=r"^t[akl]"))
    app.add_handler(CallbackQueryHandler(on_when_button, pattern=r"^w[vcx]?:"))
    app.add_handler(CallbackQueryHandler(on_deadline_button, pattern=r"^(dl:|ov$)"))
    app.add_handler(CallbackQueryHandler(on_hot_button, pattern=r"^hd:"))
    app.add_handler(CommandHandler("tidy", tidy_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_tidy_button, pattern=r"^td:"))
    app.add_handler(CommandHandler("overlaps", overlaps_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_overlap_button, pattern=r"^og:"))
    app.add_handler(CommandHandler("notes", notes_cmd, filters=member))
    app.add_handler(CommandHandler("sweep", sweep_cmd, filters=member))
    app.add_handler(CommandHandler("printnotes", print_cmd, filters=member))
    app.add_handler(CommandHandler("cards", cards_cmd, filters=member))
    app.add_handler(CommandHandler("widget", widget_cmd, filters=member))
    app.add_handler(CommandHandler("focus", focus_cmd, filters=member))
    app.add_handler(CommandHandler("autoplan", autoplan_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_autoplan_button, pattern=r"^ap:"))
    app.add_handler(CommandHandler("spotify", spotify_cmd, filters=member))
    app.add_handler(CommandHandler("playlist", playlist_cmd, filters=member))
    app.add_handler(CommandHandler("crossed", crossed_cmd, filters=member))
    app.add_handler(CommandHandler("timetable", timetable_cmd, filters=owner))
    app.add_handler(CallbackQueryHandler(on_timetable_button, pattern=r"^(tt|td2):"))
    app.add_handler(CallbackQueryHandler(on_homework_button, pattern=r"^hw:"))
    app.add_handler(CallbackQueryHandler(on_browse_button, pattern=r"^nb:"))
    app.add_handler(CallbackQueryHandler(on_card_button, pattern=r"^nc:"))
    app.add_handler(CallbackQueryHandler(on_sweep_button, pattern=r"^sw:"))
    app.add_handler(CallbackQueryHandler(on_split_button, pattern=r"^sp:"))
    app.add_handler(CallbackQueryHandler(on_print_button, pattern=r"^(pf|cr):"))
    app.add_handler(CallbackQueryHandler(on_comment_button, pattern=r"^cm:"))
    app.add_handler(CallbackQueryHandler(on_checkin_button, pattern=r"^ci:"))
    app.add_handler(CommandHandler("schedule", schedule_cmd, filters=member))
    app.add_handler(CommandHandler("report", report_cmd, filters=member))
    app.add_handler(CallbackQueryHandler(on_mood_button, pattern=r"^md:"))
    app.add_handler(CallbackQueryHandler(on_report_button, pattern=r"^rp:"))
    app.add_handler(CallbackQueryHandler(on_schedule_button, pattern=r"^(sc:|sca$|scx$)"))
    app.add_handler(CallbackQueryHandler(on_quick_button, pattern=r"^k[qan]"))
    app.add_handler(CallbackQueryHandler(on_batch_button, pattern=r"^b(t|a|p|pp|y|yy|d|dd|r|x|b)(:|$)"))
    app.add_handler(CallbackQueryHandler(on_settings_button, pattern=r"^st:"))
    app.add_handler(CommandHandler("invite", invite_cmd, filters=owner))
    app.add_handler(CommandHandler("members", members_cmd, filters=owner))
    app.add_handler(CallbackQueryHandler(on_member_button, pattern=r"^m[rkils]"))
    app.add_handler(CallbackQueryHandler(on_scope_button, pattern=r"^q:"))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(r|t|x|pj|pn|ra|p|d|v):"))
    app.add_handler(CallbackQueryHandler(on_expand_button, pattern=r"^x[sc]:"))
    app.add_handler(CallbackQueryHandler(on_interview_button, pattern=r"^xi:"))
    app.add_handler(CallbackQueryHandler(lambda u, _: u.callback_query.answer(), pattern=r"^noop$"))
    app.add_handler(CallbackQueryHandler(on_panel, pattern=r"^n[pxs]?:"))
    app.add_handler(CallbackQueryHandler(on_ai_button, pattern=r"^aq?:"))
    app.add_handler(CallbackQueryHandler(on_project_button, pattern=r"^(pr:|ps:|pl$|plc$)"))
    app.add_handler(CommandHandler("addarea", addarea, filters=member))
    app.add_handler(CommandHandler("areas", areas_cmd, filters=member))
    app.add_handler(MessageHandler(member & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(member & (filters.PHOTO | filters.Document.IMAGE), on_photo))
    app.add_handler(MessageHandler(member & (filters.VOICE | filters.AUDIO), on_voice))
    app.add_handler(MessageHandler(member & filters.Document.ALL & ~filters.Document.IMAGE, on_document))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    c.require("TELEGRAM_TOKEN", "HF_TOKEN", "NOTION_TOKEN")
    app = build_app(webhook=bool(c.WEBHOOK_BASE))
    if c.WEBHOOK_BASE:
        asyncio.run(serve(app))
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
