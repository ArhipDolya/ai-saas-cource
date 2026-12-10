# AGENTS.md - Контекст, архітектура і правила проєкту Finance SaaS

Цей документ задає єдиний інженерний контекст, архітектурні межі, контракти API, правила роботи з AI tools, політику безпеки та Git/preflight-процеси для AI-агентів і розробників у репозиторії `ai-saas-cource`.

---

## 1. Про проєкт: мета, аудиторія та цінність

- **Назва продукту**: Finance SaaS (`ai-saas-cource`).
- **Для кого створено**: для приватних користувачів, ФОПів, невеликих команд та адміністраторів обліку, яким потрібен швидкий щоденний облік особистих або бізнес-фінансів у гривні (`UAH`) без важких таблиць і складного інтерфейсу.
- **Ключова цінність**:
  - **Миттєвий фінансовий облік**: витрати можна занести за секунди командою `/expense` у Telegram на ходу або звичайною фразою в AI-чаті веб-адмінки.
  - **Єдина картина грошей**: дашборд показує актуальні доходи, витрати, баланс і повну історію операцій із фільтрацією за типом (`all`, `income`, `expense`).
  - **Безпечний AI-асистент (Human-in-the-Loop)**: Gemini + LangGraph уміє аналізувати реальні транзакції з БД, пам'ятати контекст розмови (`thread_id`) і пропонувати зміни через чернетки (`pending actions`), але ніколи не змінює фінансові записи без явного підтвердження користувачем.
- **Основна функціональність**:
  1. **Telegram-бот** (`aiogram`): команди `/start`, `/help`, `/expense <сума> <категорія>`.
  2. **Веб-адмінка** (`React + Vite`): вхід за паролем адміністратора, картка зведення (`summary`), форма додавання і таблиця з видаленням транзакцій, одноразовий AI-аналіз усіх операцій, інтерактивний AI-чат у правому нижньому куті з картками запропонованих дій («Підтвердити» / «Скасувати»).
  3. **Бекенд HTTP API** (`aiohttp`) + **PostgreSQL (Neon)** + **LangGraph**: бізнес-логіка, валідація, авторизація, довготривале зберігання даних і short-term пам'ять чату.

---

## 2. Архітектура та запуск проєкту

### 2.1. Архітектурні блоки і структура файлів

Проєкт побудований як модульний моноліт: єдиний Python asyncio-процес одночасно піднімає HTTP API і Telegram-бота поверх спільної БД Neon PostgreSQL, а фронтенд працює як React SPA (через Vite proxy локально або роздається самим бекендом у production на Render).

| Блок | Файли | Відповідальність |
| :--- | :--- | :--- |
| **Runtime-оркестратор** | [`app/main.py`](app/main.py) | Завантаження `.env`, старт ініціалізації Neon DB, `PostgresSaver.setup()`, запуск HTTP API (`start_api_server`), очищення активного webhook (`ensure_polling_ready` з `drop_pending_updates=False`), запуск long polling `aiogram`. |
| **HTTP API і SPA-сервер** | [`app/api.py`](app/api.py) | Роутинг `aiohttp` (`API_PORT` -> `PORT` -> `8000`), auth middleware з Bearer-токенами, CORS, `/health`, ендпоінти транзакцій/зведення/AI/pending-дій та роздача статичного `frontend/dist` для Render. |
| **Автентифікація** | [`app/auth.py`](app/auth.py) | `AdminAuthService`: constant-time перевірка `ADMIN_PASSWORD` (`hmac.compare_digest`), випуск та перевірка HMAC-SHA256 Bearer-токенів (`TOKEN_TTL_SECONDS = 86_400`, тобто 24 год). |
| **Бізнес-логіка і домен** | [`app/expenses.py`](app/expenses.py) | `ExpenseService`: створення, пошук (`find_transactions`), читання за ID, оновлення категорії (`update_transaction_category`), видалення, зведення, періодична аналітика і суворі парсери/валідатори. |
| **Моделі та підключення БД** | [`app/models.py`](app/models.py), [`app/database.py`](app/database.py) | SQLAlchemy Core таблиці у схемі `public`: `users`, `categories`, `transactions`, `incomes`, `ai_pending_actions`; `initialize_database` створює таблиці/FK та виконує ідемпотентні міграції колонок; `psycopg_pool.ConnectionPool` (`min_size=1`, `max_size=5`) для LangGraph у Neon. |
| **Pending Actions (чернетки дій)** | [`app/actions.py`](app/actions.py) | `PostgresPendingActionStore` і `InMemoryPendingActionStore`: життєвий цикл `pending -> confirmed | cancelled`, валідація payload, атомарний SQL-перехід через `SELECT ... FOR UPDATE` і `WHERE status = 'pending'`. |
| **AI-клієнт і промпти** | [`app/ai.py`](app/ai.py), [`app/prompts.py`](app/prompts.py), [`prompts/`](prompts) | `TransactionAnalysisService` (до `1000` записів за виклик), виклики Gemini REST API із fallback по `FREE_GEMINI_MODELS`, шаблони [`prompts/finance_analyze_prompt.txt`](prompts/finance_analyze_prompt.txt) та [`prompts/finance_chat_prompt.txt`](prompts/finance_chat_prompt.txt) із `__CURRENT_DATE__`. |
| **AI-чат і Tools** | [`app/chat.py`](app/chat.py), [`app/tools.py`](app/tools.py) | `ProjectChatService` (LangGraph `StateGraph`: `agent` <-> `tools`, вікно історії `MAX_CHAT_HISTORY_MESSAGES = 20`, ліміт `MAX_TOOL_ROUNDS = 5`, відкат перерваного ходу), read-only аналітика/пошук та action-tools для чернеток. |
| **Фронтенд (SPA)** | [`frontend/src/App.jsx`](frontend/src/App.jsx), [`frontend/src/components/`](frontend/src/components), [`frontend/src/utils/aiChatState.js`](frontend/src/utils/aiChatState.js) | React 19 + Vite 6 інтерфейс: вхід, дашборд, фільтрація, AI-аналіз, чат-віджет із `thread_id` у `localStorage` та картки `PendingActionCard` (`create_transaction` і `update_category`). |
| **Діагностика і тести** | [`check_db.py`](check_db.py), [`check_ai.py`](check_ai.py), [`check_tokens.py`](check_tokens.py), [`tests/`](tests) | CLI-скрипти перевірки Neon DB, Gemini API і вартості токенів (`tiktoken`); unit/інтеграційні тести Python і Node. |

### 2.2. Команди запуску проєкту (Docker)

Локальна конфігурація описана в [`docker-compose.yml`](docker-compose.yml):
- Сервіс `bot` (`Dockerfile`, порт `8000:8000`) запускається через `watchfiles` із hot-reload для `app/` та підтягує змінні з `.env`.
- Сервіс `frontend` (`frontend/Dockerfile`, порт `5173:5173`) запускає Vite dev server і проксіює `/api` на `http://bot:8000`.

Основні команди з кореня проєкту:

```bash
# Підготувати локальний файл змінних оточення (лише якщо ще не створений)
cp .env.example .env

# Повна збірка образів і запуск бекенду, бота й фронтенду в одному терміналі
docker compose up --build

# Запуск у фоновому режимі
docker compose up -d --build

# Перевірка стану контейнерів і перегляд живих логів
docker compose ps
docker compose logs -f bot frontend

# Перестворити контейнер після змін у .env (простий restart не перечитує .env)
docker compose up -d --force-recreate bot

# Зупинка і видалення контейнерів та мережі Compose
docker compose down
```

> Примітка: не запускай локальний `bot` паралельно з другим polling-процесом чи активним Render-інстансом на тому самому `BOT_TOKEN`, щоб уникнути `TelegramConflictError`. При старті локальний `app/main.py` автоматично викликає `deleteWebhook` через `ensure_polling_ready`.

### 2.3. Деплой на Render (`Dockerfile.render`)

Продакшн-деплой налаштовано на **Render Web Service** (розраховано на тариф **Free**: 1 інстанс, 512 MB RAM, один публічний HTTPS-порт `PORT`) через окремий multi-stage [`Dockerfile.render`](Dockerfile.render):

1. **Stage 1 (`node:22-alpine`)**: встановлює npm-залежності та збирає `frontend/` у статичний production bundle `dist/`.
2. **Stage 2 (`python:3.13-slim`)**: встановлює Python-пакети з [`requirements.txt`](requirements.txt), копіює `app/`, `prompts/` та зібраний `frontend/dist/`, після чого запускає єдиний процес `CMD ["python", "-m", "app.main"]`.
3. **Як усе працює разом в одному контейнері**:
   - [`resolve_api_address`](app/api.py#L905) автоматично підхоплює змінну `PORT` (яку інжектить Render, зазвичай `10000`) або `API_PORT` / `8000`.
   - `aiohttp` одночасно обслуговує `/api/*`, `GET /health` і роздає статичний React SPA з `frontend/dist` на тому самому домені (relative `API_BASE_URL = ""`, без Node.js у рантаймі та без міждоменного CORS).
   - У тому ж event loop працює polling Telegram-бота `aiogram` і підключення до зовнішньої БД Neon PostgreSQL.
4. **Обмеження Render Free**: сервіс засинає після 15 хвилин без вхідного HTTP-трафіку (у цей час polling бота також паузиться) і автоматично прокидається при наступному HTTP-запиті. Контекст збірки очищається через [`.dockerignore`](.dockerignore), щоб `.env`, `.venv`, `.git`, `frontend/node_modules` і локальний `frontend/dist` не потрапляли в образ.

---

## 3. Безпека та контракти

### 3.1. Правила роботи із секретами (ОБОВ'ЯЗКОВО ДЛЯ ШІ-АГЕНТА)

Усі секрети й чутливі параметри конфігурації зберігаються **виключно й тільки в `.env`** (локально) або в **Environment Variables** на Render:
- `BOT_TOKEN` - токен Telegram-бота.
- `DATABASE_URL` - рядок підключення PostgreSQL (Neon) з паролем.
- `ADMIN_PASSWORD` - пароль доступу до веб-адмінки.
- `GEMINI_API_KEY` - ключ доступу до Gemini API.
- `GEMINI_MODEL` - необов'язковий override моделі Gemini (не секрет, але конфіг середовища).

**Суворі заборони для ШІ-агента**:
1. **ЗАБОРОНЕНО** записувати реальні секрети, паролі, токени, API-ключі або connection strings із креденшелами в Python/JS-код, тести, промпти, Dockerfile, `AGENTS.md`, `README.md` чи `.env.example`.
2. **ЗАБОРОНЕНО** читати вміст `.env` або виводити значення секретів у консоль, логи, помилки API або відповіді користувачу.
3. Усі нові змінні оточення спочатку додаються як безпечні плейсхолдери в [`.env.example`](.env.example).
4. Реальні значення секретів беруться в коді лише через `os.getenv(...)` / `load_dotenv(dotenv_path=ENV_PATH)`.

### 3.2. HTTP API контракти між фронтендом і бекендом

Усі ендпоінти реалізовані в [`app/api.py`](app/api.py).
- **Механізм захисту**: middleware `require_admin_auth_middleware` вимагає заголовок `Authorization: Bearer <token>` на всіх маршрутах `/api/*` (крім `POST /api/auth/login`) та будь-яких не-`GET`/`HEAD` запитах поза `PUBLIC_PATHS`. За відсутності або невалідності токена повертається `401 Unauthorized` (`{"detail": "..."}`).
- **CORS і preflight**: для всіх маршрутів зареєстровані `OPTIONS`-обробники (`204 No Content`) та заголовки `Access-Control-Allow-Origin: *`, `Access-Control-Allow-Methods: GET, POST, DELETE, OPTIONS`, `Access-Control-Allow-Headers: Content-Type, Authorization`.

#### Публічні і сервісні маршрути

| Метод і шлях | Призначення | Request | Response і статуси |
| :--- | :--- | :--- | :--- |
| `GET /health` | Liveness/healthcheck для Render і моніторингу. | Без тіла | `200`: `{"status": "ok"}` |
| `GET /`, `GET /{tail:.*}` | Роздача production React SPA з `frontend/dist` (`index.html` з `Cache-Control: no-cache`, асети з `/assets/*`, SPA fallback). Поза-`dist` шляхи й `..` відхиляються. Неіснуючі `/api/*` шляхи не падають у HTML. | Query/path без `..` | `200`: HTML/JS/CSS; `404`: невідомий `/api/*`, відсутній `/assets/*` або traversal |
| `POST /api/auth/login` | Вхід адміністратора та отримання тимчасового Bearer-токена. | `{"password": string}` | `200`: `{"token": string, "expires_in": 86400}`<br>`400`: некоректний JSON або порожній пароль<br>`401`: невірний `password` |

#### Захищені маршрути (потрібен `Authorization: Bearer <token>`)

| Метод і шлях | Призначення | Request | Response і статуси |
| :--- | :--- | :--- | :--- |
| `GET /api/auth/session` | Перевірка дійсності поточного Bearer-токена при завантаженні SPA. | Без тіла | `200`: `{"authenticated": true}`<br>`401`: відсутній/прострочений/невалідний токен |
| `GET /api/summary` | Агреговані фінансові показники для верхніх карток дашборду. | Без тіла | `200`: `{"total_income": float, "total_expense": float, "balance": float}`<br>`401`, `500` |
| `GET /api/transactions` | Список усіх операцій (витрати + доходи, сортування від новіших). | Query `?type=all\|income\|expense` (опційно) | `200`: `[{"id": int, "user_id": int, "telegram_id": int, "category_id": int, "category_name": string, "transaction_type": "expense"\|"income", "amount": float, "description": string\|null, "created_at": ISO8601}]`<br>`400` (некоректний `type`), `401`, `500` |
| `POST /api/transactions` | Ручне створення витрати або доходу з форми адмінки. | `{"type": "expense"\|"income", "amount": number\|string, "category": string, "date"?: "YYYY-MM-DD"\|ISO8601, "description"?: string, "telegram_id"?: int}` | `201`: об'єкт створеної транзакції (схема як у `GET /api/transactions`)<br>`400` (валідація: `amount` `[0.01..10000000.00]`, <=2 знаки після коми, валідна категорія/дата/тип), `401`, `500` |
| `DELETE /api/transactions/{id}` | Видалення витрати або доходу за `id`. | Path `{id}` (int > 0); Query `?type=expense\|income` (потрібен, якщо один `id` є в обох таблицях) | `200`: `{"deleted_id": int, "transaction_type": "expense"\|"income"}`<br>`400`, `401`, `404` (не знайдено), `409` (неоднозначний `id` без `?type`), `500` |
| `POST /api/ai/analyze-transactions` | Одноразовий структурований AI-аналіз операцій із БД (ліміт `<= 1000` записів). | Порожній body або `{}` | `200`: `{"summary": string, "top_expense_categories": string[], "risks": string[], "advice": string[]}`<br>`400` (перевищено ліміт записів), `401`, `500`, `503` (немає `GEMINI_API_KEY` або всі fallback-моделі недоступні) |
| `POST /api/ai/chat` | Діалог із AI-асистентом у межах `thread_id` (LangGraph `PostgresSaver` memory + виклик tools). | `{"thread_id": string (1..128, без пробілів і керуючих символів), "message": string (1..2000)}` | `200`: `{"answer": string, "thread_id": string}` + опційно `"pending_action": {...}` (коли в цьому ході сформовано чернетку дії)<br>`400`, `401`, `500`, `503` |
| `POST /api/ai/actions/{action_id}/confirm` | Валідація і атомарне виконання чернетки (`create_transaction` або `update_category`) з фіксацією `status = "confirmed"`. | Path `{action_id}`; body опційний (`{}` або overrides плоским JSON чи в `{"payload": {...}}`) | `200`: `{"action_id", "thread_id", "status": "confirmed", "action_type", "answer", "pending_action", "transaction"}`<br>`400` (невалідні `action_id`, сума `<= 0`, тип, дата, порожня категорія, незмінена категорія), `401`, `404` (`action_id` або цільової транзакції не існує), `409` (`status != "pending"` або дрейф категорії в БД), `500` |
| `POST /api/ai/actions/{action_id}/cancel` | Скасування чернетки без будь-яких змін у `transactions`, `incomes` і `categories`. | Path `{action_id}`; опційний JSON body | `200`: `{"action_id", "thread_id", "status": "cancelled", "action_type", "answer", "pending_action"}`<br>`400`, `401`, `404`, `409` (`status != "pending"`), `500` |

#### Формат `pending_action` у відповіді `/api/ai/chat` та `/api/ai/actions/...`

- Для **`create_transaction`**:
  - `action_id`, `thread_id`, `action_type: "create_transaction"`, `status: "pending"|"confirmed"|"cancelled"`, `transaction_type: "expense"|"income"`, `amount: float`, `category_name: string`, `date: "YYYY-MM-DD"`, `description: string|null`, `created_transaction_id: int|null`.
- Для **`update_category`**:
  - `action_id`, `thread_id`, `type: "update_category"`, `action_type: "update_category"`, `status: "pending"|"confirmed"|"cancelled"`, `transaction_id: int`, `transaction_type: "expense"|"income"`, `old_category: string` (береться авторитативно з БД), `new_category: string`, `amount: float|null`, `date: "YYYY-MM-DD"|null`, `description: string|null`.

### 3.3. AI Tools (`app/tools.py`): Read-Only vs Write / Action Tools

Модель Gemini отримує рівно 6 інструментів через `build_project_chat_tools`, чітко розділених за правами:

#### Read-Only інструменти (тільки читання, жодних мутацій БД)
1. `get_transactions_summary(period="all")` - повертає `total_income`, `total_expense`, `balance`, `income_count`, `expense_count`, `total_count` за період (`all`, `today`, `week`, `7d`, `month`, `30d`, `year`, `YYYY-MM`, `YYYY-MM-DD:YYYY-MM-DD`).
2. `get_category_totals(period="all")` - повертає агреговані витрати (`expense_categories`) і доходи (`income_categories`), згруповані за категоріями.
3. `get_top_expenses(period="all", limit=5)` - повертає найбільші окремі витрати (доходи виключені, `limit` у межах `1..50`).
4. `find_transactions(period="all", transaction_type="", category_name="", search_text="", limit=20)` - пошук існуючих операцій (`transaction_id`, `transaction_type`, `amount`, `category_name`, `description`, `date`) для точного визначення мети перед редагуванням або уточненням.

#### Write / Action інструменти (безпечні чернетки, без прямого запису в бойові таблиці)
Модель не має інструментів прямого `INSERT`/`UPDATE`/`DELETE` у `transactions` чи `incomes`. Будь-яка операція запису працює лише за двокроковою схемою: tool створює чернетку зі `status = "pending"` у таблиці `ai_pending_actions`, а реальна зміна в БД відбувається виключно після виклику `POST /api/ai/actions/{action_id}/confirm`:
5. `propose_create_transaction(transaction_type, amount, category_name, date="today", description="")` - валідує поля (`expense`/`income`, сума `> 0`, непорожня категорія, дата) і зберігає `pending`-чернетку на створення нової транзакції.
6. `propose_update_category(transaction_id, new_category, transaction_type="")` - перевіряє існування транзакції в БД (`transactions`/`incomes`), підтягує реальну `old_category` з БД, перевіряє відмінність `new_category` і зберігає `pending`-чернетку типу `update_category`. Якщо збігів `0` або `>1` чи бракує даних - асистент не викликає tool, а ставить користувачу уточнювальні запитання.

---

## 4. Git-процес та Preflight перед пушем

### 4.1. Правила роботи з Git
- **Основна гілка**: `main` (пов'язана з `origin/main` і тригерить Auto-Deploy на Render при кожному пуші).
- **Розробка та коміти**:
  - Нові фічі можна вести в окремих feature-гілках із подальшим мержем у `main` або напряму перевіреними комітами в `main` за погодженням.
  - Перед індексацією (`git add`) обов'язково перевіряти `git status --short` та `git diff`: не використовувати сліпий `git add -A`/`git add .`, щоб ніколи не закомітити `.env`, тимчасові логи чи локальні артефакти збірки.
  - Повідомлення комітів - лаконічні, описові, англійською мовою в наказовому способі (наприклад, `Add ...`, `Fix ...`, `Update ...`).
  - Не виконувати деструктивні операції (`git push --force`, `git reset --hard`) на спільних гілках і в `main`.

### 4.2. Preflight перед пушем у гілку
Поки автоматизованого CI або локального preflight-скрипта / git-хука в репозиторії ще немає (його планується додати окремим кроком найближчим часом). До автоматизації **обов'язково** перед кожним `git push` виконувати вручну такий preflight-чеклист:

```bash
# 1. Переконатися, що .env та секрети не потрапили в git-статус і код
git status --short
.venv/bin/detect-secrets scan AGENTS.md app/ prompts/ frontend/src/ tests/

# 2. Лінтинг і форматування Python
.venv/bin/ruff check app/ tests/
.venv/bin/ruff format --check app/ tests/

# 3. Усі бекенд-тести (та за змін у конфігурації/БД/AI - живі перевірки check_db.py / check_ai.py)
.venv/bin/python -m unittest discover -s tests -v

# 4. Фронтенд-тести та перевірка production-збірки Vite
node --test --experimental-test-coverage frontend/src/utils/aiChatState.test.js
docker compose exec -T frontend npm run build -- --outDir /tmp/vite-check-dist

# 5. За змін у Dockerfile.render, залежностях або маршрутах роздачі SPA - перевірити Render-збірку
docker build -f Dockerfile.render -t ai-saas-cource-render:preflight .
```

> Примітка щодо поточного стану перевірок до появи автоматизованого preflight:
> - `ruff format --check`, `unittest` і `node --test` повинні проходити без жодної помилки; якщо контейнер `frontend` не запущений, крок збірки Vite можна виконати локально з `frontend/` (`npm run build`).
> - Оскільки в репозиторії ще немає `pyproject.toml`/`ruff.toml`, `ruff check` використовує глобальні правила за замовчуванням і може показувати старі зауваження в раніше доданих файлах - у змінених тобою файлах нових помилок бути не повинно.
> - У `detect-secrets scan` слід переконатися, що в `results` немає жодного реального токена, ключа чи пароля (лише аудовані назви env-змінних на кшталт `ADMIN_PASSWORD` / `GEMINI_API_KEY` або тестові заглушки).
> - Коли в репозиторії з'явиться автоматизований preflight-скрипт або CI-workflow, саме його успішне проходження буде обов'язковою умовою перед злиттям або пушем у `main`.
