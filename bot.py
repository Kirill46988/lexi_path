"""LexiPath: Telegram-бот + Mini App для изучения языков. Оплата Telegram Stars (XTR)."""
import asyncio, hashlib, hmac, json, logging, os, sqlite3, time
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           Message, PreCheckoutQuery, WebAppInfo)
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
PORT = int(os.environ.get("PORT", 8080))
FREE_REQUESTS = 3

# план: (звёзды, дней, название)
PLANS = {
    "week":  (75, 7, "Неделя"),
    "month": (250, 30, "Месяц"),
    "year":  (1800, 365, "Год"),
}

bot = Bot(TOKEN)
dp = Dispatcher()
log = logging.getLogger("lexipath")

# ---------- БД ----------
db = sqlite3.connect("lexipath.db", check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, lang TEXT, level TEXT, minutes INTEGER, months INTEGER,
    premium_until INTEGER DEFAULT 0, free_used INTEGER DEFAULT 0)""")
db.commit()

def get_user(uid):
    db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (uid,))
    db.commit()
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

def is_premium(u): return u["premium_until"] > time.time()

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

def me_payload(uid):
    u = get_user(uid)
    return {"lang": u["lang"], "level": u["level"], "minutes": u["minutes"], "months": u["months"],
            "premium_until": u["premium_until"] if is_premium(u) else 0,
            "free_left": max(0, FREE_REQUESTS - u["free_used"]),
            "plans": {k: {"stars": v[0], "days": v[1], "title": v[2]} for k, v in PLANS.items()}}

# ---------- API ----------
async def api_me(request):
    return web.json_response(me_payload(auth(request)["id"]))

async def api_profile(request):
    uid = auth(request)["id"]
    b = await request.json()
    db.execute("UPDATE users SET lang=?, level=?, minutes=?, months=? WHERE id=?",
               (str(b["lang"])[:20], str(b["level"])[:5], int(b["minutes"]), int(b["months"]), uid))
    db.commit()
    return web.json_response(me_payload(uid))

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

SYSTEM = {
    "lesson": ("Ты преподаватель языков. Составь один короткий урок для ученика: язык {lang}, уровень {level}, "
               "{minutes} мин в день. Структура: 1) 6 новых слов с переводом и примером, 2) мини-правило "
               "грамматики, 3) 3 упражнения (ответы дай в конце под строкой 'Ответы'). Объясняй на языке "
               "интерфейса: {ui}. Без markdown-разметки, только простой текст."),
    "translate": ("Ты переводчик. Переведи текст пользователя на {lang} (если он уже на {lang} — на язык {ui}). "
                  "Дай перевод, затем 1-2 строки пояснений по нюансам и один более разговорный вариант. "
                  "Язык пояснений: {ui}. Без markdown-разметки."),
}

async def api_ask(request):
    uid = auth(request)["id"]
    b = await request.json()
    mode = b.get("mode")
    if mode not in SYSTEM:
        raise web.HTTPBadRequest()
    u = get_user(uid)
    if not is_premium(u):
        if u["free_used"] >= FREE_REQUESTS:
            return web.json_response({"error": "paywall"}, status=402)
        db.execute("UPDATE users SET free_used=free_used+1 WHERE id=?", (uid,))
        db.commit()
    system = SYSTEM[mode].format(lang=u["lang"], level=u["level"], minutes=u["minutes"],
                                 ui=str(b.get("ui", "ru"))[:5])
    text = str(b.get("text", ""))[:2000] or "Начни урок."
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post("https://api.anthropic.com/v1/messages",
            headers={"x-api-key": AI_KEY, "anthropic-version": "2023-06-01"},
            json={"model": AI_MODEL, "max_tokens": 1200, "system": system,
                  "messages": [{"role": "user", "content": text}]})
    if r.status_code != 200:
        log.error("AI error %s %s", r.status_code, r.text)
        raise web.HTTPBadGateway(text="ai unavailable")
    out = "".join(p.get("text", "") for p in r.json()["content"])
    return web.json_response({"text": out, **me_payload(uid)})

async def index(_):
    return web.FileResponse(Path(__file__).parent / "webapp" / "index.html")

# ---------- Бот ----------
@dp.message(CommandStart())
async def start(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Начать учить", web_app=WebAppInfo(url=WEBAPP_URL))]])
    await m.answer("Привет! Я LexiPath. Выбери язык, уровень и ритм, "
                   "и я соберу уроки под тебя.", reply_markup=kb)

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
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/api/me", api_me),
                    web.post("/api/profile", api_profile), web.post("/api/invoice", api_invoice),
                    web.post("/api/ask", api_ask)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
