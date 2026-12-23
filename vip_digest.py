"""Daily practical AI guide for the private AI Uzbekistan VIP Telegram channel.

Runs from GitHub Actions. Publishes at most one bilingual, practical guide per
Tashkent calendar day. State is committed to the repository by the workflow.
"""
import html
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from openai import OpenAI

MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
STATE_PATH = Path("vip_posted.json")
TIMEZONE = ZoneInfo("Asia/Tashkent")


def today_key():
    return datetime.now(TIMEZONE).date().isoformat()


def generate_guide(client):
    prompt = """
Ты — редактор практического закрытого клуба AI Uzbekistan для предпринимателей,
специалистов и малого бизнеса Узбекистана. Подготовь ОДИН самостоятельный
практический мини-гайд на русском и узбекском (латиница).

Тема должна быть прикладной: продажи, маркетинг, клиентская поддержка,
документы, таблицы, контент, обучение или автоматизация повседневной работы.
Чередуй темы; не повторяй банальные советы. Дай конкретный сценарий, 3–5
последовательных шагов и готовый промпт, который можно скопировать.

Не выдумывай статистику, цены, новости, функции конкретных сервисов или
юридические требования. Не обещай доход. Если инструмент не обязателен,
используй нейтральное обозначение «ИИ-ассистент».

Верни только JSON с четырьмя непустыми строковыми полями:
title_uz, body_uz, title_ru, body_ru.
В body включи шаги и готовый промпт. Не используй HTML и Markdown-таблицы.
Каждая языковая версия должна быть полезной сама по себе, объём до 1800
символов. Не упоминай, что текст создан ИИ.
"""
    fields = ("title_uz", "body_uz", "title_ru", "body_ru")
    for attempt in range(2):
        hint = "\nСократи текст и верни корректный JSON." if attempt else ""
        response = client.chat.completions.create(
            model=MODEL,
            messages=[{"role": "user", "content": prompt + hint}],
            temperature=0.7,
            response_format={"type": "json_object"},
        )
        try:
            data = json.loads(response.choices[0].message.content or "{}")
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            for field in fields:
                if not isinstance(data.get(field), str) or not data[field].strip():
                    raise ValueError(f"Missing or empty field: {field}")
                limit = 100 if field.startswith("title_") else 1750
                if len(data[field].strip().encode("utf-16-le")) // 2 > limit:
                    raise ValueError(f"Field too long: {field}")
            return {field: data[field].strip() for field in fields}
        except ValueError as exc:
            print(f"Invalid guide, attempt {attempt + 1}/2: {exc}")
    raise ValueError("Could not generate a valid VIP guide")


def telegram_send(token, channel_id, text):
    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            "chat_id": channel_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        },
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(result.get("description", "Telegram sendMessage failed"))


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    channel_id = os.getenv("VIP_CHANNEL_ID")
    api_key = os.getenv("GROQ_API_KEY")
    missing = [name for name, value in (
        ("TELEGRAM_BOT_TOKEN", token),
        ("VIP_CHANNEL_ID", channel_id),
        ("GROQ_API_KEY", api_key),
    ) if not value]
    if missing:
        print("Missing environment variables: " + ", ".join(missing))
        return 1

    today = today_key()
    state = {}
    if STATE_PATH.exists():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
    if state.get("last_post_date") == today:
        print(f"VIP guide already published for {today}; skipping.")
        return 0

    client = OpenAI(api_key=api_key, base_url="https://api.groq.com/openai/v1")
    guide = generate_guide(client)
    message = (
        "💎 <b>AI Uzbekistan VIP — практический разбор</b>\n\n"
        f"🇺🇿 <b>{html.escape(guide['title_uz'])}</b>\n\n"
        f"{html.escape(guide['body_uz'])}\n\n"
        "━━━━━━━━━━\n\n"
        f"🇷🇺 <b>{html.escape(guide['title_ru'])}</b>\n\n"
        f"{html.escape(guide['body_ru'])}"
    )
    telegram_send(token, channel_id, message)

    state = {"last_post_date": today, "published_at": datetime.now(TIMEZONE).isoformat()}
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"VIP guide published successfully for {today}.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"VIP automation failed: {type(exc).__name__}: {exc}")
        sys.exit(1)
