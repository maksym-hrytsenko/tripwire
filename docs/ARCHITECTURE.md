# Архітектура

Один процес Python (asyncio). Без зовнішніх брокерів і баз: SQLite у `DATA_DIR`. Залежності: `httpx` (HTTP), `feedparser` (RSS/Atom), `anthropic` (ШІ, необов'язково), `tzdata`.

## Потік даних

```
            ┌──────────── sources/ ────────────┐
            │ rss · finnhub · telegram_web ·    │   кожне джерело опитується своїм циклом
            │ simulator                         │   (інтервал, ETag/If-Modified-Since, backoff)
            └───────────────┬───────────────────┘
                            │ RawItem
                 pipeline/normalize.py   чистий текст, канонічний URL, id, токени заголовка
                            │ NewsItem
                 pipeline/dedup.py       той самий URL → пропуск; схожий заголовок за 12 год → та сама подія
                            │
                 pipeline/rules.py       теми й рівні, модифікатори, вага джерела, профіль, підтвердження
                            │ RuleResult (0–100)
                 market/stats.py         поправка ±15 за історичним реальним впливом типу події й джерела
                 pipeline/ai.py          лише якщо оцінка ≥ AI_MIN_RULE_SCORE: важливість, переказ, вплив
                            │ AiResult (кеш, денний бюджет)
                 pipeline/pipeline.py    підсумкова оцінка, рівень (загальні ≤ «важливо»), фільтр тем
                 urgent/filter.py        рівні 1–2: правила (data/urgent.toml) + схожість на зразки → кандидат
                 pipeline/ai.py          рівень 3: verify_urgent (заголовок + витяг ≤ 300 символів), лише кандидати
                 pipeline/gate.py        без лімітів: та сама подія чи «вибух» за 30 хв → дописати → Alert
                            │  └──→ market/tracker.py  «важливо» і вище: виміри реакції ринку 5 хв / 1 год / 1 день
                            │
                 delivery/notifier.py    звук/тихо, тихі години, пауза, 1 повідомлення/с; дописує інші джерела
                                         у вже надіслане повідомлення (editMessageText)
                 delivery/formatter.py   HTML-повідомлення uk/en
                 delivery/telegram.py    Bot API (sendMessage, getUpdates)
```

Паралельно працюють: цикл `getUpdates` (команди бота, `bot/handlers.py`), обслуговування (зведення після тихих годин, очищення бази, квартальне нагадування про перегляд фільтра), цикл ринкових вимірів (`market_loop`, щохвилини), перевірка цілей `/target` (раз на 10 хв), скринька звітів брокера (IMAP, якщо налаштовано) і HTTP-сервер `/health` та `/metrics` (`monitoring/health.py`).

Спростування: заперечення вже надісланої термінової події (`pipeline/gate.py`, `refuted_by`) не проходить звичайний шлях. Воно приходить відповіддю під те саме повідомлення (`delivery/notifier.py`).

## Сторінка аналітики (окремі процеси)

```
analytics/build.py   (раз, локально)  дампи Binance + Yahoo + результати analysis/ → data/analytics.db
analytics/update.py  (таймер, 10 хв)  нові свічки, нові рухи (analytics/detect.py = метод analysis/moves.py),
                                      новини з бази бота, атрибуція analysis/attribute.py, рішення urgent/filter.py
analytics/server.py  (сервіс)         127.0.0.1:8090 ← Caddy (HTTPS) ← Telegram Mini App / браузер
                                      доступ: підпис initData або особисте посилання (src/tripwire/webapp.py)
analytics/web/                        сторінка: canvas-графіки, фільтри, панель події (без сторонніх бібліотек)
```

Бот не імпортує `analytics/`: він лише будує посилання й кнопки (`webapp.py`, `bot/analytics_commands.py`, кнопка «📈 Графік» у `delivery/notifier.py`) і читає `analytics.db` лише для квартального нагадування (`monitoring/review.py`). Докладно: [ANALYTICS.md](ANALYTICS.md).

## Новини за запитом

```
pipeline: кожна оцінена новина → items (заголовок, переказ ШІ, теми, тип події, позначка портфеля, оцінка, рівень)
          надсилається лише Severity.URGENT (PUSH_SEVERITY): події, що рухають ваші активи, й катастрофи портфеля
/news → news/archive.py   період · рівень · тема · портфель · рух ринку (reactions, |z| ≥ IMPACT_Z) → 5 на сторінку
«🌐» → news/translate.py  заголовок і опис (або сторінка статті) → модель → кеш ai_cache, денний бюджет ШІ
```

Деталі: [NEWS.md](NEWS.md).

## Зворотний зв'язок з ринком

```
Alert / «важливо» ──→ market/tracker.py   рядки reactions (pending, due_at = подія + вікно + затримка)
                            │  щохвилини
                 market/prices.py         Yahoo (індекси, FX, сировина, акції), Binance (крипта), симулятор
                            │ Bar[]
                 market/reaction.py       рух за вікно, σ того самого часу доби (медіана), z, «закрито»
                            │
                 market/stats.py          частка подій з |z| ≥ 2 за типами й джерелами → поправка, підказка
                            │
          pipeline (поправка) · formatter (📈 «Раніше…») · /impact
```

Деталі, формули й провайдери: [MARKET_DATA.md](MARKET_DATA.md).

## Термінові: три рівні фільтра й об'єднання

```
кожна новина → urgent/events.py      рівень 1: тип події (data/urgent.toml) і які активи він рухає:
                                     market (усі) · crypto (BTC, ETH…) · company (названа компанія) · sector (чипи → NVDA)
                                     + сума $, «несподівано», офіційне − спекуляція − наслідки − коментар «Ім'я: цитата»
             → urgent/similarity.py  рівень 2: TF-IDF схожість на заголовки, що рухали ціну (data/urgent_exemplars.json):
                                     +5/+10 схоже, −5 нічого схожого (лише ринкові типи), «порятунок» без правила від 0,75
               market (живий зворотний зв'язок) ±15 до оцінки типу (event_type urgent:<тип>)
               оцінка ≥ urgent_event_threshold і тип urgent
             → pipeline/ai.py        рівень 3: verify_urgent: так/ні, вплив, напрямок за активами, коротка версія (кеш, бюджет)
             → pipeline/gate.py      merge: та сама подія (тип+суб'єкт, схоже формулювання) за 6 год або «вибух»
                                     того самого типу за 30 хв → рядок «Також» у першому повідомленні; інакше push
                                     → Alert(channel="market", why, assets, direction, impact)
urgent/simulation.py                 tripwire simulate-urgent: часова лінія подій через справжні pipeline і gate
analysis/ (поза ботом)               дослідження: рухи → новини → плацебо → зразки → бектест (make study)
```

Деталі й цифри: [URGENT_STUDY.md](URGENT_STUDY.md).

## Портфель і особисті дані

```
config/portfolio.toml ─(перший старт)─→ private/store.py   data/private.enc, Fernet, ключ PRIVATE_DATA_KEY
/portfolio, /etf ───────────────────→ portfolio/service.py  правки, CIK з SEC, склад ETF з CSV емітента (щотижня)
                                              │
sources/portfolio.py   EDGAR (8-K, 10-Q, Form 4, 13D) · Yahoo RSS · Finnhub · IR RSS, тикер у кожній новині
                                              │ RawItem(tickers, event_hint)
pipeline: portfolio/matcher.py   тикер / $AAPL / назва → позиції й складові ETF, тип події (portfolio/events.py)
          оцінка портфеля → власні пороги архіву; надсилається лише катастрофа в прямій позиції ≥ 10 %
          (оцінка ≥ 90, банкрутство, шахрайство, зупинка торгів…) → Alert(channel="portfolio", why=…)
notifier: тихі години портфеля · formatter: 💼 частка в портфелі · market: тип portfolio:<kind>, акція компанії
```

Деталі: [PORTFOLIO.md](PORTFOLIO.md).

## Податки (Чехія)

```
CSV брокера (файл у боті, tripwire tax import) → tax/importers.py   Trading 212 · IBKR · загальний формат
/buy, /sell ─────────────────────────────────→ tax/service.py      лоти, продажі, дивіденди в PrivateStore
                                                     │
tax/fx.py        курси ЧНБ дня (кеш у kv) або єдиний курс року
tax/czech.py     часовий тест на лот, FIFO-replay, ліміт 100 000 Kč, сальдування, план продажу, річний звіт
bot/tax_commands.py   /lots · /whatif · /taxreport · /tax · /taxhelp · імпорт документа
app.tax_loop     щодня: 30 / 7 днів до 3 років, день звільнення, «очікування вигідніше» (ціна з Yahoo)
```

Правила, джерела й обмеження: [TAX_CZ.md](TAX_CZ.md).

## Імпорт брокера й нагадування

```
файл у чаті ─→ broker/formats.py      PDF виписка Trading 212 (broker/trading212_pdf.py, pypdf) · CSV (tax/importers.py)
                     │ ImportBatch    угоди → лоти й продажі, поділи, дивіденди, грошові операції, позиції брокера
               broker/importer.py     stage: дублікати (ID брокера; тикер+день+кількість), прогалини, звірка з позиціями
                     │                → підсумок з кнопками; оригінал файлу → DATA_DIR/files/*.enc
               «✅ Записати» ─→ commit: PrivateStore (lots, sales, splits, dividends, cash, coverage), частки портфеля
app.report_reminder_loop → broker/reminders.py   6-го, 10-го, далі щотижня (≤ 3), поки цього місяця не було імпорту
portfolio/positions.py   кількість і середня ціна (метод брокера) з лотів, продажів і поділів
```

Деталі: [BROKER_IMPORT.md](BROKER_IMPORT.md).

## Графіки

```
/chart, /summary, підписка ─→ charts/service.py   позиція (portfolio/positions.py), лоти й дати 3-річного тесту,
                                    │             цілі й підписка (PrivateStore), денні ціни (market/prices.yahoo_daily)
                              charts/render.py    matplotlib (Agg) → PNG → TelegramClient.send_photo + кнопка TradingView
app.chart_summary_loop        щодня/щотижня за підпискою
```

Чому не TradingView: [CHARTS.md](CHARTS.md).

## Модулі

| Шлях | Відповідальність |
|---|---|
| `config.py` | змінні середовища (`.env`), перевірка значень |
| `preferences.py` | налаштування користувача: пороги, теми, джерела, тихі години, мова, профіль |
| `models.py` | `RawItem`, `NewsItem`, `RuleResult`, `AiResult`, `Alert`, `Severity` |
| `sources/` | реєстр типів джерел і їх реалізації; `portfolio.py` — стрічки компаній з портфеля |
| `pipeline/` | нормалізація, дедуплікація, правила, ШІ, оркестрація |
| `news/` | архів новин із фільтрами (`archive`), переклад за запитом (`translate`) |
| `market/` | ринкові дані (`prices`), каталог активів (`assets`, `data/assets.toml`), вимір реакції (`reaction`), планувальник вимірів (`tracker`), статистика впливу (`stats`), фасад для конвеєра (`feedback`), офлайн-симуляція (`simulation`) |
| `delivery/` | форматування, політика доставки, клієнт Telegram |
| `bot/` | команди, кнопки, тексти (українською) |
| `storage/` | SQLite: новини, кластери подій, налаштування, стан джерел, кеш і витрати ШІ, відкладені сповіщення |
| `private/` | зашифроване сховище особистих даних (`data/private.enc`) |
| `portfolio/` | моделі позицій і складових ETF, сервіс (сховище, CIK, оновлення ETF), склад ETF з CSV, типи подій компаній, зіставлення новин з портфелем |
| `broker/` | читання звітів брокера (`trading212_pdf`, `formats`), нормалізований пакет (`models`), імпорт з підтвердженням і зашифрованими копіями файлів (`importer`), щомісячні нагадування (`reminders`), скринька звітів IMAP (`mailbox`) |
| `charts/` | дані графіка позиції й зведення (`service`), малювання PNG (`render`) |
| `tax/` | лоти, продажі й дивіденди (`models`), чеські правила (`czech`), курси ЧНБ (`fx`), імпорт CSV брокерів (`importers`), сервіс з нагадуваннями (`service`) |
| `monitoring/` | JSON-логи з маскуванням секретів, метрики, health-сервер, квартальне нагадування про перегляд фільтра (`review`) |
| `urgent/` | фільтр термінових: правила (`events`), сюрпризи макроданих (`macro`), схожість на зразки (`similarity`), власні зразки з живого зворотного зв'язку (`learning`), фасад (`filter`), симуляція |
| `webapp.py` | доступ до сторінки аналітики: підписані посилання, перевірка Telegram Mini App |
| `app.py` | збирає все докупи й керує задачами |
| `__main__.py` | CLI: `run`, `simulate`, `simulate-market`, `tax`, `broker`, `keygen`, `check-sources`, `healthcheck` |

## Оцінка важливості

### 1. Правила (безкоштовно, мілісекунди)

`src/tripwire/data/rules.toml`. Кожна тема має шаблони чотирьох рівнів: `critical` (70), `strong` (45), `medium` (25), `weak` (8). Оцінка:

```
рівень головної теми
+ 4 за кожен додатковий збіг у ній (до 2)
+ 0.35 × рівні інших тем (до 20)
+ модифікатори: breaking +12, несподіванка +10, масштаб +10, питання −20, шум −45
+ вага джерела: (weight − 1) × 40   (ФРС 1.4 → +16)
+ збіги з профілем: +12 за кожен актив/ключове слово/регіон (до 24)
+ підтвердження іншими джерелами: +8 за кожне (до 16)
+ історичний реальний вплив типу події й джерела: −15…+15 (0, поки даних мало; MARKET_DATA.md)
```

Теми: `tariffs_trade`, `central_banks`, `key_people`, `geopolitics`, `sanctions`, `markets`, `corporate`, `macro_data`, `energy_commodities`, `emergencies`, `crypto`.

### 2. Дедуплікація

- Точна: однаковий канонічний URL (без `utm_*` тощо) або id. Зберігається в базі, тож переживає перезапуск.
- Та сама подія: схожість наборів слів заголовка (коефіцієнт перекриття з поправкою, синоніми EU/USA/Fed, грубий стемінг) ≥ 0.55 у вікні 12 год. Якщо про подію вже повідомлено, інші джерела мовчать. Якщо ще ні, кількість джерел додає балів (подію підтвердили).

### 3. ШІ (за потреби)

Лише для кандидатів з оцінкою правил ≥ `AI_MIN_RULE_SCORE` (50). Два режими (`AI_INPUT`):

- `headline` (за замовчуванням, найдешевший): коротка інструкція `prompts/assess_headline.md` з профілем, у повідомленні лише «джерело: заголовок». Відповідь: важливість, рівень, заголовок потрібною мовою, до 3 ринків і валют. Переказу немає, щоб модель не вигадувала деталей, яких немає в заголовку.
- `full`: інструкція `prompts/assess.md` і профіль у стабільному префіксі (кешується), новина з текстом і попередня оцінка. Відповідь: ще 2–3 речення переказу, теми, сектори, активи, вплив на профіль.

Відповідь в обох режимах у JSON за схемою (structured outputs).

Підсумок: `0.75 × оцінка ШІ + 0.25 × оцінка правил`. Якщо ШІ вважає новину шумом (`ignore`), вона не надсилається. Якщо ШІ недоступний, бюджет вичерпано чи модель відмовила, працюють лише правила, і бот надсилає оригінальний заголовок з позначкою «мовою оригіналу».

### Рівні

| Оцінка | Рівень | Доставка |
|---|---|---|
| ≥ 80 (`urgent_threshold`) | 🔴 в архіві | загальні новини не надсилаються, лише `/news` |
| ≥ 55 (`important_threshold`) | 🟠 важливо | не надсилається, зберігається; `/news` |
| < 55 | до відома | лише зберігається |

## Як розширювати

**Нове RSS-джерело:** блок `[[source]]` у `config/sources.toml` (`kind = "rss"`). Перевірка: `tripwire check-sources`.

**Новий тип джерела:** клас з полем `info: SourceInfo` і методом `async fetch(client, state) -> FetchResult` у `sources/<name>.py`, зареєстрований декоратором `@register("<kind>")`, плюс імпорт у `build_sources`. `SourceState` зберігає курсор (ETag, останній id) між опитуваннями.

**Нове правило чи тема:** секція `[topics.<id>]` у `rules.toml` (або власний файл через `RULES_FILE`). Додайте сценарій у `data/scenarios.json` з полем `expect`, і `make simulate` / тести покажуть, чи оцінка відповідає очікуванню.

**Новий канал доставки:** реалізуйте протокол `Sender` (`send_message`) і передайте в `Notifier`.

## Зберігання

`data/tripwire.db` (SQLite, WAL). Новини зберігаються 14 днів (лише заголовок, URL, токени, оцінка). Виміри реакції ринку (`reactions`) не видаляються: це історія для статистики. Налаштування з бота лежать у таблиці `kv` і мають пріоритет над `profile.toml` (`/reset` повертає значення з файлу).

## Моніторинг

- `GET /health` → 200 або 503 з JSON: стан бази, секунд від останнього успішного опитування джерела й Telegram, метрики.
- `GET /metrics` → лічильники у форматі Prometheus: отримано, дублікати, сповіщення за рівнями, виклики й кеш ШІ, помилки опитування, затримка кожного джерела.
- Логи: JSON у stdout (`LOG_FORMAT=json`), токени й ключі замінюються на `***`.
- `/status` у боті: стан джерел, кількість новин і сповіщень за добу, витрати на ШІ.
