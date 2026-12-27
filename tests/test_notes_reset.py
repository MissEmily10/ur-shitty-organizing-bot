"""🧹 Разовая чистка заметок владелицы: список старых — файлом, старые — в корзину, новые задачи из файла
(у индивидуального проекта — шаги со сроками), порядок как в её списке; второй запуск ничего не трогает."""

import asyncio
import json

import harness as h

from bot import notes_reset, notion

old = [{"id": "o1", "title": "Старая", "url": "https://n/o1", "when": "2026-11-01", "parent_id": None, "author": "Эмили"},
       {"id": "o2", "title": "Шажок", "url": "https://n/o2", "when": None, "parent_id": "o1", "author": "Эмили"}]  # fmt: skip
trashed, created, typed = [], [], []
values: dict[str, str] = {}


async def run():
    async def open_notes(uid, limit=500):
        return [dict(n) for n in old if n["id"] not in trashed] + [{"id": c[0], "title": c[1], "url": "", "when": c[2], "parent_id": c[3], "author": c[4]} for c in created if c[0] not in trashed]

    async def trash(pid):
        trashed.append(pid)

    async def create_idea(title, source, tags, blocks, details, author_id=0, author="", when=None, ai_type=None, parent=None):
        pid = f"n{len(created)}"
        created.append((pid, title, when, parent, author, blocks))
        return pid, f"https://n/{pid}"

    async def set_type(pid, t):
        typed.append(t)

    async def get_value(k):
        return values.get(k)

    async def set_value(k, v):
        values[k] = v

    notion.open_notes, notion.trash, notion.create_idea, notion.set_type = open_notes, trash, create_idea, set_type
    notion.get_value, notion.set_value = get_value, set_value
    values["autoplan_draft:42"] = json.dumps({"order": ["o1"]})
    values["focus:matrix:42"] = json.dumps({"o1": 1})
    app = await h.make_app()

    plan = json.loads(notes_reset.RESET_FILE.read_text(encoding="utf-8"))
    report = await notes_reset.run(app.bot, 42)
    doc = next(d for e, d in h.sent if e == "sendDocument")
    assert "Старая" in doc["document"].input_file_content.decode() and trashed == ["o1", "o2"]
    mains = [c for c in created if c[3] is None]
    assert [c[1] for c in mains] == [t["title"] for t in plan["tasks"]]
    big = next(t for t in plan["tasks"] if t.get("steps"))
    project = next(c for c in mains if c[1] == big["title"])
    steps = [c for c in created if c[3] == project[0]]
    assert [s[1] for s in steps] == [x["title"] for x in big["steps"]] and all(s[2] for s in steps), steps
    assert [s[2] for s in steps] == sorted(s[2] for s in steps), "шаги по порядку сроков"
    assert any(b["type"] == "to_do" for b in steps[0][5]) and any(b["type"] == "heading_1" for b in project[5])
    assert set(typed) == {"📋 Задача"} and all(c[4] == "Эмили" for c in created)
    assert json.loads(values["plan_order:42"]) == [c[0] for c in mains] and values[f"seed:notes_reset:{plan['id']}"] == "done"
    assert "2 старых" in report and f"{big['title']} — {len(steps)} шагов" in report, report
    assert values["autoplan_draft:42"] == "" and values["focus:matrix:42"] == "", "старый план на период — сброшен"

    # второй запуск: новые задачи не трогаются
    n = len(created)
    assert await notes_reset.run(app.bot, 42) is None and trashed == ["o1", "o2"] and len(created) == n
    # бота перезапустили после создания задач, но до корзины: продолжает — без дублей, старое в корзину, новое цело
    old.append({"id": "o3", "title": "Ещё старая", "url": "", "when": None, "parent_id": None, "author": "Эмили"})
    values[f"seed:notes_reset:{plan['id']}"] = "created:" + json.dumps([c[0] for c in mains])
    report = await notes_reset.run(app.bot, 42)
    assert trashed == ["o1", "o2", "o3"] and len(created) == n and "1 старых" in report, (trashed, report)
    assert values[f"seed:notes_reset:{plan['id']}"] == "done"
    # её план с дедлайнами вместо примерных шагов: новые шаги — раньше, чем старые уходят в корзину
    log = []
    real_trash = notion.trash

    async def trash2(pid):
        log.append(("trash", pid))
        await real_trash(pid)

    async def children(pid):
        return [{"id": c[0]} for c in created if c[3] == pid and c[0] not in trashed]

    rewritten = []

    async def rewrite(pid, title, blocks, stamp):
        rewritten.append((pid, title, blocks, stamp))

    async def open_notes2(uid, limit=500):
        return [{"id": c[0], "title": c[1], "url": "", "when": c[2], "parent_id": c[3], "author": c[4]} for c in created if c[0] not in trashed]

    notion.trash, notion.children, notion.rewrite, notion.open_notes = trash2, children, rewrite, open_notes2
    import tempfile
    from pathlib import Path
    upd = Path(tempfile.mkdtemp()) / "updates.json"
    upd.write_text(json.dumps([{"id": "t1", "find": big["title"], "text": "# Новый план", "steps": [
        {"title": "Шаг А", "when": "2027-01-10"}, {"title": "Шаг Б", "when": "2027-02-28"}]}]), encoding="utf-8")
    notes_reset.UPDATES_FILE = upd
    before = len(created)
    report = await notes_reset.run_updates(42, "06.12")
    new = [c for c in created[before:]]
    assert [c[1] for c in new] == ["Шаг А", "Шаг Б"] and all(c[3] == project[0] for c in new) and new[-1][2] == "2027-02-28"
    assert sorted(p for _, p in log) == sorted(s[0] for s in steps), "старые шаги — в корзину"
    assert rewritten[0][0] == project[0] and rewritten[0][1] == big["title"] and any(b["type"] == "heading_1" for b in rewritten[0][2])
    assert "2 шагов" in report[0] and "28.02" in report[0] and f"{len(steps)} шагов" in report[0], report
    assert await notes_reset.run_updates(42, "06.12") == [] and len(created) == before + 2, "второй раз — ничего"
    print("notes reset OK")


asyncio.run(run())
