# Деплой

Основний спосіб: на наявний сервер (Ubuntu 24.04), де застосунки працюють від користувача `bot` під systemd, як англійський бот. Tripwire займає ≈ 120 МБ пам'яті й < 5 % CPU, вхідні порти не потрібні (long polling), health-сервер слухає лише `127.0.0.1:8080`.

Нижче `<server>` означає адресу сервера (та сама, що в `DEPLOY.md` англійського бота).

## Перше встановлення (один раз)

1. Створіть бота за [BOTFATHER.md](BOTFATHER.md) і заповніть локальний `.env` (з `.env.example`): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, за бажання `ANTHROPIC_API_KEY`.
   Токен має бути **іншим**, ніж у англійського бота: два процеси з одним токеном дають `409 Conflict`.

2. Ключ для читання репозиторію (окремий deploy key, лише читання):

```bash
ssh root@<server> 'sudo -u bot ssh-keygen -t ed25519 -N "" -C tripwire-deploy -f /home/bot/.ssh/tripwire_deploy'
ssh root@<server> cat /home/bot/.ssh/tripwire_deploy.pub | gh repo deploy-key add - -R maksym-hrytsenko/tripwire -t server
```

3. Клон і налаштування:

```bash
ssh root@<server> 'sudo -u bot -H git clone -c core.sshCommand="ssh -i ~/.ssh/tripwire_deploy -o IdentitiesOnly=yes" \
    git@github.com:maksym-hrytsenko/tripwire.git /home/bot/tripwire'
scp .env root@<server>:/home/bot/tripwire/.env
scp config/profile.toml root@<server>:/home/bot/tripwire/config/profile.toml
ssh root@<server> 'chown bot:bot /home/bot/tripwire/.env /home/bot/tripwire/config/profile.toml && chmod 600 /home/bot/tripwire/.env'
```

4. Запуск:

```bash
ssh root@<server> /home/bot/tripwire/deploy/deploy.sh
```

Скрипт: бекап бази → потрібна версія з GitHub → залежності у `.venv` → перевірка джерел з сервера → systemd-сервіс `tripwire` → перевірка здоров'я (або лог помилки).

5. У Telegram: `/start`, `/test` (має прийти пробне сповіщення зі звуком), `/status`.

## Нова версія чи відкат

```bash
git tag -a v0.2.0 -m "Version 0.2.0" && git push origin main v0.2.0   # локально
ssh root@<server> /home/bot/tripwire/deploy/deploy.sh v0.2.0           # без аргументу: поточний main
```

## Корисні команди

```bash
ssh root@<server> systemctl status tripwire
ssh root@<server> journalctl -u tripwire -f                          # логи (JSON)
ssh root@<server> 'journalctl -u tripwire -o cat | grep "\"msg\": \"alert\""'   # що надсилалося і з якою оцінкою
ssh root@<server> curl -s localhost:8080/health                      # стан
ssh root@<server> curl -s localhost:8080/metrics                     # лічильники
ssh root@<server> systemctl restart tripwire
```

Змінили `.env` чи `profile.toml` локально:

```bash
scp .env root@<server>:/home/bot/tripwire/.env
ssh root@<server> 'chown bot:bot /home/bot/tripwire/.env && chmod 600 /home/bot/tripwire/.env && systemctl restart tripwire'
```

Налаштування, змінені командами в боті, зберігаються в базі й мають пріоритет над `profile.toml` (`/reset` повертає значення з файлу).

## Лише термінові

Бот сам надсилає лише 🔴 «терміново»: події тих типів, що різко рухали ваші активи (BTC, ETH, NVDA; `/urgent`), і катастрофи у великих позиціях портфеля. За бектестом ≈ 6–10 кандидатів на місяць до перевірки ШІ, у кризу більше: лімітів кількості немає ([URGENT_STUDY.md](URGENT_STUDY.md)).

- Рівні 1–2 (правила й схожість на зразки) працюють без ключа; рівень 3 (ШІ) лише для кандидатів, бачить заголовок і до 300 символів витягу, підтверджує подію й пише коротку версію. Модель `claude-haiku-5-5`, кілька викликів на тиждень; стеля `AI_DAILY_BUDGET_USD=0.1`.
- Загальні новини, як і раніше, оцінюються правилами (і ШІ за заголовком, якщо оцінка ≥ `AI_MIN_RULE_SCORE`) і лишаються в базі: `/news` показує їх за період з фільтрами.
- Джерела вибіркові: офіційні стрічки Білого дому, ФРС, ЄЦБ, USTR, OFAC, SEC, бюлетені MarketWatch, CoinDesk, The Block, Cointelegraph і Telegram-канали `@financialjuice`, `@wublockchainenglish`, `@nbu_ua`. Решта стрічок лишається в `config/sources.toml` з `enabled = false`.

## Змінні середовища

| Змінна | Обов'язкова | За замовчуванням | Опис |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | так | – | токен від BotFather |
| `TELEGRAM_OWNER_ID` | так | – | ваш числовий Telegram ID; бот відповідає лише йому |
| `ANTHROPIC_API_KEY` | ні | – | ключ Claude API; без нього лише правила |
| `LLM_MODEL` | ні | `claude-haiku-5-5` | або `claude-sonnet-5-5`, `claude-opus-5-5` ([COSTS.md](COSTS.md)) |
| `LLM_EFFORT` | ні | `low` | глибина міркування моделі |
| `AI_ENABLED` | ні | `true` | глобальний вимикач ШІ |
| `AI_DAILY_BUDGET_USD` | ні | `0.1` | денна стеля витрат на ШІ |
| `AI_MIN_RULE_SCORE` | ні | `50` | мінімальна оцінка правил для виклику ШІ |
| `AI_INPUT` | ні | `headline` | `headline`: у модель лише джерело й заголовок; `full`: ще текст і посилання, довший переказ |
| `FINNHUB_API_KEY` | ні | – | безкоштовний ключ finnhub.io |
| `TZ_NAME` | ні | `Europe/Kyiv` | часовий пояс для тихих годин і часу в повідомленнях |
| `DATA_DIR` | ні | `data` | тека з базою SQLite |
| `SOURCES_FILE` / `PROFILE_FILE` / `RULES_FILE` | ні | `config/…` | шляхи до конфігурацій |
| `MAX_ITEM_AGE_MINUTES` | ні | `180` | старіші новини не надсилаються |
| `HTTP_USER_AGENT` | ні | `tripwire-news-bot/0.1` | додайте контакт (SEC просить) |
| `HEALTH_HOST` / `HEALTH_PORT` | ні | `127.0.0.1` / `8080` | адреса health-сервера |
| `LOG_LEVEL` / `LOG_FORMAT` | ні | `INFO` / `json` | `text` зручніше в терміналі |
| `SIMULATION` | ні | `false` | симульовані новини замість реальних джерел |
| `PRIVATE_DATA_KEY` | ні | – | ключ шифрування портфеля й лотів (`tripwire keygen`); без нього ці модулі вимкнені |
| `PORTFOLIO_FILE` / `PORTFOLIO_INTERVAL` / `PORTFOLIO_CONSTITUENT_FEEDS` / `PORTFOLIO_YAHOO_RSS` | ні | `config/portfolio.toml` / `300` / `5` / `true` | портфель ([PORTFOLIO.md](PORTFOLIO.md)) |
| `TAX_RATE` / `TAX_FX_METHOD` / `TAX_VALUE_TEST_INCLUDES_EXEMPT` / `TAX_REMINDER_HOUR` | ні | `15` / `daily` / `true` / `9` | податковий модуль ([TAX_CZ.md](TAX_CZ.md)) |
| `MARKET_ENABLED` | ні | `true` | вимір реакції ринку після новин ([MARKET_DATA.md](MARKET_DATA.md)) |
| `REACTION_WINDOWS` | ні | `5m,1h,1d` | вікна виміру |
| `IMPACT_Z` / `IMPACT_MAX_ADJUST` / `IMPACT_PRIOR_EVENTS` | ні | `2.0` / `15` / `10` | поріг впливу, максимальна поправка, «вага» правил на старті |
| `MARKET_ASSETS_FILE` | ні | – | власний список активів і барометрів |
| `ANALYTICS_URL` | ні | – | HTTPS-адреса сторінки аналітики (`https://<host>/analytics/`); задається drop-in systemd, а не в `.env` ([ANALYTICS.md](ANALYTICS.md)) |
| `IMAP_HOST` / `IMAP_USER` / `IMAP_PASSWORD` / `IMAP_SENDERS` | ні | – / – / – / `trading212.com` | скринька звітів брокера ([BROKER_IMPORT.md](BROKER_IMPORT.md)) |

## Сторінка аналітики

Сторінка й оновлення за розкладом ставляться разом із ботом (`deploy.sh`: `tripwire-analytics.service`, `tripwire-analytics-update.timer`). Один раз потрібно три речі (докладно в [ANALYTICS.md](ANALYTICS.md)):
- база `data/analytics.db`, зібрана локально командою `make analytics-build`;
- фрагмент Caddy `deploy/Caddyfile.analytics`;
- drop-in з `ANALYTICS_URL`.

Перевірка:

```sh
curl -s localhost:8090/analytics/api/health
```

## Health і логи

`/health` повертає 503, якщо понад 3 хв немає зв'язку з Telegram або понад 10 хв жодне джерело не опиталося успішно (перші 2 хв після старту допускається). Логи: JSON по рядку на подію (`ts`, `level`, `msg`, `source`, `item`, `score`, `severity`, `error`); токени й ключі замінюються на `***`.

## Резервні копії

`deploy.sh` перед кожним деплоєм робить копію `data/tripwire.db` і `data/private.enc` у `data/backups/` (останні 7). У базі налаштування з бота, історія новин за 14 днів і виміри реакції ринку. `private.enc` (портфель, лоти, продажі) — найцінніше: копія зашифрована тим самим ключем, тож зберігайте ключ окремо (менеджер паролів), інакше копія марна.

## Альтернатива: Docker

На сервері з Docker: `cp .env.example .env`, `cp config/profile.example.toml config/profile.toml`, `mkdir -p data`, `docker compose up -d --build`, логи `docker compose logs -f`. Health доступний на `127.0.0.1:8080` хоста.

## Перевірка без реальних джерел

```bash
ssh root@<server> 'sudo -u bot -H bash -c "cd /home/bot/tripwire && .venv/bin/tripwire simulate"'
```
