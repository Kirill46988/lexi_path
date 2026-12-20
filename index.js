const TelegramBot = require("node-telegram-bot-api");
const fs = require("fs");

const TOKEN = (process.env.BOT_TOKEN || "").trim();
const WEBAPP_URL = (
  process.env.WEBAPP_URL || "https://kirill46988.github.io/sparkhabit/"
).trim();
const DB_FILE = "payments.json";

if (!TOKEN) {
  console.error("Missing BOT_TOKEN");
  process.exit(1);
}

const PLANS = {
  freeze_25: { title: "Заморозка стрика", stars: 25, payload: "freeze_25" },
  sub_50: { title: "lexi_path PRO (1–2 мес)", stars: 50, payload: "sub_50" },
};

function loadDb() {
  if (!fs.existsSync(DB_FILE)) return { payments: {} };
  try {
    return JSON.parse(fs.readFileSync(DB_FILE, "utf8"));
  } catch {
    return { payments: {} };
  }
}

function saveDb(data) {
  fs.writeFileSync(DB_FILE, JSON.stringify(data, null, 2));
}

const bot = new TelegramBot(TOKEN, { polling: true });

bot.onText(/\/start/, (msg) => {
  const chatId = msg.chat.id;
  bot.sendMessage(
    chatId,
    "Привет! Это lexi_path — тренажёр языков (RU/UK/EN). Открой мини-приложение или выбери тариф в звёздах:",
    {
      reply_markup: {
        inline_keyboard: [
          [{ text: "Открыть lexi_path", web_app: { url: WEBAPP_URL } }],
          [{ text: "❄️ Заморозка стрика · 25 ⭐", callback_data: "buy:freeze_25" }],
          [{ text: "👑 PRO 1–2 мес · 50 ⭐", callback_data: "buy:sub_50" }],
        ],
      },
    }
  );
});

bot.on("callback_query", async (query) => {
  const data = query.data || "";
  if (!data.startsWith("buy:")) return;

  const planId = data.replace("buy:", "");
  const plan = PLANS[planId];
  if (!plan) return;

  await bot.answerCallbackQuery(query.id);
  await bot.sendInvoice(
    query.message.chat.id,
    plan.title,
    `Оплата в Telegram Stars: ${plan.title}`,
    plan.payload,
    "", // для XTR provider_token пустой
    "XTR",
    [{ label: plan.title, amount: plan.stars }]
  );
});

bot.on("pre_checkout_query", async (query) => {
  const valid = Boolean(PLANS[query.invoice_payload]);
  await bot.answerPreCheckoutQuery(query.id, valid, {
    error_message: valid ? undefined : "Тариф не найден",
  });
});

bot.on("message", (msg) => {
  const payment = msg.successful_payment;
  if (!payment) return;

  const db = loadDb();
  const chargeId = payment.telegram_payment_charge_id;
  if (!db.payments[chargeId]) {
    db.payments[chargeId] = {
      userId: msg.from.id,
      payload: payment.invoice_payload,
      totalAmount: payment.total_amount,
      currency: payment.currency,
      date: new Date().toISOString(),
    };
    saveDb(db);
  }

  bot.sendMessage(
    msg.chat.id,
    `Оплата прошла (${payment.total_amount} ⭐). Доступ активирован!`
  );
});
