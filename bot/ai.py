import asyncio
import base64
import difflib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from huggingface_hub import AsyncInferenceClient

from . import config as c

PROMPT = """Ты личный ассистент, который разбирает хаотичные заметки (текст, расшифровку голосового или фото страницы блокнота).
Ничего не выдумывай. Пиши на языке оригинала.

Сейчас у пользователя {now}.

Ответь строго в таком формате, с этими заголовками и без пояснений:

===НАЗВАНИЕ===
короткое название, до 8 слов
===ТЕГИ===
1-3 тега строчными буквами через запятую, например: идея, задача, дизайн
===ТИП===
какой это тип записи, ровно одно название из списка: {types}
===КОГДА===
если в заметке назван срок, дедлайн, время встречи или то, о чём надо напомнить, — дата в формате ГГГГ-ММ-ДД ЧЧ:ММ \
(или ГГГГ-ММ-ДД, если время не названо), считая от текущего момента; если срока нет — слово нет
===СУТЬ===
главная тема и ключевые мысли в Markdown: 2-6 пунктов списком "- ", задачи как "- [ ] ", при необходимости заголовки "## "
===ДЕТАЛИ===
{details}"""

DETAILS_PHOTO = """ВСЁ, что есть на фото, максимально полно и дословно, в Markdown. Ничего не сокращай и не обобщай:
каждая строка и пункт, все числа, даты, имена, цены, ссылки, пометки на полях, зачёркнутое, стрелки и связи между блоками.
Сохраняй порядок и структуру страницы. Рисунки, схемы, скетчи и цвета опиши словами: что изображено, где на странице, что подписано.
Неразборчивое слово помечай как [неразборчиво]."""

DETAILS_TEXT = "оставь пустым"

SECTIONS = ("НАЗВАНИЕ", "ТЕГИ", "ТИП", "КОГДА", "СУТЬ", "ДЕТАЛИ")
WEEKDAY_NAMES = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def _now_text(now: datetime) -> str:
    return f"{now.strftime('%Y-%m-%d %H:%M')}, {WEEKDAY_NAMES[now.weekday()]}"


def _when_from(value: str, now: datetime) -> str | None:
    """«2026-10-07 15:00» или «2026-10-07» от модели → ISO с часовым поясом человека. Явную чушь отбрасываем."""
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):(\d{2}))?", value or "")
    if not m:
        return None
    try:
        day = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if m.group(4):
            at = datetime.combine(day, time(int(m.group(4)), int(m.group(5))), now.tzinfo)
            return at.isoformat() if timedelta(days=-1) < at - now < timedelta(days=5 * 366) else None
    except ValueError:
        return None
    return day.isoformat() if timedelta(days=-1) <= day - now.date() < timedelta(days=5 * 366) else None


@dataclass
class Idea:
    title: str
    summary: str
    details: str = ""
    tags: list[str] = field(default_factory=list)
    type_guess: str | None = None  # предложение ИИ; сам тип выбирает человек в разборе
    when: str | None = None  # срок, если он есть в заметке (ISO)


# Дольше ждать ответа модели нет смысла: лучше честно сказать об ошибке, чем висеть
AI_TIMEOUT = 120


def _client() -> AsyncInferenceClient:
    return AsyncInferenceClient(api_key=c.HF_TOKEN, timeout=AI_TIMEOUT)


async def transcribe(audio: bytes) -> str:
    result = await _client().automatic_speech_recognition(audio, model=c.ASR_MODEL)
    return result.text.strip()


def _parse(raw: str, fallback: str) -> Idea:
    parts = dict.fromkeys(SECTIONS, "")
    names = "|".join(SECTIONS)
    for m in re.finditer(rf"===\s*({names})\s*===(.*?)(?====\s*(?:{names})\s*===|\Z)", raw, re.S):
        parts[m.group(1)] = m.group(2).strip()
    if not parts["СУТЬ"] and not parts["ДЕТАЛИ"]:
        # Модель ответила не по формату: ничего не теряем, всё уходит в детали
        parts["ДЕТАЛИ"] = raw.strip() or fallback
    summary = parts["СУТЬ"]
    first_line = (summary or parts["ДЕТАЛИ"] or fallback or "Заметка").splitlines()[0]
    title = parts["НАЗВАНИЕ"].splitlines()[0].strip(" *#\"«»") if parts["НАЗВАНИЕ"] else first_line.lstrip("#-[] ")[:60]
    tags = [t.strip(" #.").lower()[:30] for t in parts["ТЕГИ"].split(",") if t.strip(" #.")][:3]
    return Idea(
        title=title or "Заметка",
        summary=summary,
        details=parts["ДЕТАЛИ"],
        tags=tags,
        type_guess=parts["ТИП"].splitlines()[0].strip(" *\"«»") if parts["ТИП"] else None,
        when=parts["КОГДА"].strip(),
    )


async def structure(
    text: str = "", images: list[bytes] | None = None, types: list[str] | None = None, now: datetime | None = None
) -> Idea:
    """images: одно фото или альбом, страницы по порядку. types — список типов, из которых ИИ предлагает один;
    now — текущее время человека (с его часовым поясом), от него считается срок."""
    images = images or []
    now = now or datetime.now(timezone.utc)
    content: list[dict] = []
    for image in images:
        b64 = base64.b64encode(image).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    if images:
        about = "Заметка на фото." if len(images) == 1 else f"Заметка на {len(images)} фото, это страницы по порядку. В деталях раздели их заголовками «## Фото 1», «## Фото 2» и т.д."
        note = f"{about}\nПодпись: {text}" if text else about
    else:
        note = f"Заметка:\n{text}"
    prompt = PROMPT.format(
        details=DETAILS_PHOTO if images else DETAILS_TEXT, now=_now_text(now), types=", ".join(types or []) or "—"
    )
    # Инструкцию кладём в сообщение пользователя: не все модели принимают роль system
    content.append({"type": "text", "text": f"{prompt}\n\n{note}"})

    response = await _client().chat_completion(
        model=c.VISION_MODEL,
        messages=[{"role": "user", "content": content}],
        max_tokens=6000,
        temperature=0.2,
    )
    idea = _parse(response.choices[0].message.content or "", fallback=text)
    idea.when = _when_from(idea.when or "", now)
    # Предложенный тип засчитываем, только если он из списка (сверяем без эмодзи и регистра)
    plain = lambda t: re.sub(r"[^\w\s]", "", t).strip().lower()  # noqa: E731
    idea.type_guess = next((t for t in types or [] if idea.type_guess and plain(t) == plain(idea.type_guess)), None)
    if not images:
        # Для текста и голоса оригинал у нас уже есть: кладём его в детали целиком, а не пересказ модели
        idea.details = text
    return idea


ASK_PROMPT = """Ты личный ассистент. Ниже заметка пользователя{photos}. Выполни его запрос, опираясь только на заметку.
Отвечай на языке запроса, по делу. Списки — через "- ", задачи — "- [ ] ", таблицы — в Markdown.
Если в заметке не хватает данных для ответа, так и скажи, ничего не выдумывай.

=== ЗАМЕТКА ===
{note}
=== КОНЕЦ ЗАМЕТКИ ==="""

# Сколько текста заметки отдаём модели за раз (большие объёмы — часть 2г)
ASK_MAX_CHARS = 30000


async def ask(note: str, question: str, images: list[bytes] | None = None, history: str = "") -> str:
    images = images or []
    content: list[dict] = []
    for image in images:
        b64 = base64.b64encode(image).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    photos = " и оригиналы фото: сверяй с ними цифры и детали" if images else ""
    text = ASK_PROMPT.format(photos=photos, note=note[:ASK_MAX_CHARS])
    if history:
        text += f"\n\nПредыдущий ответ, который пользователь уточняет:\n{history[:6000]}"
    content.append({"type": "text", "text": f"{text}\n\nЗапрос: {question}"})
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": content}], max_tokens=3000, temperature=0.3
    )
    return (response.choices[0].message.content or "").strip() or "🤷 Модель вернула пустой ответ."


# ---------- ✨ раскрытие заметки под её тип: вопрос за вопросом ----------

# Для каждого типа: цель, стороны, которые нужно раскрыть вопросами, и структура итогового описания.
# Тип узнаётся по ключевому слову в названии, поэтому эмодзи и мелкие правки названий в Notion не мешают.
GUIDES = {
    "идея": (
        "превратить сырую мысль в идею, которую можно оценить и начать делать",
        "в чём суть; какую проблему решает или зачем это мне; для кого; как это может выглядеть; "
        "что нужно для реализации; что может помешать; какой первый маленький шаг",
        "## Суть\n## Зачем и для кого\n## Как это может выглядеть\n## Что нужно\n## Риски и сомнения\n## Первый шаг",
    ),
    "задач": (
        "превратить задачу в понятный план действий",
        "что именно должно получиться (результат); из каких шагов состоит; когда срок и насколько срочно; "
        "что нужно и от кого зависит; как понять, что готово",
        "## Результат\n## Шаги (чек-лист - [ ])\n## Срок и приоритет\n## Что нужно, от кого зависит\n## Критерий готовности",
    ),
    "быстр": (
        "сохранить факт так, чтобы его легко найти и понять через полгода",
        "что это за факт точно; откуда он; в какой ситуации пригодится",
        "## Факт\n## Откуда\n## Когда пригодится",
    ),
    "напомин": (
        "сделать напоминание, которое невозможно понять неправильно",
        "о чём именно напомнить; когда (дата, время); где; кому или с кем; что подготовить или взять с собой",
        "## О чём\n## Когда\n## Где и с кем\n## Что подготовить",
    ),
    "референс": (
        "разобрать референс как ретушёр и колорист: как повторить эту картинку на своём материале по этапам — "
        "RAW в Capture One или Camera Raw, ретушь и цвет в Photoshop, сторонние текстуры, при необходимости вёрстка в Figma",
        "что именно хочется повторить (весь look, цвет, кожа, свет, плёнка, текстуры); на чём будет применено "
        "(свой исходник: какой свет и камера, RAW или JPEG); где обрабатывать RAW — Capture One или Camera Raw; "
        "насколько глубокая ретушь нужна (лёгкая чистка или бьюти); нужны ли текстуры (зерно, пыль, царапины, засветы); "
        "нужна ли потом вёрстка в Figma (обложка, карусель, макет)",
        "## Что берём с референса\n"
        "## Свет и съёмка (как, вероятно, снято: источник, направление, жёсткость, температура)\n"
        "## Палитра (HEX)\n"
        "## 1. RAW: Capture One / Camera Raw (баланс белого, экспозиция, контраст, кривые, HSL по цветам, "
        "цветовой баланс теней / средних / светов — ориентировочные значения)\n"
        "## 2. Photoshop: ретушь (чистка, частотное разложение, dodge & burn, пластика — что и насколько)\n"
        "## 3. Photoshop: цвет и тонирование (корректирующие слои: Curves, Selective Color, Color Balance, "
        "Gradient Map, Color Lookup — настройки, режимы наложения, непрозрачность)\n"
        "## 4. Текстуры и плёнка (зерно, пыль, царапины, засветы: какую текстуру искать, режим наложения, %)\n"
        "## 5. Figma (только если нужна вёрстка: формат, сетка, типографика)\n"
        "## Чек-лист повтора (- [ ] по шагам)\n"
        "## Чего не берём",
    ),
    "обсуд": (
        "подготовить тему к обсуждению так, чтобы разговор закончился решением",
        "какой именно вопрос нужно решить; почему он важен сейчас; что уже известно и что пробовали; какие есть "
        "варианты и их плюсы и минусы; с кем обсудить; к какому сроку нужно решение; что считается итогом разговора",
        "## Вопрос\n## Почему сейчас\n## Что уже известно\n## Варианты (плюсы и минусы)\n## С кем и когда\n## Нужный итог",
    ),
    "событ": (
        "собрать всё о событии, чтобы ничего не забыть",
        "что за событие; когда и где; кто участвует; зачем мне туда; что подготовить заранее; что после",
        "## Что\n## Когда и где\n## Кто\n## Зачем\n## Подготовка (чек-лист - [ ])\n## После",
    ),
}
GUIDE_DEFAULT = (
    "раскрыть заметку подробнее",
    "в чём суть; зачем это; какие детали важны; какой следующий шаг",
    "## Суть\n## Зачем\n## Детали\n## Следующий шаг",
)
MAX_QUESTIONS = 7
# Дополнительные правила для типа (ключ — как в GUIDES)
EXTRA_RULES = {
    "референс": (
        "\nДля референса нужно делать профессиональные выводы по самому изображению: свет, цвет, обработка, ретушь — "
        "это экспертная оценка, а не выдумка. Примерные значения ползунков и настроек помечай «≈» как ориентир. "
        "Не описывай картинку художественно — только то, что помогает повторить её в Capture One / Camera Raw, Photoshop "
        "и текстурах. Раздел про Figma — только если пользователь сказал, что нужна вёрстка."
    ),
}

NEXT_QUESTION_PROMPT = """Ты помогаешь раскрыть заметку пользователя типа «{type}», задавая вопросы по одному.
Цель: {goal}.
Что нужно раскрыть для этого типа: {aspects}.

Проект: {project}.{project_notes}

=== ЗАМЕТКА{photos} ===
{note}
=== КОНЕЦ ЗАМЕТКИ ===

Уже заданные вопросы и ответы:
{qa}

Задай ОДИН следующий вопрос — о самой важной стороне из списка, которая ещё не раскрыта ни заметкой, ни ответами.
Вопрос короткий и конкретный, привязанный к содержанию заметки, на языке заметки; можно предложить варианты ответа в скобках.
Не повторяй уже заданное и не спрашивай то, что есть в заметке.
Если всё важное уже раскрыто, ответь одним словом: ГОТОВО{extra_rules}"""

COMPOSE_PROMPT = """Собери подробное описание заметки типа «{type}».
Цель: {goal}.
Проект: {project}.{project_notes}

Структура:
{template}

=== ЗАМЕТКА{photos} ===
{note}
=== КОНЕЦ ЗАМЕТКИ ===

Ответы пользователя на вопросы:
{qa}{draft}

Правила: опирайся только на заметку{photos_rule} и ответы, ничего не выдумывай. Раздел, для которого нет данных, пропусти.
Пиши на языке заметки, Markdown: заголовки ##, списки -, задачи - [ ]. Без вступлений и пояснений, только описание.{extra_rules}"""


def guide(type_name: str) -> tuple[str, str, str]:
    name = type_name.lower()
    return next((g for key, g in GUIDES.items() if key in name), GUIDE_DEFAULT)


def _qa_text(qa: list[tuple[str, str]]) -> str:
    return "\n".join(f"— {q}\n  Ответ: {a}" for q, a in qa) or "(пока ничего)"


def _with_images(images: list[bytes], text: str) -> list[dict]:
    content = [
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(i).decode()}"}} for i in images
    ]
    return content + [{"type": "text", "text": text}]


def _common(type_name: str, note: str, project: str | None, titles: list[str], images: list[bytes]) -> dict:
    goal, aspects, template = guide(type_name)
    name = type_name.lower()
    return {
        "extra_rules": next((r for key, r in EXTRA_RULES.items() if key in name), ""),
        "type": type_name,
        "goal": goal,
        "aspects": aspects,
        "template": template,
        "project": project or "не указан",
        "project_notes": ("\nДругие заметки проекта: " + "; ".join(titles[:15])) if titles else "",
        "photos": " (и оригиналы фото выше)" if images else "",
        "photos_rule": ", оригиналы фото" if images else "",
        "note": note[:ASK_MAX_CHARS],
    }


async def next_question(
    type_name: str, note: str, project: str | None, titles: list[str], images: list[bytes], qa: list[tuple[str, str]]
) -> str | None:
    """Следующий вопрос или None, если всё раскрыто."""
    if len(qa) >= MAX_QUESTIONS:
        return None
    text = NEXT_QUESTION_PROMPT.format(**_common(type_name, note, project, titles, images), qa=_qa_text(qa))
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": _with_images(images, text)}], max_tokens=300, temperature=0.4
    )
    answer = (response.choices[0].message.content or "").strip().strip('"«»')
    if not answer or answer.upper().startswith("ГОТОВО"):
        return None
    return answer.splitlines()[0].strip() if len(answer) > 400 else answer


async def compose(
    type_name: str,
    note: str,
    project: str | None,
    titles: list[str],
    images: list[bytes],
    qa: list[tuple[str, str]],
    draft: str = "",
) -> str:
    extra = f"\n\nПредыдущий вариант описания (обнови его с учётом ответов):\n{draft[:8000]}" if draft else ""
    if images and "референс" in type_name.lower():
        from . import studio  # здесь: studio через banners импортирует ai

        try:
            colors = studio.palette(images[0])
            extra += "\n\nПалитра фото, посчитанная по пикселям (HEX и доля площади): " + ", ".join(
                f"{h} ({share:.0%})" for h, share in colors
            )
        except Exception:
            pass
    text = COMPOSE_PROMPT.format(**_common(type_name, note, project, titles, images), qa=_qa_text(qa), draft=extra)
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": _with_images(images, text)}], max_tokens=2500, temperature=0.3
    )
    return (response.choices[0].message.content or "").strip() or "🤷 Модель вернула пустое описание."


# ---------- 🔎 вопрос по многим заметкам ----------

NOTES_PROMPT = """Ты личный ассистент. Ниже заметки пользователя ({scope}), у каждой название, дата и тип.
Ответь на вопрос, опираясь только на эти заметки. Называй заметки, на которые опираешься, в «кавычках».
Пиши на языке вопроса, по делу: списки через "- ", таблицы в Markdown. Если ответа в заметках нет, так и скажи.

{notes}{history}

Вопрос: {question}"""

EXTRACT_PROMPT = """Ниже часть заметок пользователя. Выпиши из них всё, что относится к вопросу «{question}»:
факты, решения, даты, цифры, с названием заметки в «кавычках». Только то, что есть в заметках. Если ничего нет, ответь одним словом: нет.

{notes}"""

# Сколько текста заметок отдаём модели за один запрос
NOTES_CHUNK_CHARS = 25000
NOTES_MAX_CHUNKS = 8


async def _complete(text: str, max_tokens: int) -> str:
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": text}], max_tokens=max_tokens, temperature=0.3
    )
    return (response.choices[0].message.content or "").strip()


def pack(notes: list[str], limit: int = NOTES_CHUNK_CHARS) -> list[str]:
    """Складывает заметки в куски не длиннее limit; слишком длинная заметка обрезается."""
    chunks, current = [], ""
    for note in notes:
        note = note[:limit]
        if current and len(current) + len(note) + 2 > limit:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{note}" if current else note
    return chunks + [current] if current else chunks


async def ask_notes(question: str, notes: list[str], scope: str, history: str = "") -> tuple[str, bool]:
    """Ответ по многим заметкам. Если не влезают в один запрос: из каждой части выбираем относящееся
    к вопросу, потом отвечаем по выжимке. Второе значение — пришлось ли обрезать заметки."""
    chunks = pack(notes)
    truncated = len(chunks) > NOTES_MAX_CHUNKS
    chunks = chunks[:NOTES_MAX_CHUNKS]
    hist = f"\n\nПредыдущий ответ, который пользователь уточняет:\n{history[:6000]}" if history else ""
    if len(chunks) > 1:
        parts = await asyncio.gather(*(_complete(EXTRACT_PROMPT.format(question=question, notes=ch), 1500) for ch in chunks))
        relevant = [p for p in parts if p and p.strip(" .").lower() != "нет"]
        context = "\n\n".join(relevant) or "В заметках ничего не нашлось по этому вопросу."
        scope += ", выжимка по частям"
    else:
        context = chunks[0] if chunks else "Заметок нет."
    answer = await _complete(NOTES_PROMPT.format(scope=scope, notes=context, history=hist, question=question), 3000)
    return answer or "🤷 Модель вернула пустой ответ.", truncated


SUMMARY_QUESTION = """Сделай сводку командного проекта{about} по этим заметкам участников (у каждой в скобках автор).
Структура: 1) что нового и главное — 3–6 пунктов; 2) решения и договорённости; 3) открытые вопросы и что обсудить;
4) кто что делает — по авторам. Коротко, без воды, только то, что есть в заметках."""


async def project_summary(notes: list[str], project: str, about: str = "") -> tuple[str, bool]:
    """Сводка командного проекта: тот же разбор по частям, что и вопрос по заметкам."""
    question = SUMMARY_QUESTION.format(about=f" ({about})" if about else "")
    return await ask_notes(question, notes, f"проект «{project}»")


WHEN_PROMPT = """Сейчас у пользователя {now}. Он написал срок: «{text}».
Переведи в дату. Ответь одной строкой: ГГГГ-ММ-ДД ЧЧ:ММ, или ГГГГ-ММ-ДД, если время не названо, или слово нет, если это не срок."""


async def parse_when(text: str, now: datetime) -> str | None:
    """Срок словами, который не разобрал простой разборщик (whenparse), — через ИИ."""
    response = await _client().chat_completion(
        model=c.VISION_MODEL,
        messages=[{"role": "user", "content": WHEN_PROMPT.format(now=_now_text(now), text=text[:200])}],
        max_tokens=30,
        temperature=0,
    )
    return _when_from(response.choices[0].message.content or "", now)


# ---------- 🗓 расписание словами ----------

SCHEDULE_PROMPT = """Сейчас у пользователя {now}. Его текущее базовое расписание (регулярные блоки):
{base}

Пользователь пишет: «{text}»

{task}

Ответь строго одним JSON-объектом без пояснений:
{{"replace_base": false,
 "base_add": [{{"title": "Работа", "days": ["пн","ср","пт"], "start": "10:00", "end": "14:00"}}],
 "base_remove": ["название регулярного блока"],
 "add": [{{"title": "Стоматолог", "date": "ГГГГ-ММ-ДД", "start": "14:00", "end": "15:00"}}],
 "cancel": [{{"title": "название регулярного блока", "date": "ГГГГ-ММ-ДД"}}]}}
Пустые списки — если таких изменений нет. Время в формате ЧЧ:ММ; если конец не назван, оставь "end" пустым.
Дни недели: пн, вт, ср, чт, пт, сб, вс. Даты считай от текущего момента («в эту среду», «завтра»)."""

ROUTINE_TASK = """Это описание базового распорядка, который повторяется каждую неделю. Разложи его в base_add и поставь
"replace_base": true. Остальные списки пустые."""
CHANGE_TASK = """Это изменение расписания: разовое событие (add), отмена регулярного блока в конкретный день (cancel),
или изменение базового распорядка (base_add / base_remove; чтобы поменять время блока — удали старый и добавь новый).
"replace_base" — false."""


def _json_object(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.S)
    try:
        data = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        data = {}
    return data if isinstance(data, dict) else {}


async def parse_schedule(text: str, base: str, now: datetime, routine: bool) -> dict:
    """Расписание или изменение словами → план изменений для schedule.apply."""
    # Расписание на неделю целиком легко длиннее 2000 символов: раньше хвост (пятница, суббота) отрезался
    prompt = SCHEDULE_PROMPT.format(now=_now_text(now), base=base, text=text[:8000], task=ROUTINE_TASK if routine else CHANGE_TASK)
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": prompt}], max_tokens=4000, temperature=0
    )
    plan = _json_object(response.choices[0].message.content or "")
    clean = {"replace_base": bool(plan.get("replace_base")) and routine}
    for key in ("base_add", "base_remove", "add", "cancel"):
        value = plan.get(key) or []
        clean[key] = [v for v in value if isinstance(v, (dict, str))] if isinstance(value, list) else []
    for item in clean["add"] + clean["cancel"]:
        if isinstance(item, dict) and item.get("date"):
            item["date"] = (_when_from(item["date"], now) or "")[:10]
    clean["add"] = [a for a in clean["add"] if isinstance(a, dict) and a.get("date")]
    clean["cancel"] = [a for a in clean["cancel"] if isinstance(a, dict) and a.get("date")]
    for item in clean["base_add"] + clean["add"]:
        if isinstance(item, dict):
            for key in ("start", "end"):
                value = str(item.get(key) or "")
                m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*", value)
                item[key] = f"{int(m.group(1)):02d}:{m.group(2) or '00'}" if m and int(m.group(1)) < 24 else ""
    return clean


# ---------- 📊 вывод к недельному отчёту ----------

WEEK_PROMPT = """Ниже недельная таблица пользователя: настроение (1–5), комментарий о дне, сколько было заметок, сколько разобрано, сколько выполнено.
{table}
Среднее настроение неделей раньше: {previous}.

Напиши короткий вывод на 2–4 предложения, тепло и по делу, на «ты»: лучший и худший день, как изменилось настроение по сравнению
с прошлой неделей, и одна заметная закономерность, если она правда видна в данных (например, «в дни без заметок настроение ниже»).
Не выдумывай того, чего нет в таблице, не давай непрошеных советов. Без заголовков и списков."""


async def week_conclusion(rows: list[list[str]], previous: float | None) -> str:
    table = "\n".join(" | ".join(r) for r in rows)
    prev = f"{previous:.1f}" if previous else "нет данных"
    response = await _client().chat_completion(
        model=c.VISION_MODEL,
        messages=[{"role": "user", "content": WEEK_PROMPT.format(table=table, previous=prev)}],
        max_tokens=400,
        temperature=0.5,
    )
    return (response.choices[0].message.content or "").strip()


# ---------- 🎨 иконки проектов ----------

STYLE_FILE = Path(__file__).resolve().parent.parent / "design" / "icon_style.md"

ICON_PROMPT = """Write an English prompt for an image generator: an icon for the project «{name}».
About the project: {about}
The icon is one simple, clear visual metaphor of the project, centered, on a plain background, no text, no letters, no words.
Style (follow it exactly): {style}
{variant}Answer with the prompt only, one line, up to 70 words."""


def icon_style() -> str:
    """Описание стиля иконок из design/icon_style.md (строки после «---», без комментариев)."""
    try:
        text = STYLE_FILE.read_text(encoding="utf-8")
    except OSError:
        return "flat minimal icon"
    body = text.split("\n---\n", 1)[-1]
    return " ".join(line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#"))


async def icon_prompt(name: str, about: str | None, attempt: int = 0) -> str:
    variant = f"This is attempt {attempt + 1}: choose a different metaphor than the obvious one.\n" if attempt else ""
    prompt = await _complete(
        ICON_PROMPT.format(name=name, about=about or "—", style=icon_style(), variant=variant), 200
    )
    return prompt.strip().strip('"') or f"icon for {name}, {icon_style()}"


async def draw(prompt: str, size: int | tuple[int, int] = 512) -> bytes:
    """Картинка по описанию (text-to-image на Hugging Face) → PNG. size — сторона квадрата или (ширина, высота)."""
    width, height = size if isinstance(size, tuple) else (size, size)
    image = await _client().text_to_image(prompt, model=c.IMAGE_MODEL, width=width, height=height)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


# ---------- 🎨 Арт-директор (студия, этап 13) ----------

ART_PROMPT = """Ты арт-директор и колорист. Разбери референс на картинке для автора: {context}.
Палитра, найденная по пикселям (HEX и доля площади): {palette}

Ответь в Markdown, по-русски, конкретно и без воды, с такими разделами:
## Палитра
роль каждого цвета из списка выше (фон, акцент, кожа, тени…), чем палитра держится вместе; можно добавить 1–2 цвета-акцента в HEX, которые с ней сработают
## Свет
направление, жёсткость, источник, температура, контраст, время суток или студийная схема
## Цвет и тонирование
что в тенях, средних тонах и светах; насыщенность; плёночность, зерно; общее настроение
## {craft_title}
{craft}
## Как повторить
{repeat}"""

CRAFT = {
    "photo": ("Ретушь", "кожа, частотка или аккуратная ретушь, dodge & burn, резкость, чистка фона",
              "по этапам: 1) RAW в Capture One или Camera Raw (баланс белого, экспозиция, кривые, HSL, цветовой баланс теней / средних / светов — примерные значения ≈); 2) Photoshop: ретушь и цвет корректирующими слоями (Curves, Selective Color, Color Balance, Gradient Map — режимы и непрозрачность); 3) сторонние текстуры: зерно, пыль, засветы — режим наложения и %"),
    "design": ("Композиция и типографика", "сетка, иерархия, фокус, ритм, отступы; какие шрифты и начертания сюда подойдут",
               "по шагам для Figma: сетка, стили цвета (HEX), стили текста, эффекты"),
}


def craft_for(context: str) -> str:
    """Фотографии — по умолчанию; если сфера или проект про дизайн, разбор через композицию и типографику."""
    return "design" if re.search(r"дизайн|айдентик|логотип|веб|ui|ux|типограф|плакат|верстк", context.lower()) else "photo"


async def art_director(image: bytes, palette: list[tuple[str, float]], context: str = "") -> str:
    title, craft, repeat = CRAFT[craft_for(context)]
    text = ART_PROMPT.format(
        context=context or "автор — фотограф и дизайнер",
        palette=", ".join(f"{h} ({share:.0%})" for h, share in palette),
        craft_title=title,
        craft=craft,
        repeat=repeat,
    )
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": _with_images([image], text)}], max_tokens=2500, temperature=0.4
    )
    return (response.choices[0].message.content or "").strip() or "🤷 Модель вернула пустой ответ."


# ---------- ❓ справка ----------

GUIDE_FILE = Path(__file__).resolve().parent.parent / "docs" / "GUIDE.md"
HELP_PROMPT = """Ты справка Telegram-бота для заметок. Ответь на вопрос пользователя коротко, по шагам и только по справке ниже.
Называй команды и кнопки точно так, как в справке. Если в справке ответа нет, честно скажи и предложи /menu.

{guide}

Вопрос: {question}"""


async def help_answer(question: str) -> str:
    guide = GUIDE_FILE.read_text(encoding="utf-8")
    return await _complete(HELP_PROMPT.format(guide=guide, question=question[:1000]), 1200) or "🤷 Не нашёл ответа. Загляните в /menu."


# ---------- 🧹 навести порядок ----------

TIDY_PROMPT = """Ты помогаешь аккуратно разложить заметки по сферам и проектам. Ничего не выдумывай про содержание заметок.

Сферы: {spheres}
Проекты (проект — сфера): {projects}
Заметки без проекта (номер. название [тип]):
{notes}

Задачи:
1. Каждой заметке подбери подходящий проект из списка. Если подходящего нет, но несколько заметок явно про одно и то же,
   можно предложить новый проект (не больше {max_new}, короткое название) в одной из сфер. Если заметка ни к чему не относится — не включай её.
2. Проектам без сферы подбери сферу из списка, если она очевидна.
Ответь только JSON:
{{"notes": [{{"n": 1, "project": "название проекта"}}], "new_projects": [{{"name": "…", "sphere": "…"}}],
  "spheres": [{{"project": "…", "sphere": "…"}}]}}"""


async def tidy_plan(spheres: list[str], projects: list[tuple[str, str]], notes: list[tuple[str, str]], max_new: int = 5) -> dict:
    """План раскладки: {"notes": [(номер заметки, проект)], "new_projects": [(название, сфера)], "spheres": [(проект, сфера)]}.
    Всё, что ссылается на несуществующие сферы и проекты, отбрасывается."""
    text = TIDY_PROMPT.format(
        spheres=", ".join(spheres) or "нет",
        projects="; ".join(f"{p} — {s or 'без сферы'}" for p, s in projects) or "нет",
        notes="\n".join(f"{i}. {t}" + (f" [{k}]" if k else "") for i, (t, k) in enumerate(notes, 1)),
        max_new=max_new,
    )
    raw = _json_object(await _complete(text, 3000))
    sphere_set = {s.lower(): s for s in spheres}
    new = []
    for p in raw.get("new_projects") or []:
        if isinstance(p, dict) and str(p.get("name", "")).strip() and str(p.get("sphere", "")).lower() in sphere_set:
            new.append((str(p["name"]).strip()[:100], sphere_set[str(p["sphere"]).lower()]))
    new = new[:max_new]
    known = {p.lower(): p for p, _ in projects} | {n.lower(): n for n, _ in new}
    plan_notes = []
    for item in raw.get("notes") or []:
        try:
            n, project = int(item["n"]), str(item["project"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if 1 <= n <= len(notes) and project.lower() in known:
            plan_notes.append((n, known[project.lower()]))
    without = {p.lower() for p, s in projects if not s}
    plan_spheres = [
        (known[str(x["project"]).lower()], sphere_set[str(x["sphere"]).lower()])
        for x in raw.get("spheres") or []
        if isinstance(x, dict) and str(x.get("project", "")).lower() in without and str(x.get("sphere", "")).lower() in sphere_set
    ]
    used = {p for _, p in plan_notes}
    return {"notes": plan_notes, "new_projects": [p for p in new if p[0] in used], "spheres": plan_spheres}


# ---------- 🔗 пересекающиеся цели ----------

OVERLAP_PROMPT = """Ниже цели, планы, задачи и идеи одного человека (номер. название [тип] {{проект / сфера}}).
Найди группы, которые пересекаются: повторяют друг друга или одна — часть другой.
Для каждой группы укажи вид:
- "same" — по сути одно и то же, стоит объединить в одну запись;
- "parent" — одна запись — большая цель, остальные — её шаги (укажи главную в "main").
Не объединяй просто похожие по теме, если это разные дела. Лучше меньше, но точно. Не больше {max_groups} групп.

{items}

Ответь только JSON: {{"groups": [{{"n": [1, 4], "kind": "same", "main": 1, "why": "коротко почему"}}]}}"""


async def find_overlaps(items: list[str], max_groups: int = 8) -> list[dict]:
    """Группы пересекающихся записей: [{"n": [номера с 1], "kind": "same"|"parent", "main": номер, "why": "…"}].
    Ответ модели проверяется: номера в пределах списка, без повторов между группами, в группе от двух записей."""
    text = OVERLAP_PROMPT.format(items="\n".join(f"{i}. {t}" for i, t in enumerate(items, 1)), max_groups=max_groups)
    raw = _json_object(await _complete(text, 2000))
    used: set[int] = set()
    groups = []
    for g in raw.get("groups") or []:
        if not isinstance(g, dict):
            continue
        try:
            numbers = [int(x) for x in g.get("n") or []]
        except (TypeError, ValueError):
            continue
        numbers = [n for n in dict.fromkeys(numbers) if 1 <= n <= len(items) and n not in used]
        if len(numbers) < 2:
            continue
        kind = "parent" if g.get("kind") == "parent" else "same"
        try:
            main = int(g.get("main") or numbers[0])
        except (TypeError, ValueError):
            main = numbers[0]
        used.update(numbers)
        groups.append({"n": numbers, "kind": kind, "main": main if main in numbers else numbers[0], "why": str(g.get("why") or "")[:300]})
    return groups[:max_groups]


MERGE_PROMPT = """Объедини эти записи одного человека в одну: они про одно и то же.
Ничего не теряй: все факты, шаги, сроки, ссылки и мысли из каждой записи должны остаться; повторы убери.
Ответь строго в формате:
===НАЗВАНИЕ===
короткое общее название, до 8 слов
===ТЕКСТ===
объединённая запись в Markdown: суть, затем шаги списком "- [ ] ", затем остальные детали

{notes}"""


async def merge_notes(notes: list[str]) -> tuple[str, str]:
    raw = await _complete(MERGE_PROMPT.format(notes="\n\n".join(notes)[:24000]), 3000)
    m = re.search(r"===НАЗВАНИЕ===\s*(.+?)\s*===ТЕКСТ===\s*(.*)", raw, re.S)
    if not m:
        raise RuntimeError("ИИ не собрал объединённую запись, попробуйте ещё раз.")
    return m.group(1).strip().splitlines()[0][:120], m.group(2).strip()


# ---------- 🧩 большая заметка → подзадачи ----------

SPLIT_PROMPT = """Ниже заметка пользователя (часто расшифровка длинного голосового). Сейчас у пользователя {now}.
Если в ней несколько РАЗНЫХ дел, задач или мыслей (например, про учёбу и про работу), раздели её на отдельные пункты.
Если заметка про одно дело (даже длинная и с шагами одного дела) — пунктов нет.
Ничего не выдумывай, пиши на языке оригинала. Ответь только JSON:
{{"parts": [{{"title": "короткое название, до 8 слов", "text": "понятное объяснение этой задачи 1–3 предложения: что сделать, \
детали и условия из заметки", "type": "ровно одно из: {types}", "when": "ГГГГ-ММ-ДД ЧЧ:ММ, ГГГГ-ММ-ДД или пусто"}}]}}

Заметка:
{text}"""
SPLIT_MAX = 12


async def split_tasks(text: str, now: datetime, types: list[str]) -> list[dict]:
    """Разные задачи из одной заметки: [{"title", "text", "type", "when"}]. Меньше двух — пустой список (делить нечего)."""
    raw = _json_object(await _complete(SPLIT_PROMPT.format(now=_now_text(now), types=", ".join(types) or "—", text=text[:12000]), 3000))
    plain = lambda t: re.sub(r"[^\w\s]", "", t or "").strip().lower()  # noqa: E731
    parts = []
    for p in raw.get("parts") or []:
        if not isinstance(p, dict) or not str(p.get("title") or "").strip():
            continue
        guess = str(p.get("type") or "")
        parts.append({
            "title": str(p["title"]).strip()[:120],
            "text": str(p.get("text") or "").strip()[:1500],
            "type": next((t for t in types if plain(t) == plain(guess)), None),
            "when": _when_from(str(p.get("when") or ""), now),
        })  # fmt: skip
    return parts[:SPLIT_MAX] if len(parts) >= 2 else []


# ---------- ✏️ зачёркнутое и ✍️ пометки на распечатке ----------

PRINTOUT_PROMPT = """На фото — распечатанный список заметок. У каждой заметки слева квадратик и номер вида «#12», под ней линейки для пометок.
Человек ручкой:
1) вычеркнул ненужные — зачеркнул заметку целиком (часто вместе с номером, крест-накрест или зигзагом), зачеркнул строку
или название, поставил крестик или галочку в квадратике. Если номер под зачёркиванием не читается — определи заметку по названию
(сверь со списком ниже) и напиши название в crossed_titles;
2) дописал к некоторым заметкам пометки от руки — рядом, на линейках, на полях со стрелкой.
Найди и то, и другое на всех фото. Пометку относи к заметке, рядом с которой она написана (по номеру и названию).
Перепиши пометку дословно, как написано; неразборчивое слово — [неразборчиво]. Если сомневаешься, вычеркнута ли заметка, — не включай.
{titles}Ответь только JSON: {{"crossed": [номера], "crossed_titles": ["названия зачёркнутых без читаемого номера"],
"comments": [{{"num": номер, "text": "пометка"}}]}}"""


def match_titles(found: list[str], titles: dict[int, str], cutoff: float = 0.6) -> set[int]:
    """Названия, которые ИИ прочитал на фото, → номера заметок распечатки (похожесть строк, без регистра и знаков)."""
    plain = lambda t: re.sub(r"[^\w\s]", "", t or "").strip().lower()  # noqa: E731
    by_title = {plain(t): n for n, t in titles.items()}
    numbers = set()
    for title in found:
        best = difflib.get_close_matches(plain(str(title)), list(by_title), n=1, cutoff=cutoff)
        if best:
            numbers.add(by_title[best[0]])
    return numbers


async def read_printout(images: list[bytes], titles: dict[int, str] | None = None) -> tuple[list[int], list[dict]]:
    """Вычеркнутые номера и рукописные пометки [{"num", "text"}] с фото распечатки."""
    known = "".join(f"#{n} {t}\n" for n, t in sorted((titles or {}).items()))
    hint = f"Заметки на распечатке:\n{known[:8000]}\n" if known else ""
    response = await _client().chat_completion(
        model=c.VISION_MODEL, messages=[{"role": "user", "content": _with_images(images, PRINTOUT_PROMPT.format(titles=hint))}],
        max_tokens=2000, temperature=0,
    )  # fmt: skip
    raw = _json_object(response.choices[0].message.content or "")
    numbers = []
    for x in raw.get("crossed") or []:
        try:
            numbers.append(int(str(x).lstrip("#")))
        except ValueError:
            continue
    numbers += match_titles([t for t in raw.get("crossed_titles") or [] if isinstance(t, str)], titles or {})
    comments = []
    for item in raw.get("comments") or []:
        try:
            num, text = int(str(item.get("num")).lstrip("#")), str(item.get("text") or "").strip()
        except (AttributeError, ValueError):
            continue
        if text and num > 0:
            comments.append({"num": num, "text": text[:1000]})
    return sorted(set(n for n in numbers if n > 0)), comments


REVISE_PROMPT = """Ниже заметка пользователя и его пометка к ней от руки (сделана сегодня, {today}).
Перепиши заметку так, чтобы она осталась актуальной в нынешнем контексте: убери то, что по пометке уже сделано или неактуально,
добавь то новое, что сказано в пометке. Ничего не выдумывай, пиши на языке оригинала, коротко.
{kids_rule}Ответь только JSON: {{"title": "новое название, до 8 слов", "text": "новая суть в Markdown: 1–5 пунктов «- », задачи как «- [ ] »"{kids_json}}}

Название: {title}
Текст:
{body}
{kids}
Пометка: «{comment}»"""


async def revise_note(title: str, body: str, comment: str, today: str, kids: list[str] | None = None) -> dict:
    """{"title", "text", "close": [номера подзадач с 1, которые по пометке готовы]}."""
    kids = kids or []
    listing = "Подзадачи:\n" + "\n".join(f"{i}. {k}" for i, k in enumerate(kids, 1)) + "\n" if kids else ""
    raw = _json_object(await _complete(REVISE_PROMPT.format(
        today=today, title=title, body=body[:6000], comment=comment, kids=listing,
        kids_rule="Если по пометке какие-то подзадачи готовы — перечисли их номера в close.\n" if kids else "",
        kids_json=', "close": [номера готовых подзадач]' if kids else "",
    ), 1500))  # fmt: skip
    new_title = str(raw.get("title") or "").strip()[:120]
    if not new_title:
        raise RuntimeError("ИИ не смог переписать заметку, попробуйте ещё раз.")
    close = []
    for x in raw.get("close") or []:
        try:
            if 1 <= int(x) <= len(kids):
                close.append(int(x))
        except (TypeError, ValueError):
            continue
    return {"title": new_title, "text": str(raw.get("text") or "").strip()[:3000], "close": sorted(set(close))}


# ---------- ⏱ техники самоорганизации: автоплан дня и матрица Эйзенхауэра ----------

PLAN_PROMPT = """Ты помогаешь школьнице-дизайнеру спланировать день {day}. Вот её открытые задачи (номер. название | срок | важность):
{tasks}

Свободные окна в этот день: {windows} (всего {free} минут).

Выбери задачи, которые стоит сделать в этот день, и оцени, сколько минут нужно на каждую сегодня (от 25 до 120; большую
задачу можно делать частями — дай время на одну часть). В первую очередь — горящие и со сроком скоро, затем важное.
Не набивай день до отказа: оставь около четверти свободного времени. Отметь «лягушку» — самую неприятную или
откладываемую из важных: она пойдёт первой.
Ответь только JSON: {{"plan": [{{"n": номер, "minutes": число}}, …], "frog": номер}} — в порядке, в котором делать."""


async def plan_day(day: str, tasks: list[tuple[str, str, str]], windows: list[str], free: int) -> dict:
    """Какие задачи в этот день и по сколько минут: {"plan": [(индекс с 0, минуты)], "frog": индекс | None}.
    Ответ модели проверяется: номера в пределах списка, без повторов, минуты 25–120."""
    lines = "\n".join(f"{i}. {t} | {w or 'без срока'} | {u}" for i, (t, w, u) in enumerate(tasks, 1))
    raw = _json_object(await _complete(PLAN_PROMPT.format(day=day, tasks=lines, windows=", ".join(windows), free=free), 800))
    plan, seen = [], set()
    for x in raw.get("plan") or []:
        try:
            n, minutes = int(x["n"]), int(x.get("minutes") or 50)
        except (TypeError, ValueError, KeyError):
            continue
        if 1 <= n <= len(tasks) and n not in seen:
            seen.add(n)
            plan.append((n - 1, max(25, min(120, minutes))))
    try:
        frog = int(raw.get("frog")) - 1
    except (TypeError, ValueError):
        frog = None
    return {"plan": plan, "frog": frog if frog is not None and 0 <= frog < len(tasks) else None}


MATRIX_PROMPT = """Разложи задачи по матрице Эйзенхауэра. Сегодня {today}.
1 — важно и срочно, 2 — важно, но не срочно, 3 — срочно, но не важно, 4 — не срочно и не важно.
Задачи (номер. название | срок):
{tasks}
Ответь только JSON: {{"1": [номера], "2": [номера], "3": [номера], "4": [номера]}} — каждая задача ровно в одном месте."""


async def eisenhower(today: str, tasks: list[tuple[str, str]]) -> dict[int, int]:
    """{индекс задачи с 0: квадрант 1–4}; чего модель не разложила — во 2-й квадрант."""
    lines = "\n".join(f"{i}. {t} | {w or 'без срока'}" for i, (t, w) in enumerate(tasks, 1))
    raw = _json_object(await _complete(MATRIX_PROMPT.format(today=today, tasks=lines), 600))
    out: dict[int, int] = {}
    for q in ("1", "2", "3", "4"):
        for n in raw.get(q) or []:
            try:
                k = int(n) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= k < len(tasks) and k not in out:
                out[k] = int(q)
    return {k: out.get(k, 2) for k in range(len(tasks))}


ESTIMATE_PROMPT = """Оцени, сколько всего минут сосредоточенной работы нужно школьнице-дизайнеру на каждую задачу целиком
(не на один подход). Мелочь — 15–30, домашка — 45–120, этап большого проекта — 180–600.
Задачи (номер. название | часть чего):
{tasks}
Ответь только JSON: {{"номер": минуты, …}}"""


async def estimate(tasks: list[tuple[str, str]]) -> dict[int, int]:
    """{индекс с 0: минуты 15–600}; чего модель не оценила — нет в ответе."""
    lines = "\n".join(f"{i}. {t}" + (f" | {p}" if p else "") for i, (t, p) in enumerate(tasks, 1))
    raw = _json_object(await _complete(ESTIMATE_PROMPT.format(tasks=lines), 600))
    out = {}
    for k, v in raw.items():
        try:
            n, minutes = int(k) - 1, int(v)
        except (TypeError, ValueError):
            continue
        if 0 <= n < len(tasks):
            out[n] = max(15, min(600, minutes))
    return out
