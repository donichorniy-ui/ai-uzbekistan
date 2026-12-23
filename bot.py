"""Надёжный Telegram Stars-бот AI Uzbekistan VIP.

Запуск: uvicorn bot:app --host 0.0.0.0 --port $PORT
Для постоянного хранения платежей задайте DATABASE_PATH на постоянный диск Render.
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qsl

import requests
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool

app = FastAPI(title="AI Uzbekistan VIP Bot")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
VIP_CHANNEL_ID = os.getenv("VIP_CHANNEL_ID")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")
SUPPORT_CONTACT = os.getenv("SUPPORT_CONTACT") or "администратору AI Uzbekistan"
VIP_PRICE_STARS = int(os.getenv("VIP_PRICE_STARS") or "50")
INVOICE_PAYLOAD = "ai_uzbekistan_vip_v1"
INVITE_LIFETIME = 7 * 24 * 3600
DATABASE_URL = os.getenv("DATABASE_URL")
DATABASE_PATH = Path(os.getenv("DATABASE_PATH") or "data/payments.sqlite3")
APP_DIR = Path(__file__).resolve().parent
WEBHOOK_SECRET_VALID = bool(WEBHOOK_SECRET and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", WEBHOOK_SECRET))

# AI provider configuration. Prefer AI_API_KEY; keep GROQ_API_KEY as a
# backwards-compatible alias for existing Render deployments.
AI_API_KEY = (os.getenv("AI_API_KEY") or os.getenv("GROQ_API_KEY") or "").strip()
AI_API_BASE_URL = (os.getenv("AI_API_BASE_URL") or "https://api.groq.com/openai/v1").rstrip("/")
_configured_ai_model = (os.getenv("AI_MODEL") or "openai/gpt-oss-120b").strip()
# Groq retired llama-3.3-70b-versatile on 2026-08-16; override stale env values.
AI_MODEL = "openai/gpt-oss-120b" if _configured_ai_model == "llama-3.3-70b-versatile" else _configured_ai_model
AI_USAGE_LIMIT = max(1, int(os.getenv("AI_USAGE_LIMIT") or "12"))
AI_USAGE_WINDOW = 3600


TERMS_TEXT = (
    "📄 <b>Условия AI Uzbekistan VIP</b>\n\n"
    f"• Стоимость доступа: <b>{VIP_PRICE_STARS} Telegram Stars</b> — разовый платёж.\n"
    "• Автоматического продления и повторного списания нет.\n"
    "• После подтверждения оплаты бот отправляет персональную одноразовую ссылку. "
    "Срок действия ссылки — 7 дней.\n"
    "• Не передавайте приглашение другим людям.\n"
    "• Если оплата прошла, но доступ не пришёл, используйте /paysupport.\n"
    "• Покупка цифрового доступа оплачивается в Telegram Stars.\n\n"
    "Нажимая «Принимаю условия и продолжить», вы подтверждаете, "
    "что ознакомились с условиями покупки."
)

class PostgresAdapter:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, params=()):
        return self.connection.execute(query.replace("?", "%s"), params)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()
        self.close()
        return False

def db_connect():
    if DATABASE_URL:
        import psycopg
        from psycopg.rows import dict_row
        connection = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        return PostgresAdapter(connection)
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DATABASE_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

from contextlib import contextmanager

@contextmanager
def db_session():
    conn = db_connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with db_session() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                charge_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL,
                invite_link TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS ai_usage (
                user_id TEXT PRIMARY KEY,
                window_start BIGINT NOT NULL,
                used INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS funnel_events (
                user_id TEXT NOT NULL,
                event TEXT NOT NULL,
                created_at BIGINT NOT NULL,
                source TEXT NOT NULL DEFAULT 'direct',
                PRIMARY KEY (user_id, event)
            )
        """)

init_db()

def reserve_ai_request(user_id, now=None):
    """Reserve one request in a fixed UTC hour, shared by all service instances."""
    now = int(time.time()) if now is None else int(now)
    window = now - now % AI_USAGE_WINDOW
    with db_session() as conn:
        row = conn.execute("""
            INSERT INTO ai_usage (user_id, window_start, used) VALUES (?, ?, 1)
            ON CONFLICT(user_id) DO UPDATE SET
                window_start=excluded.window_start,
                used=CASE WHEN ai_usage.window_start = excluded.window_start
                          THEN ai_usage.used + 1 ELSE 1 END
            WHERE ai_usage.window_start <> excluded.window_start OR ai_usage.used < ?
            RETURNING used
        """, (str(user_id), window, AI_USAGE_LIMIT)).fetchone()
        return None if row is None else AI_USAGE_LIMIT - row["used"]


def record_funnel_event(user_id, event, source="direct"):
    with db_session() as conn:
        conn.execute("""
            INSERT INTO funnel_events (user_id, event, created_at, source) VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, event) DO NOTHING
        """, (str(user_id), event, int(time.time()), source))


def funnel_stats():
    with db_session() as conn:
        starts = conn.execute("SELECT COUNT(*) AS count FROM funnel_events WHERE event = 'start'").fetchone()["count"]
        invoices = conn.execute("SELECT COUNT(*) AS count FROM funnel_events WHERE event = 'invoice'").fetchone()["count"]
        buyers = conn.execute("""
            SELECT COUNT(DISTINCT f.user_id) AS count FROM funnel_events f
            JOIN payments p ON CAST(p.user_id AS TEXT) = f.user_id
            WHERE f.event = 'start' AND p.created_at >= f.created_at
              AND p.status IN ('delivered', 'refunded')
        """).fetchone()["count"]
        return starts, invoices, buyers


def funnel_sources():
    with db_session() as conn:
        rows = conn.execute("""
            SELECT f.source, COUNT(*) AS starts,
                SUM(CASE WHEN EXISTS (
                    SELECT 1 FROM payments p
                    WHERE CAST(p.user_id AS TEXT) = f.user_id
                      AND p.created_at >= f.created_at
                      AND p.status IN ('delivered', 'refunded')
                ) THEN 1 ELSE 0 END) AS buyers
            FROM funnel_events f WHERE f.event = 'start'
            GROUP BY f.source ORDER BY starts DESC, f.source LIMIT 5
        """).fetchall()
        return [dict(row) for row in rows]


def payment_stats():
    with db_session() as conn:
        row = conn.execute("""
            SELECT COUNT(*) AS orders, COALESCE(SUM(amount), 0) AS stars
            FROM payments WHERE status = 'delivered'
        """).fetchone()
        today = int(time.time()) - 86400
        recent = conn.execute("""
            SELECT COUNT(*) AS orders, COALESCE(SUM(amount), 0) AS stars
            FROM payments WHERE status = 'delivered' AND updated_at >= ?
        """, (today,)).fetchone()
        return dict(row), dict(recent)

def payment_record(charge_id):
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM payments WHERE charge_id = ?", (charge_id,)
        ).fetchone()
        return dict(row) if row else None

def save_payment(charge_id, user_id, amount, currency, status, invite_link=None):
    now = int(time.time())
    with db_session() as conn:
        conn.execute("""
            INSERT INTO payments
                (charge_id, user_id, amount, currency, status, invite_link, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(charge_id) DO UPDATE SET
                status=excluded.status,
                invite_link=COALESCE(excluded.invite_link, payments.invite_link),
                updated_at=excluded.updated_at
        """, (charge_id, user_id, amount, currency, status, invite_link, now, now))

def tg(method, **payload):
    if not BOT_TOKEN:
        return {"ok": False, "description": "TELEGRAM_BOT_TOKEN is not configured"}
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            json=payload,
            timeout=15,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        print(f"[telegram] {method}: {type(exc).__name__}")
        return {"ok": False, "description": "Telegram API request failed"}
    if not data.get("ok"):
        print(f"[telegram] {method}: {data.get('description', 'unknown error')}")
    return data

def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg("sendMessage", **payload)

def send_invoice(chat_id):
    return tg(
        "sendInvoice",
        chat_id=chat_id,
        title="AI Uzbekistan VIP",
        description="Закрытый клуб: практические AI-гайды, инструменты и разборы.",
        payload=INVOICE_PAYLOAD,
        provider_token="",
        currency="XTR",
        prices=[{"label": "AI Uzbekistan VIP", "amount": VIP_PRICE_STARS}],
        start_parameter="ai_uz_vip",
    )

def miniapp_url():
    configured = (os.getenv("MINI_APP_URL") or "").strip()
    base_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    return configured or (f"{base_url}/miniapp" if base_url else "")

def terms_keyboard():
    rows = []
    app_url = miniapp_url()
    if app_url.startswith("https://"):
        rows.append([{"text": "💻 Открыть AI Uzbekistan Mini App", "web_app": {"url": app_url}}])
    rows.append([{
        "text": "✅ Принимаю условия и продолжить",
        "callback_data": "accept_vip_terms"
    }])
    return {"inline_keyboard": rows}

def create_invite_link():
    if not VIP_CHANNEL_ID:
        return None
    data = tg(
        "createChatInviteLink",
        chat_id=VIP_CHANNEL_ID,
        member_limit=1,
        expire_date=int(time.time()) + INVITE_LIFETIME,
        name="AI Uzbekistan VIP purchase",
    )
    return (data.get("result") or {}).get("invite_link")

def notify_admin(text):
    print(f"[admin] {text}")
    if ADMIN_CHAT_ID:
        send_message(ADMIN_CHAT_ID, text)

def handle_successful_payment(message, payment):
    if payment.get("invoice_payload") != INVOICE_PAYLOAD:
        raise ValueError("Unexpected invoice payload")
    if payment.get("currency") != "XTR" or payment.get("total_amount") != VIP_PRICE_STARS:
        raise ValueError("Payment currency or amount mismatch")
    charge_id = payment.get("telegram_payment_charge_id")
    if not charge_id:
        raise ValueError("Missing Telegram payment charge ID")

    chat_id = message["chat"]["id"]
    user_id = (message.get("from") or {}).get("id", chat_id)
    amount = int(payment["total_amount"])
    currency = payment["currency"]
    previous = payment_record(charge_id)
    if previous and previous["status"] == "delivered":
        return

    link = previous.get("invite_link") if previous else None
    if not link:
        link = create_invite_link()
        if not link:
            save_payment(charge_id, user_id, amount, currency, "retry", None)
            notify_admin(f"⚠️ Не удалось создать VIP-ссылку. user_id={user_id}; charge_id={charge_id}")
            raise RuntimeError("Could not create VIP invite link")

    # Сохраняем ссылку до отправки: повторный webhook использует ту же ссылку.
    save_payment(charge_id, user_id, amount, currency, "link_created", link)
    result = send_message(
        chat_id,
        "🎉 <b>Оплата прошла успешно!</b>\n\n"
        "Добро пожаловать в AI Uzbekistan VIP. Ваша персональная одноразовая ссылка "
        f"(действует 7 дней):\n\n{link}\n\n"
        f"ID платежа: <code>{charge_id}</code>\n"
        "Если возникнет проблема, отправьте /paysupport.",
    )
    if not result.get("ok"):
        raise RuntimeError("Could not deliver VIP invite link to buyer")

    save_payment(charge_id, user_id, amount, currency, "delivered", link)
    notify_admin(f"✅ VIP-доступ выдан. user_id={user_id}; сумма={amount} XTR; charge_id={charge_id}")

def handle_update(update):
    callback = update.get("callback_query")
    if callback:
        callback_id = callback["id"]
        data = callback.get("data")
        chat = (callback.get("message") or {}).get("chat") or {}
        tg("answerCallbackQuery", callback_query_id=callback_id)
        if data == "accept_vip_terms" and chat.get("id"):
            if not DATABASE_URL:
                send_message(chat["id"], "Приём оплат временно приостановлен: подключаем защищённое хранилище платежей. Пожалуйста, вернитесь позже.")
                return
            result = send_invoice(chat["id"])
            if not result.get("ok"):
                send_message(chat["id"], "Не удалось выставить счёт. Попробуйте позже или используйте /paysupport.")
            else:
                record_funnel_event(chat["id"], "invoice")
        return

    query = update.get("pre_checkout_query")
    if query:
        valid = (
            query.get("invoice_payload") == INVOICE_PAYLOAD
            and query.get("currency") == "XTR"
            and query.get("total_amount") == VIP_PRICE_STARS
            and bool(BOT_TOKEN and VIP_CHANNEL_ID and WEBHOOK_SECRET_VALID and DATABASE_URL)
        )
        if valid:
            result = tg("answerPreCheckoutQuery", pre_checkout_query_id=query["id"], ok=True)
        else:
            result = tg(
                "answerPreCheckoutQuery",
                pre_checkout_query_id=query["id"],
                ok=False,
                error_message="Не удалось проверить заказ. Напишите /paysupport.",
            )
        if not result.get("ok"):
            raise RuntimeError("Could not answer pre-checkout query")
        return

    message = update.get("message")
    if not message:
        return
    payment = message.get("successful_payment")
    if payment:
        handle_successful_payment(message, payment)
        return

    if (message.get("chat") or {}).get("type") != "private":
        return
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    command = text.split()[0].split("@")[0].lower() if text else ""

    if command == "/start":
        parts = text.split(maxsplit=1)
        source = parts[1] if len(parts) > 1 and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parts[1]) else "direct"
        record_funnel_event(chat_id, "start", source)
        send_message(
            chat_id,
            "Привет! Добро пожаловать в <b>AI Uzbekistan</b> 🇺🇿\n\n"
            "В открытом канале — бесплатные новости. В VIP — практические инструкции, "
            "подборки AI-инструментов и разборы для работы и бизнеса.\n\n"
            "Перед оплатой ознакомьтесь с условиями ниже.\n\n"
            + TERMS_TEXT,
            terms_keyboard(),
        )
    elif command == "/terms":
        send_message(chat_id, TERMS_TEXT, terms_keyboard())
    elif command in ("/paysupport", "/support"):
        send_message(
            chat_id,
            "По вопросам оплаты, доступа и возврата Stars напишите "
            f"{SUPPORT_CONTACT}. Укажите дату покупки и номер платежа, если он есть.\n\n"
            "Telegram не обрабатывает обращения по покупкам вместо продавца.",
        )
    elif command == "/help":
        send_message(chat_id, "Команды: /start — начать; /terms — условия; /paysupport — помощь с оплатой.")
    elif command == "/id":
        send_message(chat_id, f"Ваш Telegram ID: <code>{chat_id}</code>")
    elif command == "/stats":
        if not ADMIN_CHAT_ID or str(chat_id) != str(ADMIN_CHAT_ID):
            send_message(chat_id, "Команда доступна только администратору.")
        else:
            total, recent = payment_stats()
            starts, invoices, buyers = funnel_stats()
            conversion = f"{buyers / starts * 100:.1f}%" if starts else "н/д"
            sources = "\n".join(
                f"{row['source']}: {row['starts']} запусков / {row['buyers']} оплатили"
                for row in funnel_sources()
            ) or "Нет данных"
            send_message(
                chat_id,
                "📊 <b>AI Uzbekistan VIP — статистика</b>\n\n"
                f"Успешных оплат всего: <b>{total['orders']}</b>\n"
                f"Получено Stars всего: <b>{total['stars']}</b>\n\n"
                f"За последние 24 часа: <b>{recent['orders']}</b> оплат / <b>{recent['stars']}</b> Stars\n\n"
                f"Воронка с момента включения учёта (уникальные пользователи):\n"
                f"Запустили бота: <b>{starts}</b>\nПолучили счёт: <b>{invoices}</b>\n"
                f"Оплатили после запуска: <b>{buyers}</b>\nКонверсия: <b>{conversion}</b>\n\n"
                f"Источники первого запуска:\n{sources}",
            )

    elif command == "/refund":
        if not ADMIN_CHAT_ID or str(chat_id) != str(ADMIN_CHAT_ID):
            send_message(chat_id, "Команда доступна только администратору.")
        elif len(text.split()) != 2:
            send_message(chat_id, "Формат: /refund TELEGRAM_PAYMENT_CHARGE_ID")
        else:
            charge_id = text.split(maxsplit=1)[1].strip()
            record = payment_record(charge_id)
            if not record or record["status"] != "delivered":
                send_message(chat_id, "Платёж не найден или уже не имеет статуса успешной выдачи.")
            else:
                refund = tg(
                    "refundStarPayment",
                    user_id=record["user_id"],
                    telegram_payment_charge_id=charge_id,
                )
                if refund.get("ok"):
                    invite_revoked = True
                    if record.get("invite_link"):
                        revoke = tg(
                            "revokeChatInviteLink",
                            chat_id=VIP_CHANNEL_ID,
                            invite_link=record["invite_link"],
                        )
                        invite_revoked = bool(revoke.get("ok"))
                    removed = tg(
                        "banChatMember",
                        chat_id=VIP_CHANNEL_ID,
                        user_id=record["user_id"],
                    )
                    save_payment(charge_id, record["user_id"], record["amount"], record["currency"], "refunded", record["invite_link"])
                    if not invite_revoked or not removed.get("ok"):
                        send_message(chat_id, "⚠️ Возврат Stars выполнен, но проверьте вручную отзыв ссылки и удаление пользователя из VIP.")
                    else:
                        send_message(chat_id, "✅ Возврат Stars выполнен, ссылка отозвана, пользователь удалён из VIP.")
                else:
                    send_message(chat_id, "Не удалось выполнить возврат: " + str(refund.get("description", "ошибка Telegram API")))

@app.on_event("startup")
async def register_telegram_webhook():
    # Make the Mini App available from the bot's persistent menu.
    app_url = miniapp_url()
    if BOT_TOKEN and app_url.startswith("https://"):
        menu = await run_in_threadpool(
            tg,
            "setChatMenuButton",
            menu_button={
                "type": "web_app",
                "text": "AI Uzbekistan",
                "web_app": {"url": app_url},
            },
        )
        print("[startup] Mini App menu button registered" if menu.get("ok") else
              f"[startup] Mini App menu button failed: {menu.get('description')}")
    # Render exposes the public service URL automatically. Re-register on each
    # start so cold starts/redeploys do not leave Telegram pointing at an old URL.
    base_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not (BOT_TOKEN and VIP_CHANNEL_ID and WEBHOOK_SECRET_VALID and DATABASE_URL and base_url):
        print("[startup] webhook not registered: check bot secrets and RENDER_EXTERNAL_URL")
        return
    result = await run_in_threadpool(
        tg,
        "setWebhook",
        url=f"{base_url}/webhook",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=["message", "callback_query", "pre_checkout_query"],
        drop_pending_updates=False,
    )
    if result.get("ok"):
        print("[startup] Telegram webhook registered")
    else:
        print(f"[startup] Telegram webhook registration failed: {result.get('description')}")

@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    configured = bool(BOT_TOKEN and VIP_CHANNEL_ID and WEBHOOK_SECRET_VALID and DATABASE_URL)
    return {
        "service": "AI Uzbekistan VIP Bot",
        "status": "ready" if configured else "configuration_required",
        "payments_database": "postgresql" if DATABASE_URL else "not_configured",
    }

@app.get("/health")
async def health():
    return await root()

@app.get("/miniapp")
@app.get("/miniapp.html")
async def miniapp():
    return FileResponse(APP_DIR / "miniapp.html", media_type="text/html")

@app.get("/academy")
@app.get("/academy.html")
async def academy():
    return FileResponse(APP_DIR / "academy.html", media_type="text/html")

@app.get("/api/news")
async def api_news():
    try:
        import json
        with (APP_DIR / "news.json").open("r", encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, list):
            raise ValueError("news.json must contain a list")
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except (OSError, ValueError) as exc:
        return JSONResponse(
            {"error": "News feed is temporarily unavailable", "detail": str(exc)},
            status_code=503,
        )


def verify_telegram_init_data(init_data):
    if not BOT_TOKEN or not init_data or len(init_data) > 4096:
        return None
    try:
        values = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = values.pop("hash", "")
        auth_date = int(values.get("auth_date", "0"))
        if not received_hash or abs(int(time.time()) - auth_date) > 86400:
            return None
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        user = json.loads(values.get("user", "{}"))
        return user if isinstance(user, dict) and user.get("id") else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


@app.get("/api/features")
async def api_features():
    print(f"[ai-config] endpoint=features pid={os.getpid()} key_present={bool(AI_API_KEY)} model={AI_MODEL}")
    return {
        "assistant_available": bool(AI_API_KEY),
        "assistant_status": "configured" if AI_API_KEY else "missing_key",
        "assistant_model": AI_MODEL if AI_API_KEY else None,
        "free_requests_per_hour": AI_USAGE_LIMIT,
        "modules": ["news", "academy", "assistant", "business", "tools", "ideas"],
    }

def conversation_messages(history):
    """Keep a short conversation context for the assistant."""
    if not isinstance(history, list):
        return []
    messages = []
    for item in history[-6:]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            continue
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            messages.append({"role": item["role"], "content": content.strip()[:4000]})
    return messages


@app.post("/api/assistant")
async def ai_assistant(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"detail": "Некорректный запрос."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"detail": "Некорректный запрос."}, status_code=400)
    user = verify_telegram_init_data(str(payload.get("init_data") or ""))
    if not user:
        return JSONResponse({"detail": "Открой AI Assistant через Telegram Mini App, чтобы подтвердить профиль."}, status_code=401)
    prompt = str(payload.get("message") or "").strip()
    if len(prompt) < 2 or len(prompt) > 4000:
        return JSONResponse({"detail": "Сообщение должно содержать от 2 до 4000 символов."}, status_code=400)
    if not AI_API_KEY:
        print(f"[ai-config] endpoint=assistant pid={os.getpid()} key_present=False; returning missing-key response")
        return JSONResponse({
            "detail": "AI-помощник подготовлен, но ещё не подключён. Администратору нужно добавить AI_API_KEY в настройки Render."
        }, status_code=503)
    remaining = await run_in_threadpool(reserve_ai_request, str(user["id"]))
    if remaining is None:
        return JSONResponse({"detail": "Бесплатный лимит на этот час исчерпан. Попробуй позже."}, status_code=429)
    messages = [
        {"role": "system", "content": "Ты AI Uzbekistan Assistant — полезный, честный AI-помощник для людей и малого бизнеса в Узбекистане. Отвечай на языке пользователя (русский или узбекский), структурно и практично. Не выдумывай факты, цены, законы или ссылки. Если вопрос требует актуальных данных, прямо скажи, что нужно проверить источник. Не проси пароли, коды подтверждения или платёжные данные."},
    ]
    messages.extend(conversation_messages(payload.get("history")))
    messages.append({"role": "user", "content": prompt})
    try:
        response = await run_in_threadpool(
            requests.post,
            f"{AI_API_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {AI_API_KEY}", "Content-Type": "application/json"},
            json={"model": AI_MODEL, "messages": messages, "temperature": 0.4, "max_tokens": 1200},
            timeout=35,
        )
        response.raise_for_status()
        data = response.json()
        answer = data["choices"][0]["message"]["content"].strip()
        if not answer:
            raise ValueError("Empty AI response")
        return {"ok": True, "answer": answer, "remaining_this_hour": remaining}
    except requests.Timeout:
        print("[ai] provider timeout after 35s")
        return JSONResponse({"detail": "AI отвечает дольше обычного. Попробуй ещё раз."}, status_code=504)
    except requests.HTTPError as exc:
        response = exc.response
        status = response.status_code if response is not None else None
        provider_error = "unknown"
        if response is not None:
            try:
                error_data = response.json().get("error", {})
                if isinstance(error_data, dict):
                    provider_error = str(error_data.get("code") or error_data.get("type") or "http_error")[:80]
                else:
                    provider_error = "http_error"
            except (ValueError, AttributeError):
                provider_error = "non_json_http_error"
        print(f"[ai] provider http_error status={status} code={provider_error}")
        return JSONResponse({"detail": "Не удалось получить ответ от AI-провайдера. Попробуй позже."}, status_code=502)
    except requests.RequestException as exc:
        print(f"[ai] provider network_error type={type(exc).__name__}")
        return JSONResponse({"detail": "Не удалось получить ответ от AI-провайдера. Попробуй позже."}, status_code=502)
    except (ValueError, KeyError, IndexError) as exc:
        print(f"[ai] provider response_error type={type(exc).__name__}")
        return JSONResponse({"detail": "Не удалось получить ответ от AI-провайдера. Попробуй позже."}, status_code=502)

@app.post("/api/suggest")
async def submit_suggestion(request: Request):
    if not ADMIN_CHAT_ID:
        return JSONResponse({"detail": "Редакционный inbox пока не настроен."}, status_code=503)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"detail": "Некорректный запрос."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"detail": "Некорректный запрос."}, status_code=400)
    user = verify_telegram_init_data(str(payload.get("init_data") or ""))
    if not user:
        return JSONResponse({"detail": "Не удалось подтвердить Telegram-профиль. Перезапусти Mini App."}, status_code=401)
    idea_type = str(payload.get("type") or "Предложение")[:80]
    message = str(payload.get("message") or "").strip()
    contact = str(payload.get("contact") or "").strip()[:100]
    if len(message) < 8 or len(message) > 1200:
        return JSONResponse({"detail": "Текст должен содержать от 8 до 1200 символов."}, status_code=400)
    first = str(user.get("first_name") or "")[:80]
    username = str(user.get("username") or "")[:80]
    user_id = str(user.get("id"))
    safe = lambda value: (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    report = (
        "💡 <b>Новое предложение AI Uzbekistan</b>\\n\\n"
        f"<b>Тип:</b> {safe(idea_type)}\\n"
        f"<b>От:</b> {safe(first)} (@{safe(username) if username else 'без username'})\\n"
        f"<b>Telegram ID:</b> <code>{safe(user_id)}</code>\\n"
        f"<b>Контакт:</b> {safe(contact or 'не указан')}\\n\\n"
        f"<b>Идея:</b>\\n{safe(message)}"
    )
    sent = await run_in_threadpool(send_message, ADMIN_CHAT_ID, report)
    if not sent.get("ok"):
        return JSONResponse({"detail": "Не удалось доставить предложение редакции. Попробуй позже."}, status_code=502)
    return {"ok": True}

@app.post("/webhook")
async def telegram_webhook(request: Request):
    if not (BOT_TOKEN and VIP_CHANNEL_ID and WEBHOOK_SECRET_VALID and DATABASE_URL):
        return Response(content="Bot configuration is incomplete", status_code=503)
    received = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(received, WEBHOOK_SECRET):
        return Response(status_code=403)
    try:
        update = await request.json()
        await run_in_threadpool(handle_update, update)
    except Exception as exc:
        print(f"[webhook] processing failed: {type(exc).__name__}: {exc}")
        # Ненулевой ответ позволяет Telegram повторить доставку update.
        return Response(status_code=500)
    return Response(status_code=200)
