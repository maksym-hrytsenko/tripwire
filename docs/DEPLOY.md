# Деплой

Потрібно: Linux-сервер (1 vCPU, 512 МБ–1 ГБ RAM), вихідний доступ в інтернет. Вхідні порти не потрібні: бот отримує оновлення через long polling.

## Підготовка (спільна для обох способів)

1. Створіть бота за [BOTFATHER.md](BOTFATHER.md), збережіть токен.
2. Дізнайтеся свій Telegram ID: напишіть боту @userinfobot, він відповість числом.
3. На сервері:

```bash
git clone https://github.com/maksym-hrytsenko/tripwire.git /opt/tripwire
cd /opt/tripwire
cp .env.example .env && chmod 600 .env
cp config/profile.example.toml config/profile.toml
nano .env                       # TELEGRAM_BOT_TOKEN, TELEGRAM_OWNER_ID, за бажання ANTHROPIC_API_KEY, FINNHUB_API_KEY
nano config/profile.toml        # ваші активи, ключові слова, тихі години
```

## Спосіб 1: Docker (рекомендовано)

```bash
mkdir -p data
docker compose up -d --build
docker compose logs -f          # має з'явитися "tripwire started"
```

Оновлення: `git pull && docker compose up -d --build`. Дані в `./data` зберігаються.

Контейнер працює від непривілейованого користувача, обмежений 256 МБ і 0.5 CPU, перезапускається автоматично, логи ротуються (5 × 10 МБ). Docker сам перевіряє здоров'я командою `tripwire healthcheck`.

## Спосіб 2: systemd

```bash
sudo useradd --system --home /opt/tripwire --shell /usr/sbin/nologin tripwire
cd /opt/tripwire
python3 -m venv .venv && .venv/bin/pip install .
mkdir -p data && sudo chown -R tripwire:tripwire /opt/tripwire
sudo cp deploy/tripwire.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tripwire
journalctl -u tripwire -f
```

Потрібен Python ≥ 3.11. Оновлення: `git pull && .venv/bin/pip install . && sudo systemctl restart tripwire`.

## Змінні середовища

| Змінна | Обов'язкова | За замовчуванням | Опис |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | так | – | токен від BotFather |
| `TELEGRAM_OWNER_ID` | так | – | ваш числовий Telegram ID; бот відповідає лише йому |
| `ANTHROPIC_API_KEY` | ні | – | ключ Claude API; без нього лише правила |
| `LLM_MODEL` | ні | `claude-opus-5-5` | або `claude-sonnet-5-5`, `claude-haiku-5-5` ([COSTS.md](COSTS.md)) |
| `LLM_EFFORT` | ні | `low` | глибина міркування моделі |
| `AI_ENABLED` | ні | `true` | глобальний вимикач ШІ |
| `AI_DAILY_BUDGET_USD` | ні | `2` | денна стеля витрат на ШІ |
| `AI_MIN_RULE_SCORE` | ні | `30` | мінімальна оцінка правил для виклику ШІ |
| `FINNHUB_API_KEY` | ні | – | безкоштовний ключ finnhub.io |
| `TZ_NAME` | ні | `Europe/Kyiv` | часовий пояс для тихих годин і часу в повідомленнях |
| `DATA_DIR` | ні | `data` | тека з базою SQLite |
| `SOURCES_FILE` / `PROFILE_FILE` / `RULES_FILE` | ні | `config/…` | шляхи до конфігурацій |
| `MAX_ITEM_AGE_MINUTES` | ні | `180` | старіші новини не надсилаються |
| `HTTP_USER_AGENT` | ні | `tripwire-news-bot/0.1` | додайте контакт (SEC просить) |
| `HEALTH_HOST` / `HEALTH_PORT` | ні | `0.0.0.0` / `8080` | адреса health-сервера |
| `LOG_LEVEL` / `LOG_FORMAT` | ні | `INFO` / `json` | `text` зручніше в терміналі |
| `SIMULATION` | ні | `false` | симульовані новини замість реальних джерел |

## Перевірка після запуску

1. У Telegram надішліть боту `/start`, потім `/test`: мають прийти два пробні сповіщення (перше зі звуком).
2. `/status`: усі джерела з ✅ протягом хвилини-двох (⏳ означає, що опитування ще не було).
3. `curl -s localhost:8080/health | python3 -m json.tool`: `"status": "ok"`.
4. `curl -s localhost:8080/metrics`: лічильники `tripwire_*`.

`/health` повертає 503, якщо понад 3 хв немає зв'язку з Telegram або понад 10 хв жодне джерело не опиталося успішно. Цю адресу можна підключити до зовнішнього моніторингу (наприклад, Uptime Kuma через SSH-тунель чи reverse proxy з авторизацією; відкривати порт в інтернет не потрібно).

## Логи

JSON по рядку на подію: `ts`, `level`, `logger`, `msg` і поля (`source`, `item`, `score`, `severity`, `error`). Корисні фільтри:

```bash
docker compose logs tripwire | grep '"msg": "alert"'          # усі сповіщення з оцінками
docker compose logs tripwire | grep '"poll failed"'           # проблеми з джерелами
journalctl -u tripwire -o cat | grep '"level": "error"'       # помилки (systemd)
```

Токен бота й ключі API в логах замінюються на `***`.

## Тестовий прогін на сервері

```bash
docker compose run --rm tripwire tripwire check-sources   # чи доступні джерела з цього сервера
docker compose run --rm tripwire tripwire simulate        # фільтри й формат без мережі
```

## Резервні копії

Достатньо копіювати `data/tripwire.db` (налаштування з бота, історія) і `config/profile.toml`. `.env` зберігайте окремо, у менеджері паролів.
