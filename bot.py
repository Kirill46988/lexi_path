"""LexiPath: Telegram-бот + Mini App для изучения языков. Оплата Telegram Stars (XTR)."""
import asyncio, hashlib, hmac, json, logging, os, re, sqlite3, time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           Message, PreCheckoutQuery, WebAppInfo)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
PORT = int(os.environ.get("PORT", 8080))
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")   # нужен, только если страница на другом домене

FREE_REQUESTS = 3        # бесплатных уроков/переводов до оплаты
FREEZE_PRICE = 40        # цена заморозки дня, кристаллов
MAX_FREEZES = 2
EXTRA_PRICE = 15         # цена доп. практики, кристаллов

# план: (звёзды, дней, название)
PLANS = {
    "week":  (75, 7, "Неделя"),
    "month": (250, 30, "Месяц"),
    "year":  (1800, 365, "Год"),
}

# ежедневные задания
QUESTS = [
    {"id": "lesson",  "title": "Пройди 1 урок",               "target": 1,  "field": "lessons", "reward": 10},
    {"id": "correct", "title": "Дай 10 правильных ответов",   "target": 10, "field": "correct", "reward": 10},
    {"id": "play",    "title": "Собери пазл в разделе «Игры»", "target": 1,  "field": "games",   "reward": 10},
]

TOPICS = ["Приветствия и знакомство", "Еда и кафе", "Путешествия", "Работа", "Семья", "Покупки",
          "Здоровье", "Дом и быт", "Погода", "Транспорт и город", "Хобби и досуг", "Время и даты",
          "Одежда", "Отель и жильё", "Учёба", "Чувства и характер"]

WELCOME = (
    "Привет, {name}! 👋\n\n"
    "Я LexiPath — твой репетитор иностранных языков прямо в Telegram.\n\n"
    "Что я умею:\n"
    "📚 Уроки под твой уровень: слова, диалоги, грамматика и десятки заданий\n"
    "🌍 Переводчик с пояснениями\n"
    "🔥 Стрик и ежедневные задания, чтобы учиться регулярно\n"
    "💎 Кристаллы за занятия: трать их на заморозку стрика и доп. практику\n"
    "🧩 Мини-игры для отдыха между уроками\n\n"
    "Нажми кнопку ниже: сначала короткий тест (язык, уровень, сколько времени есть), "
    "и я соберу занятия под тебя."
)
BOT_ABOUT = ("Учи языки с ИИ-репетитором: уроки, слова, диалоги, мини-игры. "
             "Стрик, кристаллы и ежедневные задания. Нажми START.")
BOT_SHORT = "ИИ-репетитор языков: уроки, слова, игры и стрик каждый день"

bot = Bot(TOKEN)
dp = Dispatcher()
log = logging.getLogger("lexipath")

# ---------- БД ----------
db = sqlite3.connect("lexipath.db", check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, lang TEXT, level TEXT, minutes INTEGER, months INTEGER,
    premium_until INTEGER DEFAULT 0, free_used INTEGER DEFAULT 0)""")
for col, ddl in [("onboarded", "INTEGER DEFAULT 0"), ("xp", "INTEGER DEFAULT 0"),
                 ("streak", "INTEGER DEFAULT 0"), ("best_streak", "INTEGER DEFAULT 0"),
                 ("last_day", "TEXT"), ("lessons", "INTEGER DEFAULT 0"),
                 ("crystals", "INTEGER DEFAULT 0"), ("freezes", "INTEGER DEFAULT 0")]:
    try:
        db.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")
    except sqlite3.OperationalError:
        pass
db.execute("""CREATE TABLE IF NOT EXISTS activity(
    user_id INTEGER, day TEXT, minutes INTEGER DEFAULT 0, xp INTEGER DEFAULT 0,
    PRIMARY KEY(user_id, day))""")
for col in ["lessons", "correct", "games"]:
    try:
        db.execute(f"ALTER TABLE activity ADD COLUMN {col} INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
db.execute("""CREATE TABLE IF NOT EXISTS quest_claims(
    user_id INTEGER, day TEXT, qid TEXT, PRIMARY KEY(user_id, day, qid))""")
db.commit()

def get_user(uid):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    db.commit()
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def is_premium(u): return u["premium_until"] > time.time()

def bump(uid, d, **inc):
    """Прибавить значения к активности за день (поля только из нашего кода)."""
    db.execute("INSERT OR IGNORE INTO activity(user_id, day) VALUES(?,?)", (uid, d))
    sets = ", ".join(f"{k}={k}+?" for k in inc)
    db.execute(f"UPDATE activity SET {sets} WHERE user_id=? AND day=?", (*inc.values(), uid, d))

# ---------- Проверка initData Telegram ----------
def auth(request) -> dict:
    raw = request.headers.get("Authorization", "").removeprefix("tma ")
    data = dict(parse_qsl(raw, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got) or time.time() - int(data.get("auth_date", 0)) > 86400:
        raise web.HTTPUnauthorized(text="bad initData")
    return json.loads(data["user"])

def local_day(request):
    """Локальная дата пользователя (клиент шлёт смещение часового пояса в минутах)."""
    try:
        off = max(-900, min(900, int(request.headers.get("X-TZ-Offset", "0"))))
    except ValueError:
        off = 0
    return (datetime.utcnow() - timedelta(minutes=off)).date()

def me_payload(uid, day):
    u = get_user(uid)
    d = day.isoformat()
    gap = (day - date.fromisoformat(u["last_day"])).days if u["last_day"] else None
    alive = gap is not None and (gap <= 1 or (gap == 2 and u["freezes"] > 0))
    streak = u["streak"] if alive else 0
    rows = db.execute("SELECT day, minutes FROM activity WHERE user_id=? AND day>=?",
                      (uid, (day - timedelta(27)).isoformat())).fetchall()
    activity = {r["day"]: r["minutes"] for r in rows}
    total = db.execute("SELECT COALESCE(SUM(minutes),0) FROM activity WHERE user_id=?", (uid,)).fetchone()[0]
    row = db.execute("SELECT lessons, correct, games FROM activity WHERE user_id=? AND day=?", (uid, d)).fetchone()
    cnt = dict(row) if row else {"lessons": 0, "correct": 0, "games": 0}
    claimed = {r["qid"] for r in db.execute("SELECT qid FROM quest_claims WHERE user_id=? AND day=?", (uid, d))}
    quests = [{"id": q["id"], "title": q["title"], "target": q["target"], "reward": q["reward"],
               "progress": min(cnt[q["field"]], q["target"]), "claimed": q["id"] in claimed} for q in QUESTS]
    return {"onboarded": bool(u["onboarded"]), "lang": u["lang"], "level": u["level"],
            "minutes": u["minutes"], "months": u["months"],
            "premium_until": u["premium_until"] if is_premium(u) else 0,
            "free_left": max(0, FREE_REQUESTS - u["free_used"]),
            "streak": streak, "best_streak": max(u["best_streak"], streak),
            "xp": u["xp"], "lessons": u["lessons"], "total_minutes": total,
            "crystals": u["crystals"], "freezes": u["freezes"], "quests": quests,
            "prices": {"freeze": FREEZE_PRICE, "extra": EXTRA_PRICE, "max_freezes": MAX_FREEZES},
            "today": d, "today_minutes": activity.get(d, 0), "activity": activity,
            "plans": {k: {"stars": v[0], "days": v[1], "title": v[2]} for k, v in PLANS.items()}}

# ---------- API ----------
async def api_me(request):
    return web.json_response(me_payload(auth(request)["id"], local_day(request)))

async def api_profile(request):
    uid = auth(request)["id"]
    b = await request.json()
    try:
        minutes, months = int(b["minutes"]), int(b["months"])
    except (KeyError, ValueError, TypeError):
        raise web.HTTPBadRequest(text="bad profile")
    if not (5 <= minutes <= 600 and 1 <= months <= 36):
        raise web.HTTPBadRequest(text="bad range")
    db.execute("UPDATE users SET lang=?, level=?, minutes=?, months=?, onboarded=1 WHERE id=?",
               (str(b["lang"])[:20], str(b["level"])[:5], minutes, months, uid))
    db.commit()
    return web.json_response(me_payload(uid, local_day(request)))

async def api_complete(request):
    """Урок пройден: XP, кристаллы, минуты и стрик (с автозаморозкой)."""
    uid = auth(request)["id"]
    day = local_day(request)
    b = await request.json()
    try:
        minutes = max(1, min(180, int(float(b.get("elapsed", 1)))))
        correct = max(0, min(80, int(b.get("correct", 0))))
    except (ValueError, TypeError):
        minutes, correct = 1, 0
    extra = bool(b.get("extra"))
    u = get_user(uid)
    d = day.isoformat()
    gap = (day - date.fromisoformat(u["last_day"])).days if u["last_day"] else None
    freezes = u["freezes"]
    if gap == 0:
        streak = max(1, u["streak"])
    elif gap == 1:
        streak = u["streak"] + 1
    elif gap == 2 and freezes > 0:
        streak, freezes = u["streak"] + 1, freezes - 1      # заморозка спасла стрик
    else:
        streak = 1
    gain_xp = (10 if extra else 20) + minutes + correct * 2
    gain_cr = (2 if extra else 5) + min(10, correct // 2)
    bump(uid, d, minutes=minutes, xp=gain_xp, lessons=1, correct=correct)
    db.execute("""UPDATE users SET xp=xp+?, crystals=crystals+?, lessons=lessons+1, streak=?, best_streak=?,
                  last_day=?, freezes=? WHERE id=?""",
               (gain_xp, gain_cr, streak, max(u["best_streak"], streak), d, freezes, uid))
    db.commit()
    return web.json_response({"gain_xp": gain_xp, "gain_cr": gain_cr,
                              "saved_by_freeze": gap == 2 and u["freezes"] > freezes,
                              **me_payload(uid, day)})

async def api_claim(request):
    """Забрать награду за ежедневное задание."""
    uid = auth(request)["id"]
    day = local_day(request)
    qid = (await request.json()).get("id")
    q = next((x for x in me_payload(uid, day)["quests"] if x["id"] == qid), None)
    if not q or q["claimed"] or q["progress"] < q["target"]:
        raise web.HTTPBadRequest(text="not ready")
    db.execute("INSERT INTO quest_claims(user_id, day, qid) VALUES(?,?,?)", (uid, day.isoformat(), qid))
    db.execute("UPDATE users SET crystals=crystals+? WHERE id=?", (q["reward"], uid))
    db.commit()
    return web.json_response(me_payload(uid, day))

async def api_game(request):
    """Мини-игра пройдена: первые 3 за день дают кристаллы."""
    uid = auth(request)["id"]
    day = local_day(request)
    d = day.isoformat()
    bump(uid, d, games=1)
    games = db.execute("SELECT games FROM activity WHERE user_id=? AND day=?", (uid, d)).fetchone()[0]
    reward = 5 if games <= 3 else 0
    if reward:
        db.execute("UPDATE users SET crystals=crystals+?, xp=xp+10 WHERE id=?", (reward, uid))
    db.commit()
    return web.json_response({"gain_cr": reward, **me_payload(uid, day)})

async def api_buy(request):
    uid = auth(request)["id"]
    day = local_day(request)
    item = (await request.json()).get("item")
    u = get_user(uid)
    if item == "freeze":
        if u["freezes"] >= MAX_FREEZES:
            return web.json_response({"error": "max"}, status=409)
        if u["crystals"] < FREEZE_PRICE:
            return web.json_response({"error": "crystals"}, status=409)
        db.execute("UPDATE users SET crystals=crystals-?, freezes=freezes+1 WHERE id=?", (FREEZE_PRICE, uid))
        db.commit()
        return web.json_response(me_payload(uid, day))
    raise web.HTTPBadRequest()

async def api_invoice(request):
    uid = auth(request)["id"]
    plan = (await request.json()).get("plan")
    if plan not in PLANS:
        raise web.HTTPBadRequest()
    stars, days, title = PLANS[plan]
    link = await bot.create_invoice_link(
        title=f"LexiPath Premium · {title}",
        description=f"Безлимитные уроки и переводчик на {days} дн.",
        payload=f"{plan}:{uid}", provider_token="", currency="XTR",
        prices=[LabeledPrice(label=title, amount=stars)])
    return web.json_response({"link": link})

# ---------- ИИ ----------
def fill(t, **kw):
    for k, v in kw.items():
        t = t.replace(f"<<{k}>>", str(v))
    return t

LESSON_PROMPT = """Ты преподаватель языков. Составь урок на тему «<<topic>>» для ученика: изучаемый язык <<lang>>, уровень <<level>> (шкала CEFR, A0 = с нуля). Язык интерфейса ученика (на нём все переводы и объяснения): <<ui>>.
Верни ТОЛЬКО валидный JSON без пояснений и без markdown, строго такой структуры:
{"title": "название урока на языке интерфейса",
 "words": [{"w": "слово на <<lang>>", "tr": "перевод", "ex": "короткий пример на <<lang>>", "ex_tr": "перевод примера"}],
 "dialog": [{"who": "A", "text": "реплика на <<lang>>", "tr": "перевод реплики"}],
 "grammar": {"title": "тема", "text": "объяснение простыми словами, 2-4 предложения, с примером"},
 "quiz": [{"q": "вопрос", "options": ["вариант 1","вариант 2","вариант 3","вариант 4"], "answer": 0, "why": "короткое пояснение"}],
 "gaps": [{"s": "предложение на <<lang>> с пропуском ___", "options": ["вариант 1","вариант 2","вариант 3"], "answer": 0, "tr": "перевод предложения"}],
 "order": [{"tr": "предложение на языке интерфейса", "words": ["слова","предложения","на","<<lang>>","по","порядку"]}]}
Количество: слов <<nw>>, реплик в диалоге <<nd>>, вопросов квиза <<nq>>, заданий «вставь слово» <<ng>>, заданий «собери фразу» <<no>>.
Правила: сложность строго по уровню <<level>>; в quiz спрашивай значение слов и фраз урока; поле answer это индекс (с нуля) правильного варианта; в order слова в массиве стоят в ПРАВИЛЬНОМ порядке (приложение перемешает их само); who в диалоге чередуй A и B."""

EXTRA_PROMPT = """Ты преподаватель языков. Составь доп. практику на тему «<<topic>>»: изучаемый язык <<lang>>, уровень <<level>>, язык интерфейса ученика (переводы и пояснения): <<ui>>.
Верни ТОЛЬКО валидный JSON без пояснений и markdown:
{"title": "название на языке интерфейса",
 "quiz": [{"q": "вопрос", "options": ["a","b","c","d"], "answer": 0, "why": "пояснение"}],
 "gaps": [{"s": "предложение на <<lang>> с пропуском ___", "options": ["a","b","c"], "answer": 0, "tr": "перевод"}],
 "order": [{"tr": "предложение на языке интерфейса", "words": ["слова","в","правильном","порядке"]}]}
Количество: quiz 8, gaps 5, order 4. answer это индекс (с нуля). Сложность строго по уровню <<level>>."""

TRANSLATE_PROMPT = ("Ты переводчик. Переведи текст пользователя на <<lang>> (если он уже на <<lang>>, то на язык <<ui>>). "
                    "Дай перевод, затем 1-2 строки пояснений по нюансам и один более разговорный вариант. "
                    "Язык пояснений: <<ui>>. Без markdown-разметки.")

def sizes(minutes):
    if minutes <= 15:
        return dict(nw=6, nd=4, nq=4, ng=3, no=2), 4500
    if minutes < 45:
        return dict(nw=8, nd=6, nq=6, ng=4, no=3), 6000
    return dict(nw=12, nd=8, nq=8, ng=5, no=4), 8000

def parse_json(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None

def clean_lesson(d):
    """Оставляем только корректные задания, чтобы приложение не упало на кривом ответе ИИ."""
    if not isinstance(d, dict):
        return None
    s = lambda v, n=300: str(v)[:n]
    def opts(x, lo):
        o = x.get("options")
        a = x.get("answer")
        return (isinstance(o, list) and len(o) >= lo and isinstance(a, int) and 0 <= a < len(o))
    out = {"title": s(d.get("title", "Урок"), 120), "words": [], "dialog": [], "grammar": None,
           "quiz": [], "gaps": [], "order": []}
    for x in d.get("words") or []:
        if isinstance(x, dict) and x.get("w") and x.get("tr"):
            out["words"].append({k: s(x.get(k, "")) for k in ("w", "tr", "ex", "ex_tr")})
    for x in d.get("dialog") or []:
        if isinstance(x, dict) and x.get("text"):
            out["dialog"].append({"who": s(x.get("who", "A"), 1), "text": s(x["text"]), "tr": s(x.get("tr", ""))})
    g = d.get("grammar")
    if isinstance(g, dict) and g.get("text"):
        out["grammar"] = {"title": s(g.get("title", "Грамматика"), 120), "text": s(g["text"], 900)}
    for x in d.get("quiz") or []:
        if isinstance(x, dict) and x.get("q") and opts(x, 2):
            out["quiz"].append({"q": s(x["q"]), "options": [s(o, 120) for o in x["options"]][:6],
                                "answer": x["answer"], "why": s(x.get("why", ""))})
    for x in d.get("gaps") or []:
        if isinstance(x, dict) and x.get("s") and opts(x, 2):
            out["gaps"].append({"s": s(x["s"]), "options": [s(o, 120) for o in x["options"]][:6],
                                "answer": x["answer"], "tr": s(x.get("tr", ""))})
    for x in d.get("order") or []:
        w = x.get("words") if isinstance(x, dict) else None
        if isinstance(w, list) and 2 <= len(w) <= 14:
            out["order"].append({"tr": s(x.get("tr", "")), "words": [s(i, 40) for i in w]})
    if not (out["words"] or out["quiz"] or out["gaps"] or out["order"]):
        return None
    return out

async def call_ai(system, text, max_tokens):
    async with httpx.AsyncClient(timeout=150) as c:
        r = await c.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01"},
            json={"model": AI_MODEL, "max_tokens": max_tokens, "system": system,
                  "messages": [{"role": "user", "content": text}]})
    if r.status_code != 200:
        log.error("AI error %s %s", r.status_code, r.text)
        raise web.HTTPBadGateway(text="ai unavailable")
    return "".join(p.get("text", "") for p in r.json()["content"])

async def api_ask(request):
    uid = auth(request)["id"]
    day = local_day(request)
    b = await request.json()
    mode = b.get("mode")
    if mode not in ("lesson", "extra", "translate"):
        raise web.HTTPBadRequest()
    u = get_user(uid)
    if not u["lang"]:
        raise web.HTTPBadRequest(text="no profile")
    premium = is_premium(u)
    if mode == "extra":
        if u["crystals"] < EXTRA_PRICE:
            return web.json_response({"error": "crystals"}, status=409)
    elif not premium and u["free_used"] >= FREE_REQUESTS:
        return web.json_response({"error": "paywall"}, status=402)
    ui = str(b.get("ui", "ru"))[:5]
    topic = TOPICS[(u["lessons"] + (5 if mode == "extra" else 0)) % len(TOPICS)]
    if mode == "translate":
        text = str(b.get("text", ""))[:2000]
        out = await call_ai(fill(TRANSLATE_PROMPT, lang=u["lang"], ui=ui), text, 1200)
        result = {"text": out}
    else:
        if mode == "lesson":
            sz, mt = sizes(u["minutes"] or 20)
            system = fill(LESSON_PROMPT, topic=topic, lang=u["lang"], level=u["level"], ui=ui, **sz)
        else:
            system, mt = fill(EXTRA_PROMPT, topic=topic, lang=u["lang"], level=u["level"], ui=ui), 4500
        lesson = clean_lesson(parse_json(await call_ai(system, "Составь задания.", mt)))
        if not lesson:
            raise web.HTTPBadGateway(text="bad lesson")      # попытка не списывается
        result = {"lesson": lesson, "topic": topic}
    # списываем только после успешного ответа
    if mode == "extra":
        db.execute("UPDATE users SET crystals=crystals-? WHERE id=?", (EXTRA_PRICE, uid))
    elif not premium:
        db.execute("UPDATE users SET free_used=free_used+1 WHERE id=?", (uid,))
    db.commit()
    return web.json_response({**result, **me_payload(uid, day)})

@web.middleware
async def cors(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            resp = e
    resp.headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGIN
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-TZ-Offset"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

async def index(_):
    return web.FileResponse(Path(__file__).parent / "webapp" / "index.html")

# ---------- Бот ----------
@dp.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Начать учить", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer(WELCOME.format(name=m.from_user.first_name or "друг"), reply_markup=kb)

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)

@dp.message(F.successful_payment)
async def paid(m: Message):
    plan, uid = m.successful_payment.invoice_payload.split(":")
    days = PLANS[plan][1]
    u = get_user(int(uid))
    base = max(time.time(), u["premium_until"])
    db.execute("UPDATE users SET premium_until=? WHERE id=?", (int(base + days * 86400), int(uid)))
    db.commit()
    await m.answer(f"Оплата получена. Premium активен ещё {days} дн. Возвращайся в приложение!")

# ---------- Запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    try:   # тексты в профиле бота и меню команд
        await bot.set_my_commands([BotCommand(command="start", description="Открыть LexiPath")])
        await bot.set_my_description(BOT_ABOUT)
        await bot.set_my_short_description(BOT_SHORT)
    except Exception as e:
        log.warning("Не удалось обновить описание бота: %s", e)
    app = web.Application(middlewares=[cors])
    app.add_routes([web.get("/", index), web.get("/api/me", api_me),
                    web.post("/api/profile", api_profile), web.post("/api/complete", api_complete),
                    web.post("/api/claim", api_claim), web.post("/api/game", api_game),
                    web.post("/api/buy", api_buy), web.post("/api/invoice", api_invoice),
                    web.post("/api/ask", api_ask),
                    web.options("/{tail:.*}", lambda r: web.Response())])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
