const TelegramBot = require("node-telegram-bot-api");

const TOKEN = (process.env.BOT_TOKEN || "").trim();
const WEBAPP_URL = (
  process.env.WEBAPP_URL || "https://kirill46988.github.io/sparkhabit/"
).trim();

if (!TOKEN) {
  console.error("Missing BOT_TOKEN");
  process.exit(1);
}

const PLANS = {
  week_100: { title: "lexi_path PRO · 7 дней", stars: 100 },
  month_300: { title: "lexi_path PRO · 30 дней", stars: 300 },
  year_2000: { title: "lexi_path PRO · 365 дней", stars: 2000 },
};

const bot = new TelegramBot(TOKEN, { polling: true });
const paidUsers = new Set();

bot.onText(/\/start/, (msg) => {
  const chatId = msg.chat.id;
  bot.sendMessage(
    chatId,
    "Привет! Выбери действие:",
    {
      reply_markup: {
        inline_keyboard: [
          [{ text: "Открыть lexi_path", web_app: { url: WEBAPP_URL } }],
          [{ text: "7 дней · 100 ⭐", callback_data: "buy:week_100" }],
          [{ text: "30 дней · 300 ⭐", callback_data: "buy:month_300" }],
          [{ text: "365 дней · 2000 ⭐", callback_data: "buy:year_2000" }],
        ],
      },
    }
  );
});

bot.onText(/\/paysupport/, (msg) => {
  bot.sendMessage(
    msg.chat.id,
    "Поддержка по оплатам Telegram Stars: напишите сюда с указанием времени оплаты."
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
    `Доступ к lexi_path PRO (${plan.title})`,
    planId,
    "",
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

  paidUsers.add(msg.from.id);
  console.log("PAID", {
    userId: msg.from.id,
    payload: payment.invoice_payload,
    stars: payment.total_amount,
    chargeId: payment.telegram_payment_charge_id,
  });

  bot.sendMessage(
    msg.chat.id,
    `Оплата прошла (${payment.total_amount} ⭐). PRO активирован!`
  );
});

bot.on("polling_error", (err) => {
  console.error("polling_error:", err.message);
});
