# AI Uzbekistan

Telegram-платформа с новостями, практической академией, Mini App и VIP-каналом.

## Компоненты

- `bot.py` — FastAPI, Telegram-бот, платежи Stars и API Mini App.
- `miniapp.html` — новости, AI-помощник, бизнес-шаблоны и предложения редакции.
- `index.html`, `academy.html` — публичный сайт и уроки.
- `automation_v2.py` — публикация новостей из RSS.
- `vip_digest.py` — ежедневный практический VIP-гайд.
- `news.json`, `posted.json`, `vip_posted.json` — архив и состояние публикаций.

## Локальная проверка

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m compileall -q bot.py automation_v2.py vip_digest.py tests
```

Для локального просмотра API можно запустить `uvicorn bot:app --reload`.
Маршруты `/miniapp`, `/academy`, `/api/news` и `/health` обслуживаются FastAPI.
Публичный `index.html` размещается отдельно как статический сайт.

Лимит AI хранится в базе приложения и обновляется каждый час UTC.
Попытки обращения к провайдеру учитываются независимо от результата.
Для нескольких экземпляров приложения нужна общая PostgreSQL-база.

## Публикации

Новостной workflow запускается каждые шесть часов. VIP-гайд запускается
ежедневно в 00:30 UTC отдельным workflow. Оба поддерживают ручной запуск.
Для публикаций используются переменные, перечисленные в workflow и
`.env.example`. Ручной запуск отправляет материалы в соответствующий Telegram-канал.

## VIP

Бот выставляет разовый счёт в Stars. После оплаты он выдаёт приглашение
с ограниченным сроком действия ссылки. Срок самой ссылки и срок членства
в канале различаются. Порядок проверки платежей и запуска описан в
`DEPLOYMENT_CHECKLIST.md`.

Команда `/stats` показывает воронку с момента включения учёта. Для атрибуции
используйте ссылки вида `https://t.me/ai_uzbekistan_vip_bot?start=community`.
Источник сохраняется при первом запуске бота пользователем.
