# Alt & Meme Pulse — Telegram Mini App + Алерты по чатам

Бесплатный асинхронный монитор фьючерсов на **альткоины и мемкоины** (**Bybit Linear** + **Binance USDS-M Futures**) с двумя режимами работы одновременно:
1. **Telegram Mini App (красивая интерактивная панель)** — 5 кнопок по каждой метрике (**Всплески**, **Открытый интерес**, **Ликвидации**, **Объем**, **CVD**), фильтр `Все / Мемы / Альты`, поиск, графики и карточка каждой монеты.
2. **Авто-уведомления в разные Telegram-чаты / топики** — раздельный роутинг по `TG_CHAT_*` и `TG_THREAD_*`.

---

## Что отслеживается (без крупных монет вроде BTC/ETH/SOL)

В режиме по умолчанию `COINS_MODE=alts`:
- Исключены мейджоры (`BTCUSDT`, `ETHUSDT`, `BNBUSDT`, `SOLUSDT`, `XRPUSDT`, `ADAUSDT`, `TRXUSDT`, `LTCUSDT`, `BCHUSDT`) и стейблкоины.
- Автоматически выбираются активные и волатильные **мемкоины** (`1000PEPEUSDT`, `WIFUSDT`, `DOGEUSDT`, `1000BONKUSDT`, `POPCATUSDT`, `PNUTUSDT`, `FARTCOINUSDT` и др.) и **альткоины** с оборотом от `$5M`/сутки.
- Можно переключить `COINS_MODE=memes` (только мемкоины) или задать свой список `ONLY_SYMBOLS`.
- Все пороги откалиброваны под альткоины и мемкоины (например, ликвидации от `$5K`, каскады от `$40K`, 1м объем от `$35K`, 1м CVD от `$20K`).

---

## Как открыть Mini App в Telegram

1. Разверните сервис на бесплатном хостинге с HTTPS (Render, Hugging Face Spaces или Koyeb — см. ниже).
2. На **Render** URL подхватится автоматически (`RENDER_EXTERNAL_URL`), либо укажите свой адрес в `WEBAPP_URL=https://...`.
3. Бот автоматически установит кнопку меню **«Дашборд»** в личном чате с ботом и будет присылать кнопку **«📊 Открыть Mini App»** по командам `/start` или `/app`.

Посмотреть Mini App локально можно сразу в браузере по адресу `http://localhost:8080/`.

---

## Настройка отдельных чатов для уведомлений

1. Создайте бота у [@BotFather](https://t.me/BotFather) и скопируйте `TG_BOT_TOKEN`.
2. Добавьте бота администратором в нужные чаты/каналы (или в супергруппу с темами).
3. Напишите в каждом чате/ветке команду `/chatid` — бот вернет `chat_id` и `thread_id`.
4. Впишите их в переменные окружения (`TG_CHAT_OI`, `TG_CHAT_LIQUIDATIONS`, `TG_CHAT_VOLUME`, `TG_CHAT_CVD`, `TG_CHAT_SPIKES`).

---

## Бесплатный запуск на сервере 24/7 (без вашего ПК)

> **Важно про регион:** Binance и Bybit блокируют US IP (`HTTP 451 / 403`). Выбирайте **Европу (Frankfurt / EU)**.

### Вариант 1: Render (Frankfurt) + бесплатный пингер
1. Загрузите папку проекта в репозиторий на **GitHub** (можно через *Add file → Upload files* прямо на сайте GitHub).
2. На [Render](https://render.com) выберите **New + → Blueprint** (или **Web Service** с `Docker`, регион `Frankfurt`, план `Free`). Файл [render.yaml](render.yaml) уже настроен.
3. Укажите переменные (`TG_BOT_TOKEN`, `TG_CHAT_*`).
4. На [cron-job.org](https://cron-job.org) или [UptimeRobot](https://uptimerobot.com) добавьте HTTP-пинг на `https://ваш-сервис.onrender.com/health` каждые **5–10 минут** — бесплатный контейнер (750 часов/мес) не будет засыпать, а HTTPS-ссылка сразу заработает как Telegram Mini App.

### Вариант 2: Hugging Face Spaces (Docker, без привязки карты)
1. Создайте Docker Space на [huggingface.co/spaces](https://huggingface.co/spaces).
2. Загрузите файлы, в **Variables and secrets** задайте `TG_BOT_TOKEN`, `TG_CHAT_*`, `PORT=7860` и `WEBAPP_URL=https://<user>-<space>.hf.space`.
3. Добавьте пинг `https://<user>-<space>.hf.space/health` раз в 10–15 минут.

### Вариант 3: Koyeb (Frankfurt) или бесплатный VPS (Oracle Cloud Always Free)
```bash
cp .env.example .env
docker build -t crypto-alerts .
docker run -d --name crypto-alerts --restart unless-stopped --env-file .env -p 8080:8080 crypto-alerts
```

---

## Локальный запуск для проверки Mini App

```bash
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
$env:PYTHONPATH="src"; python -m crypto_alerts
```

Откройте в браузере: `http://localhost:8080/`
