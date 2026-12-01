# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Telegram bot (aiogram 3, Python 3.12) for exchanging RUB → USDT through manually processed orders. Three roles: **client** (creates order, pays, uploads receipt), **support** (`SUPPORT_IDS`: issues payment requisites, reviews receipts, adjusts rate), **admin** (`ADMIN_IDS`: sends USDT manually and records TxID; admins also have all support rights via `Settings.is_support`). All user-facing text, comments and docs are in Russian — keep it that way.

## Commands

```bash
pip install -r requirements.txt
cp .env.example .env          # fill BOT_TOKEN, ADMIN_IDS, SUPPORT_IDS
python bot.py                 # run (long polling)
# Settings file is chosen by ENV_FILE (default .env), read with encoding utf-8-sig (Notepad BOM-safe).
# Local test env on Windows — double-click start_test.bat:
#   start_test.bat is a thin ASCII-only launcher → python scripts/start_test.py, which
#   creates .venv, installs deps, copies .env.test.example → .env.test (opens Notepad on first run),
#   then runs bot.py with ENV_FILE=.env.test (separate test bot token, DB in data/test/, mock receipts)

# Tests (stdlib unittest, no pytest config)
python -m unittest test_qr_generator.py test_exchange.py -v
python -m unittest test_exchange.ClientQuoteTests.test_amount_discounts -v   # single test

# Live diagnostics against real rate sources (need network / .env)
python scripts/smoke_quote.py          # Rapira + CC → computed quote
python scripts/test_cc_auth.py         # check the CryptoCards token (from /cctoken or .env) without printing it

python generate_once.py <sbp-url> [out.png]   # standalone SBP QR generator
```

`test_qr_generator.test_png_looks_like_sbp_card` needs `opencv-python` (not in requirements) and fails without it — unrelated to the bot. On Windows, `tzdata` (in requirements with a `win32` marker) is required, otherwise `ZoneInfo("Europe/Moscow")` crashes at import.

Windows `.bat` files must be **ASCII-only with CRLF line endings** — cmd misparses UTF-8/Cyrillic lines (even with `chcp 65001`) and executes garbage fragments. Put any logic/Russian text in a Python script and call it from the `.bat`.

No linter/formatter is configured. Docker: `docker build -t exchange-bot .` — note the Dockerfile copies only `bot.py`, `qr_generator.py`, `generate_once.py` and `exchange/`; new top-level modules must be added there. VPS deploy is systemd-based (`deploy/install_on_vps.sh`, `scripts/update_rate_env_on_vps.sh`, app dir `/opt/exchange-bot`, branch `cursor/exchange-bot-flow-2782`).

## Architecture

**Wiring (`bot.py`)**: loads `Settings` from env → opens `Database` (orders) and `CcStore` (`cryptocards.json` next to the orders DB) → builds receipt checker, `RateService` (with `on_alert` → `INFO_CHAT_ID`, falling back to a DM to every `ADMIN_IDS` if unset or the send fails), `OrderService` → packs them into `AppContext`. `ContextMiddleware` injects `ctx`, `settings`, `orders`, `db`, `rates` into every handler's kwargs — handlers receive dependencies by parameter name. Two background loops run alongside polling: `expire_loop` (60s, expires overdue `awaiting_payment` orders and notifies clients) and `rates_loop` (`RATE_REFRESH_SEC`, default and min 15s, fixed wall-clock cadence — a slow refresh doesn't push the schedule back).

**Layering**:
- `exchange/statuses.py` — single source of truth for the order state machine: `OrderStatus`, `ALLOWED_TRANSITIONS`, RU labels, and the status sets for support/admin queues and "active client order". Changing flow starts here.
- `exchange/services.py` (`OrderService`) — all domain operations and validation; raises `OrderError` with a user-facing Russian message which handlers show verbatim. **`_transition()` only validates** against `ALLOWED_TRANSITIONS`; the actual status write is done by the subsequent `db.update_fields(status=...)` call, so new operations must do both. `cancel()` uses a looser check (allows from `expired`).
- `exchange/db.py` — raw aiosqlite, one `orders` table. Schema is `CREATE TABLE IF NOT EXISTS` with **no migrations**: adding a column requires an explicit `ALTER TABLE` path for existing DBs. `update_fields(**kw)` is the generic writer (converts `OrderStatus` and `extra` → `extra_json`). A client may have only one order in `CLIENT_VISIBLE_ACTIVE` statuses. Public IDs look like `EX-XXXXXX`.
- `exchange/models.py` — `Order` dataclass; `has_usdt_address` (USDT address is optional at creation and required before payout); `usdt_exact` (stored payout amount without trailing zeros).
- `exchange/staff_card.py` — `staff_card(order, owner=..., show_owner=...)`: the staff (support/admin) order card, "list with icons" style, used both in the work group and in staff DMs. Keyboards: `keyboards.staff_order_kb()` (one main action per status on top, secondary buttons two per row); `support_order_kb` / `staff_card_kb` are thin wrappers (DM / group).
- `exchange/handlers/` — one aiogram `Router` per role; registration order in `handlers/__init__.py` matters, `fallback` must stay last (it catches any message in default state and shows the menu). `qr_tool.py` exists but is **not registered** (SBP QR flow is disabled in the exchange flow).
- `exchange/keyboards.py` — inline keyboards are built per order status; callback data format is `<scope>:<action>:<order_id>` (`client:`, `support:`, `admin:`, `wallet:`), matched via `F.data.startswith(...)`. Role checks are done inside each handler (`_require_support` / `_require_admin`), not by filters.
- `exchange/staff_panel.py` + `handlers/staff.py` — staff work group (`STAFF_CHAT_ID`; unset → old behaviour, DM notifications). `OrderService.on_change` (set via the `@_notifies` decorator on every mutating method) calls `StaffPanel.sync(order)`, which keeps **one card per order** in the group: edited in place, but deleted + re-sent ("bumped", so people get a notification) when the status enters `ATTENTION_STATUSES`. Card message ids live in table `staff_cards`; order ownership ("🙋 Взять", `staff:take/release`) in `order_owners` — both separate tables, so no migration of `orders`. Support actions call `panel.ensure_owner()` (auto-takes a free order; others are refused, admins bypass). Any text input started from a group button goes to the staff member's **private chat** via `start_staff_input()` / `dm_state()` (FSM key for the DM). All message routers except `staff` are filtered to private chats in `handlers/__init__.py`. `/stats` (`exchange/stats.py`) aggregates today / 7 / 30 days (Moscow), `/chatid` prints the group id. **Topics mode** (auto when the group `is_forum`, checked once via `get_chat`): each order gets its own forum topic (table `staff_topics`) named `<status icon> EX-… · sum ₽`; the card is pinned there and edited in place (no bump), status/owner changes are posted as history lines, the PDF receipt is re-uploaded as `EX-…_<sum>.pdf` and the payment video posted as soon as they arrive (posted ids stored to avoid duplicates), closed orders close the topic. If topic creation fails (bot lacks "Manage topics") it falls back to the old general-chat card. That per-order layout is `STAFF_TOPIC_MODE=order`; the default is `client` (below). Enabling topics on a basic group migrates it to a supergroup with a new id — `STAFF_CHAT_ID` must be updated (the bot logs the new id).
- **Client topics** (`STAFF_TOPIC_MODE=client`, default; `exchange/client_topics.py` + `handlers/client_chat.py`): one forum topic per client (table `client_topics`), titled `<icon> Name @username` where the icon is the active order's `TOPIC_ICONS` status (💬 = no active order), so the topic list still shows what needs action. `StaffPanel._sync_client_topic` puts every order of the client there: pinned card (still `staff_cards`, unpinned when the order closes), status/owner lines prefixed with the order id, receipt and video (posted-state in `client_order_posts`). The topic is never closed. When an order first lands in a client topic, its old per-order topic is closed with a "moved" note (switch from `order` mode). Chat relay: the client's off-script messages in default state (`fallback.relay_to_support`) are copied into the topic (text as `👤 …`, media via `copy_message`), with a throttled "передали оператору" ack; it calls `screen.detach_step()` so the question and the order screen are not deleted. A support member's message in the topic goes to the client from the bot (`💬 Поддержка …`, 👍 reaction = delivered, reply on failure); `!` prefix = internal note (👀); `/history` exports the log. Everything (in/out/note/order events) is also written to `chat_log` so history survives a deleted topic; a deleted topic is recreated on the next send (`ClientTopics.send`). Sends go through `tg_call` (waits on `RetryAfter`). The bot must be a group admin, otherwise Telegram doesn't deliver plain group messages to it. "Поддержка" help text says "write here" instead of linking `SUPPORT_CONTACT` in this mode (`common.chat_with_bot`). Planned later: separate clients group (variant with order topics in the work group + client topics elsewhere).
- `exchange/client_card.py` — `client_card(order)`: the client-facing order text (status title + "what's next" hint per status, requisites block with MSK deadline, HTML-escaped user input). Two styles switched by `CLIENT_CARD_STYLE` (`minimal` | `steps`). All client messages/notifications use it; staff see `staff_card()` instead.
- `exchange/screen.py` — "one screen" UX: a bot-session request middleware deletes the bot's messages from the user's previous step (plus the message whose button was pressed) after the first send of a new step. A step = one incoming update in a private chat (tracked via a ContextVar set by an outer update middleware). The user's own text message of the step is deleted too (documents/photos — receipts — are kept). Not touched: notifications to other chats / from background loops, and the latest message carrying a `ReplyKeyboardMarkup` (deleting it would remove the bottom menu keyboard). Tracking is in memory. Handlers don't need to do anything — just send messages as usual.
- Payment deadline: `PAYMENT_TTL_MINUTES` (30) after requisites; support button "⏳ Продлить время оплаты" (`support:extend:<id>` → `OrderService.extend_payment`) sets it to requisites_at + `PAYMENT_TTL_EXTENDED_MINUTES` (60) once (`extra.deadline_extended`). "Оплатить заново" (`support_request_new_payment`) resets the deadline to now + TTL.
- Order age timer: `ORDER_MAX_AGE_HOURS` (8, `0` = off) from `created_at`, checked by `expire_loop` every 60s via `OrderService.handle_stale()`. Unpaid statuses (`statuses.STALE_AUTO_CANCEL`: awaiting requisites / payment) are cancelled through `cancel()` (so `on_change` updates the card/topic) with reason «Не оплачена за N ч…», the client gets `client_card`, and `staff_card.stale_cancel_alert` goes to `INFO_CHAT_ID`. Possibly-paid statuses (`STALE_ALERT_ONLY`: receipt / review / payout / dispute) are never auto-cancelled — one `stale_hold_alert` per order (`extra.stale_alerted`). Alerts share `bot.send_info` with the CC rate alerts.
- `exchange/states.py` — FSM states. Storage is `MemoryStorage`, so in-progress dialogs are lost on restart. Admin dispute/cancel reuses `SupportNote` state, whose finishing handler lives in `support.py`.

**Rates (`exchange/rates/`)**: `RateService.refresh()` fetches Rapira (public API, aiohttp with curl `--http1.1` fallback) and the CryptoCards rate, then stores an immutable `RateSnapshot`. If Rapira fails, the previous good Rapira value is kept rather than falling back to `USDT_RATE_RUB`.

**CryptoCards rate (`exchange/rates/cryptocards.py`)** — the only CC source (the old Bybit P2P proxy was removed: Bybit returns no ads). The bot repeats the cabinet page's own request `GET CRYPTOCARDS_API_URL` with headers `x-token`/`x-ukey` (Local Storage `token`/`ukey`) and reads `CRYPTOCARDS_RATE_FIELD` (field name searched at any depth, or a dotted path `data.rate`).
- `interpret_response()` is a pure function that classifies every failure as `CcFetchError.kind`: `auth` (401/403, login page, `success:false`, auth words), `network` (timeouts, 5xx, 429; `fetch_cryptocards_rate` can retry, but the tracker uses `attempts=1` and a 10s timeout — one check = one request), `format`, `config` (no token), `sanity` (rate outside 30–300 or an unconfirmed jump). Format errors list response keys, never values (the account response holds personal data).
- `CcRateTracker` (`RateService.cc`) owns the CC state: the last good rate is used for `CC_MAX_AGE_MINUTES` (30) after it was received, then `snapshot.cryptocards=None` → pricing falls back to Rapira + markup. A jump > `CC_MAX_JUMP_PERCENT` (5%) vs the last good rate is accepted only when the next reading confirms it (within 1%). It builds alerts (`take_alert()`) after 3 failed checks in a row of any kind (`ALERT_AFTER_FAILURES`), repeated at most hourly, plus a recovery message. `refresh()` runs Rapira concurrently with the CC check and caps Rapira at `RATE_REFRESH_SEC − 2` s so its retries never delay CC.
- Token priority: one sent via `/cctoken` (stored in `CcStore`, `data/cryptocards.json`, chmod 600, also persists the last good rate across restarts) beats `CRYPTOCARDS_TOKEN`/`CRYPTOCARDS_UKEY` from env. `set_credentials()` verifies the token with a live request and saves only if it works (or if the cabinet is unreachable — then it saves with a warning). Without a ukey argument the previous ukey is kept.
- Admin commands live in `handlers/cc_admin.py` (router registered right after `staff`, before every stateful router, so they work in any FSM state): `/cctoken TOKEN UKEY` (deletes the message, private chat only), `/cc` (status, masked token).

Pricing logic is pure functions in `pricing.py`:
- Business model: the operator takes payout orders on CryptoCards; for each RUB payout CC credits USDT at the CC rate **plus `CC_EDGE_PERCENT` (2%) income on top**, so the real cost of 1 USDT is `cost = CC / (1 + edge%)` (`effective_cc_cost`). "Margin" in code == the operator's income %.
- `cc` formula (default, `RATE_FORMULA=cc`): client rate = `cost × (1 + TARGET_INCOME_PERCENT/100)` − amount discount (>30k / >40k tiers). Income 2% → client rate == CC rate. No CC rate at all → fallback Rapira + `MARKUP_RUB_DEFAULT` (quote formula `rapira+…`, `margin_ok=None`, staff card warns). `income_percent` is stored in `extra`.
- `spread` formula (old): client rate = Rapira + `MARKUP_RUB_DEFAULT` − amount discount; CC only for margin. Margin is checked against `MIN_MARGIN_PERCENT` (≤40k) / `MIN_MARGIN_PERCENT_40K`. Low margin does not block order creation — it only sets `margin_ok=False`, which changes support's buttons/warnings.
- `scripts/update_rate_env_on_vps.sh` force-upserts `RATE_FORMULA=cc` and adds `TARGET_INCOME_PERCENT` / `SUPPORT_CONTACT` only if missing.
- `max|min|avg` are legacy formulas (`combine_rates_legacy` + `SPREAD_PERCENT`).
- `RATE_MODE=static` uses `USDT_RATE_RUB × (1+SPREAD_PERCENT%)` with the same amount discounts.

The quote at order creation is persisted into `orders.extra_json` (`RateQuote.to_extra()`: rapira, cryptocards, effective_cost, margin_percent, margin_ok, …); support's "Изменить курс" recomputes margin via `reevaluate_margin` and updates `rate`, `amount_usdt` and `extra`.

**Receipt check (`exchange/receipt/`)**: `ReceiptChecker` protocol; `factory.build_receipt_checker` picks by `RECEIPT_PROVIDER`: `mock` (fails if filename/mime contains `fail` or bytes contain `FAIL_RECEIPT`) or `http`/`fraudex`/`api` (multipart POST to `RECEIPT_API_URL`, tolerant success detection over several response shapes). A failed or errored check moves the order to `receipt_rejected`, never blocks it — support can still approve manually. `RECEIPT_FAIL_OPEN_TO_SUPPORT` is parsed into Settings but currently unused.

## Conventions / gotchas

- `Settings` is a frozen dataclass without defaults: adding a field means updating `load_settings()`, `.env.example`, and the `_settings()` helper in `test_exchange.py` (otherwise tests break).
- Telegram messages use `parse_mode="HTML"`; notifications to other users are wrapped in `try/except` + `logger.exception` so one failed send doesn't break the flow.
- Datetimes are stored as UTC ISO strings (`models.iso` / `parse_dt`); daily rate averages use Europe/Moscow.
