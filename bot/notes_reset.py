"""Разовая «чистка» заметок владелицы по её просьбе (data/owner_notes_reset.json).

При запуске бота, один раз на каждый id из файла:
1. присылает владелице файл со списком всех открытых заметок (название + ссылка) — на всякий случай;
2. убирает эти заметки в корзину Notion (оттуда их можно вернуть 30 дней);
3. создаёт задачи из файла; у задачи могут быть шаги-подзадачи со сроками (колонка «Главная»);
4. ставит порядок задач в виджете — как в её списке.
Отметка `seed:notes_reset:<id>` ставится ДО удаления: даже если бот уснёт посреди работы, новые задачи
при следующем запуске не попадут под чистку."""

import io
import json
import logging
from pathlib import Path

from . import notion
from .markdown import to_blocks

log = logging.getLogger(__name__)

RESET_FILE = Path(__file__).resolve().parent.parent / "data" / "owner_notes_reset.json"
TASK_TYPE = "📋 Задача"


def _load() -> dict | None:
    if not RESET_FILE.exists():
        return None
    return json.loads(RESET_FILE.read_text(encoding="utf-8"))


def backup_text(notes: list[dict]) -> str:
    lines = [f"Заметки до чистки ({len(notes)}). Они в корзине Notion — оттуда можно вернуть в течение 30 дней.", ""]
    for n in notes:
        when = f" (срок {n['when'][:10]})" if n.get("when") else ""
        step = "   ↳ " if n.get("parent_id") else "• "
        lines.append(f"{step}{n['title']}{when}\n     {n['url']}")
    return "\n".join(lines) + "\n"


async def run(bot, uid: int, author: str = "") -> str | None:
    """Возвращает текст отчёта для владелицы или None, если делать нечего."""
    plan = _load()
    if not uid or not plan:
        return None
    key = f"seed:notes_reset:{plan['id']}"
    if await notion.get_value(key):
        return None
    await notion.set_value(key, "started")
    old = await notion.open_notes(uid, limit=2000)
    author = author or next((n["author"] for n in old if n.get("author")), "")
    if old:
        await bot.send_document(
            uid,
            document=io.BytesIO(backup_text(old).encode()),
            filename="заметки до чистки.txt",
            caption="🗂 Список заметок до чистки — на всякий случай. Все они в корзине Notion 30 дней.",
        )
    removed = 0
    for n in old:
        try:
            await notion.trash(n["id"])
            removed += 1
        except notion.NotionError:
            log.exception("could not trash %s", n["id"])  # уже удалена вручную и т. п.
    made, order = [], []
    for task in plan["tasks"]:
        pid, _ = await notion.create_idea(task["title"], "Текст", [], to_blocks(task.get("text", "")), [], uid, author,
                                          when=task.get("when"), ai_type=TASK_TYPE)  # fmt: skip
        await notion.set_type(pid, TASK_TYPE)
        order.append(pid)
        line = f"• {task['title']}"
        steps = task.get("steps") or []
        for s in steps:
            child, _ = await notion.create_idea(s["title"], "Текст", [], to_blocks(s.get("text", "")), [], uid, author,
                                                when=s.get("when"), ai_type=TASK_TYPE, parent=pid)  # fmt: skip
            await notion.set_type(child, TASK_TYPE)
        if steps:
            line += f" — {len(steps)} шагов, защита {steps[-1]['when'][8:10]}.{steps[-1]['when'][5:7]}"
        made.append(line)
    await notion.set_value(f"plan_order:{uid}", json.dumps(order))
    await notion.set_value(key, "done")
    return (f"🧹 Убрала в корзину Notion {removed} старых заметок (список — файлом выше) и оставила только твои задачи:\n\n"
            + "\n".join(made))  # fmt: skip
