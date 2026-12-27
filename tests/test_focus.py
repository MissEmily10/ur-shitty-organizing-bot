"""⏱ Техники и автоплан: свободные окна (занятия, «выехать до», свободное время), раскладка задач (лягушка первой,
не больше 3/4 окон), Айви Ли / 1-3-5 / матрица меняют выбор, блоки в виджете, страница /focus и её API
(секрет виджета или подпись Telegram), Spotify (одноразовая ссылка, пауза/плейлист), команды в Telegram."""

import asyncio
import hashlib
import hmac
import json
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import harness as h

from bot import ai, focus, main, notion, scheduler, timetable, widget
from bot import config as c

values: dict[str, str] = {}
DAY = scheduler.local_now(scheduler.DEFAULT_SETTINGS).date() + timedelta(days=1)  # завтра по её часам: автоплан бывает на сегодня и завтра
notes = [
    {"id": "a" * 32, "title": "Сайт Соне", "when": None, "parent_id": None, "author": "Э", "created_at": "1"},
    {"id": "b" * 32, "title": "Сделать индивидуальный проект", "when": None, "parent_id": None, "author": "Э", "created_at": "2"},
    {"id": "c" * 32, "title": "ИП: фундамент", "when": DAY.isoformat(), "parent_id": "b" * 32, "author": "Э", "created_at": "3"},
    {"id": "d" * 32, "title": "ИП: теория", "when": (DAY + timedelta(days=20)).isoformat(), "parent_id": "b" * 32, "author": "Э", "created_at": "4"},
    {"id": "e" * 32, "title": "Отправить дз по фото", "when": (DAY - timedelta(days=1)).isoformat(), "parent_id": None, "author": "Э", "created_at": "5"},
]


async def run():
    async def get_value(k):
        return values.get(k)

    async def set_value(k, v):
        values[k] = v

    async def open_notes(uid, limit=500):
        return [dict(n) for n in notes]

    async def nothing(*a, **k):
        return []

    notion.get_value, notion.set_value, notion.open_notes = get_value, set_value, open_notes
    notion.project_list, notion.spheres = nothing, nothing
    from bot import schedule
    schedule.occurrences = nothing
    await timetable.save(42, {"anchor": "2026-10-12", "bells": True, "items": [
        {"days": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"], "start": "10:00", "end": "11:00", "title": "Китайский", "room": "", "num": "", "teacher": "", "lesson": True, "week": None, "tutor": True},
        {"days": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"], "start": "16:20", "end": "", "title": "танцы (выехать до 15:00)", "room": "", "num": "", "teacher": "", "lesson": False, "week": None},
        {"days": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"], "start": "12:00", "end": "13:00", "title": "Свободное время", "room": "", "num": "", "teacher": "", "lesson": False, "week": None},
    ]})  # fmt: skip
    timetable._cache.clear()
    widget._plans_cache.clear()
    app = await h.make_app()

    # 1. окна: занятия с отступом 10 мин, «выехать до 15:00» — занято с 15:00, свободное время — не занятость
    items = await widget.day_items(42, DAY, with_plan=False)
    windows = focus.free_windows(focus.busy_spans(items))
    assert [(focus._hm(a), focus._hm(b)) for a, b in windows] == [("09:00", "09:50"), ("11:10", "14:50"), ("18:00", "21:30")], windows
    assert focus.free_windows(focus.busy_spans(items), after=13 * 60)[0] == (13 * 60, 14 * 60 + 50), "сегодня — не раньше, чем сейчас"

    # 2. задачи: у большой — ближайший шаг; порядок — как в виджете (горит первым)
    ts = await focus.tasks(42, DAY)
    assert [t["title"] for t in ts] == ["Отправить дз по фото", "ИП: фундамент", "Сайт Соне"], ts
    assert ts[1]["urgency"] == "fire", "срочность ближайшего шага, а не самой большой задачи"
    assert ts[1]["parent"] == "Сделать индивидуальный проект"

    # 3. автоплан от ИИ: задача — в первое окно, где помещается целиком; лягушка — первым делом дня
    asked = []

    async def plan_day(day, tasks, wins, free):
        asked.append((day, [t[0] for t in tasks], wins, free))
        return {"plan": [(2, 40), (0, 120), (1, 30)], "frog": 1}
    ai.plan_day = plan_day
    plan = await focus.make_plan(42, DAY)
    assert asked[0][2] == ["09:00–09:50", "11:10–14:50", "18:00–21:30"] and asked[0][3] == 50 + 220 + 210
    got = [(b["start"], b["end"], b["title"], b["frog"], b["technique"]) for b in plan["blocks"]]
    assert got == [("09:00", "09:30", "ИП: фундамент", True, "frog"), ("11:10", "11:50", "Сайт Соне", False, "pomodoro"),
                   ("12:00", "14:00", "Отправить дз по фото", False, "5217")], got  # fmt: skip
    # большая задача не режется маленьким окном, а лягушка всё равно первая: остальное — только после неё
    big = focus.place([({"id": "x", "title": "Большая"}, 120), ({"id": "y", "title": "Мелкая"}, 30)], [(540, 590), (670, 890)], frog_id="x")
    assert [(b["start"], b["title"]) for b in big] == [("11:10", "Большая"), ("13:20", "Мелкая")], big
    assert "🐸" in focus.plan_text(plan, DAY, DAY) and plan["source"] == "ИИ"

    # блоки — в дне виджета (закрытая задача пропадает)
    day = await widget.day_items(42, DAY)
    assert [x["title"] for x in day if x["kind"] == "focus"] == ["ИП: фундамент", "Сайт Соне", "Отправить дз по фото"]
    assert next(x for x in day if x["kind"] == "focus")["icon"] == "frog"

    # 4. ИИ упал — по важности по 50 минут, лягушка — горящая
    async def broken(*a, **k):
        raise RuntimeError("нет ИИ")
    ai.plan_day = broken
    plan = await focus.make_plan(42, DAY)
    assert plan["source"] == "по важности" and plan["blocks"][0]["title"] == "Отправить дз по фото" and plan["blocks"][0]["frog"]
    assert sum(b["minutes"] for b in plan["blocks"]) <= 480 * focus.FILL + 50

    # 5. Айви Ли и 1-3-5 задают выбор; матрица: «не важно и не срочно» — не в день
    values[f"focus:ivy:42"] = json.dumps({"date": DAY.isoformat(), "ids": ["a" * 32, "e" * 32]})
    plan = await focus.make_plan(42, DAY)
    assert plan["source"] == "Айви Ли" and [b["title"] for b in plan["blocks"]] == ["Сайт Соне", "Отправить дз по фото"]
    values[f"focus:135:42"] = json.dumps({"date": DAY.isoformat(), "big": ["c" * 32], "mid": ["a" * 32], "small": ["e" * 32]})
    plan = await focus.make_plan(42, DAY)
    assert plan["source"] == "1-3-5" and sorted(b["minutes"] for b in plan["blocks"]) == [30, 45, 90], plan
    assert any(b["title"].startswith("5 мелких") for b in plan["blocks"])
    del values[f"focus:ivy:42"], values[f"focus:135:42"]
    values[f"focus:matrix:42"] = json.dumps({"e" * 32: 4, "a" * 32: 1})
    ai.plan_day = plan_day
    asked.clear()
    await focus.make_plan(42, DAY)
    assert asked[0][1] == ["Сайт Соне", "ИП: фундамент"], "Q4 убрана, Q1 — первой"
    del values[f"focus:matrix:42"]

    # 6. подпись Telegram мини-приложения
    def signed(user_id, token=c.TELEGRAM_TOKEN, age=0):
        pairs = {"auth_date": str(int(time.time()) - age), "user": json.dumps({"id": user_id})}
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        return urlencode({**pairs, "hash": hmac.new(key, check.encode(), hashlib.sha256).hexdigest()})
    assert focus.check_init_data(signed(42)) == 42 and focus.check_init_data(signed(42, "2:X")) is None
    assert focus.check_init_data(signed(42, age=30 * 86400)) is None and focus.check_init_data("user=1") is None

    # 7. страница и API
    server = web.Application()
    server.add_routes(focus.routes(app.bot) + widget.routes(app.bot))
    client = TestClient(TestServer(server))
    await client.start_server()
    token = await widget.secret()
    try:
        r = await client.get("/focus")
        page = await r.text()
        assert r.status == 200 and "Помодоро" in page and "/focus/api/" in page and token not in page
        assert (await client.get("/focus/api/data")).status == 403
        assert (await client.get("/focus/api/data", headers={"X-Auth": "k wrong"})).status == 403
        assert (await client.get("/focus/api/data", headers={"X-Auth": "tg " + signed(77)})).status == 403, "чужой человек"
        r = await client.get("/focus/api/data", headers={"X-Auth": "tg " + signed(42)})
        d = await r.json()
        assert r.status == 200 and [t["title"] for t in d["tasks"]][0] == "Отправить дз по фото" and d["music"] == {"ready": False, "connected": False, "playlist": False}
        K = {"X-Auth": "k " + token}
        j = await (await client.post("/focus/api/log", headers=K, data=json.dumps({"task": "a" * 32, "tech": "flow", "minutes": 40}))).json()
        await client.post("/focus/api/log", headers=K, data=json.dumps({"task": "a" * 32, "tech": "flow", "minutes": 60}))
        d = await (await client.get("/focus/api/data", headers=K)).json()
        assert j["stats"]["today_rounds"] >= 1 and d["stats"]["flow_avg"] == 50
        await client.post("/focus/api/frog", headers=K, data=json.dumps({"id": "a" * 32}))
        await client.post("/focus/api/matrix", headers=K, data=json.dumps({"map": {"a" * 32: 1, "e" * 32: "12", "x!": 2}}))
        assert json.loads(values["focus:matrix:42"]) == {"a" * 32: 1}
        r = await client.post("/focus/api/ivy", headers=K, data=json.dumps({"ids": ["a" * 32] * 9, "tomorrow": True}))
        assert len(json.loads(values["focus:ivy:42"])["ids"]) == 6 and (await r.json())["date"] > d["today"]

        async def eisenhower(today, tasks):
            return {0: 1, 1: 4, 2: 2}
        ai.eisenhower = eisenhower
        m = (await (await client.post("/focus/api/matrix_ai", headers=K, data="{}")).json())["map"]
        assert m == {"e" * 32: 1, "c" * 32: 4, "a" * 32: 2}
        r = await client.post("/focus/api/music", headers=K, data=json.dumps({"action": "play"}))
        assert r.status == 400 and "/spotify" in (await r.json())["error"]
        # день виджета знает адрес страницы фокуса (секрет — в #хвосте)
        w = await (await client.get(f"/w/{token}/day?d={DAY.isoformat()}")).json()
        assert w["focus"].endswith(f"/focus#k={token}")

        # 8. Spotify: без ключей — инструкция; со ссылкой — одноразовая, вход и обмен кода
        await app.process_update(h.text("/spotify"))
        assert "SPOTIFY_CLIENT_ID" in h.texts(chat=42)[-1] and "/spotify/callback" in h.texts(chat=42)[-1]
        c.env = (lambda real: lambda name, default=None: {"SPOTIFY_CLIENT_ID": "cid", "SPOTIFY_CLIENT_SECRET": "cs"}.get(name) or real(name, default))(c.env)
        await app.process_update(h.text("/spotify"))
        link = next(d for e, d in reversed(h.sent) if e == "sendMessage")["reply_markup"].inline_keyboard[0][0].url
        nonce = link.split("n=")[1]
        r = await client.get(f"/spotify/login?n={nonce}", allow_redirects=False)
        assert r.status == 302 and "accounts.spotify.com/authorize" in r.headers["Location"] and "client_id=cid" in r.headers["Location"]
        state = r.headers["Location"].split("state=")[1].split("&")[0]
        assert (await client.get("/spotify/login?n=bad", allow_redirects=False)).status == 403
        calls = []

        async def http(method, url, **kw):
            calls.append((method, url, kw.get("json")))
            if url.endswith("/api/token"):
                return 200, {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}
            if url.endswith("/me/player") and method == "GET":
                return 200, {"context": {"uri": "spotify:playlist:OTHER"}}
            if "/me/player/play" in url and "device_id" not in url:
                return 404, {}
            if url.endswith("/me/player/devices"):
                return 200, {"devices": [{"id": "mac"}]}
            return 204, {}
        focus._http = http
        assert (await client.get(f"/spotify/callback?state=wrong&code=x")).status == 403
        r = await client.get(f"/spotify/callback?state={state}&code=CODE")
        assert r.status == 200 and values["spotify:refresh"] == "RT" and "Spotify подключён" in h.texts(chat=42)[-1]
        await app.process_update(h.text("/playlist https://open.spotify.com/playlist/37i9dQZF1DX8NTLI2TtZa6?si=abc"))
        assert values["spotify:playlist"] == "spotify:playlist:37i9dQZF1DX8NTLI2TtZa6"
        r = await client.post("/focus/api/music", headers=K, data=json.dumps({"action": "play"}))
        assert (await r.json())["state"] == "играет", await r.text()
        assert ("PUT", "https://api.spotify.com/v1/me/player/play?device_id=mac", {"context_uri": "spotify:playlist:37i9dQZF1DX8NTLI2TtZa6"}) in calls
        await client.post("/focus/api/music", headers=K, data=json.dumps({"action": "pause"}))
        assert calls[-1][:2] == ("PUT", "https://api.spotify.com/v1/me/player/pause")
    finally:
        await client.close()

    # 9. Telegram: /focus — кнопки мини-приложения; /autoplan; время; «🔄 Переставить»; утренняя задача
    await app.process_update(h.text("/focus"))
    kb = next(d for e, d in reversed(h.sent) if e == "sendMessage")["reply_markup"].inline_keyboard
    assert kb[0][0].web_app.url.endswith("/focus#tab=timer")
    await app.process_update(h.text("/focus", user=h.person(77, "Аня")))
    ai.plan_day = plan_day

    # 10. план на период: spread — со сроком раньше, большая растягивается, к сроку не влезла — ⚠️, «позже» — в конце
    todo = [{"id": "big", "title": "Большая", "due": ""}, {"id": "dz", "title": "ДЗ", "due": "2030-01-02"},
            {"id": "lat", "title": "Потом", "due": ""}]  # fmt: skip
    sp = focus.spread(todo, {"big": 300, "dz": 60, "lat": 100}, {"2030-01-01": 150, "2030-01-02": 150, "2030-01-03": 150}, {"lat"}, "2030-01-03")
    assert [(e["task"], e["minutes"]) for e in sp["days"]["2030-01-01"]] == [("dz", 60), ("big", 90)], sp
    assert [(e["task"], e["minutes"]) for e in sp["days"]["2030-01-02"]] == [("big", 150)]
    assert [(e["task"], e["minutes"]) for e in sp["days"]["2030-01-03"]] == [("big", 60), ("lat", 90)] and sp["over"] == [{"task": "lat", "title": "Потом", "minutes": 10}]
    tight = focus.spread([{"id": "dz", "title": "ДЗ", "due": "2030-01-01"}], {"dz": 200}, {"2030-01-01": 100, "2030-01-02": 150}, set(), "2030-01-02")
    assert tight["late"] == [{"task": "dz", "title": "ДЗ", "due": "2030-01-01"}] and tight["days"]["2030-01-02"][0]["minutes"] == 100
    overdue = focus.spread([{"id": "dz", "title": "ДЗ", "due": "2029-12-30"}], {"dz": 60}, {"2030-01-01": 100}, set(), "2030-01-01")
    assert overdue["late"] == [] and overdue["days"]["2030-01-01"][0]["task"] == "dz", "просроченное — первым, но не «не успеваю»"

    async def estimate(items):
        return {k: 90 for k in range(len(items))}
    ai.estimate = estimate
    whens = []

    async def set_when(pid, when):
        whens.append((pid, when))
        for n in notes:
            if n["id"] == pid:
                n["when"] = when
    notion.set_when = set_when

    await app.process_update(h.text("/autoplan"))
    assert "На какой период" in h.texts(chat=42)[-1]
    await app.process_update(h.callback("ap:p:1:3"))
    draft_msg = [d for e, d in h.sent if e == "editMessageText"][-1]
    assert "Как я хочу расставить" in draft_msg["text"] and "ap:ok" in str(draft_msg["reply_markup"]), draft_msg["text"]
    draft = json.loads(values["autoplan_draft:42"])
    assert len(draft["days"]) == 3 and draft["start"] == DAY.isoformat() and set(draft["est"].values()) == {90}
    first = draft["days"][DAY.isoformat()]
    assert first and first[0]["title"] == "Отправить дз по фото", "просроченное — первым"

    # ✏️ поправить: «можно позже», срок завтра (в Notion), своя оценка времени, свой срок словами
    await app.process_update(h.callback("ap:ed"))
    n = draft["order"].index("a" * 32)
    await app.process_update(h.callback(f"ap:t:{n}"))
    assert "Сайт Соне" in [d for e, d in h.sent if e == "editMessageText"][-1]["text"]
    await app.process_update(h.callback(f"ap:s:{n}:l"))
    draft = json.loads(values["autoplan_draft:42"])
    assert "a" * 32 in draft["later"] and draft["order"][-1] == "a" * 32 or "a" * 32 in draft["later"]
    await app.process_update(h.callback(f"ap:m:{draft['order'].index('a' * 32)}:30"))
    draft = json.loads(values["autoplan_draft:42"])
    assert draft["est"]["a" * 32] == 30
    k = draft["order"].index("c" * 32)
    await app.process_update(h.callback(f"ap:s:{k}:1"))
    assert whens[-1][0] == "c" * 32 and whens[-1][1] > DAY.isoformat()[:8]
    await app.process_update(h.callback(f"ap:s:{k}:d"))
    prompt = h.texts(chat=42)[-1]
    assert prompt.startswith(main.AP_DUE_PROMPT) and f"№{k}" in prompt
    await app.process_update(h.text("15.01", reply_to={"message_id": 1, "date": 0, "chat": h.CHAT, "from": h.BOT_USER, "text": prompt}))
    assert whens[-1][0] == "c" * 32 and whens[-1][1].endswith("-01-15"), whens[-1]

    # ✅ нормально — по времени на каждый день; утром этот день берёт задачи из одобренного плана
    await app.process_update(h.callback("ap:ok"))
    done_text = [d for e, d in h.sent if e == "editMessageText"][-1]["text"]
    assert "Расставила по времени" in done_text, done_text
    assert json.loads(values["autoplan_draft:42"])["approved"]
    day_plan = json.loads(values[f"autoplan:42:{DAY.isoformat()}"])
    assert day_plan["source"] == "твой план на период" and day_plan["blocks"], day_plan
    # «до даты» словами
    await app.process_update(h.callback("ap:until"))
    prompt = h.texts(chat=42)[-1]
    assert prompt.startswith(main.AP_UNTIL_PROMPT)
    await app.process_update(h.text("до " + (DAY + timedelta(days=2)).strftime("%d.%m"), reply_to={"message_id": 1, "date": 0, "chat": h.CHAT, "from": h.BOT_USER, "text": prompt}))
    draft = json.loads(values["autoplan_draft:42"])
    assert draft["end"] == (DAY + timedelta(days=2)).isoformat() and not draft["approved"], draft["end"]
    await app.process_update(h.text("/autoplan завтра"))
    assert "Как я хочу расставить" in h.texts(chat=42)[-1], h.texts(chat=42)[-1]
    await app.process_update(h.text("/autoplan 8:15"))
    assert (await scheduler.get_settings(42))["autoplan"] == "08:15"
    await app.process_update(h.callback(f"ap:redo:{DAY.isoformat()}"))
    edited = [d["text"] for e, d in h.sent[-3:] if e == "editMessageText"]
    assert edited and "Вставила" in edited[-1] and "🔄" in edited[-1], edited

    # Telegram отвечает «not modified» (дважды за минуту) — не ошибка для владелицы
    from telegram.error import BadRequest
    real = h._fake_post

    async def not_modified(self, endpoint, data=None, *a, **k):
        if endpoint == "editMessageText":
            raise BadRequest("Message is not modified: specified new message content and reply markup are exactly the same")
        return await real(self, endpoint, data, *a, **k)
    from telegram.ext import ExtBot
    ExtBot._do_post = not_modified
    await app.process_update(h.callback(f"ap:redo:{DAY.isoformat()}"))
    ExtBot._do_post = real
    assert not any("Что-то пошло не так" in t for t in h.texts(chat=42)[-2:]), h.texts(chat=42)[-2:]
    await app.process_update(h.text("/autoplan выкл"))
    assert (await scheduler.get_settings(42))["autoplan"] == ""
    job = next(j for j in scheduler.JOBS if j.name == "autoplan")
    tz = scheduler.parse_tz("Europe/Moscow")
    assert job.due(datetime(2026, 12, 7, 8, 0, tzinfo=tz), {"autoplan": "07:30"}) == "2026-12-07"
    assert job.due(datetime(2026, 12, 7, 7, 0, tzinfo=tz), {"autoplan": "07:30"}) is None
    assert job.due(datetime(2026, 12, 7, 19, 0, tzinfo=tz), {"autoplan": "07:30"}) is None, "вечером после деплоя — не присылать" and job.due(datetime(2026, 12, 7, 9, 0, tzinfo=tz), {"autoplan": ""}) is None
    print("focus OK")


asyncio.run(run())
