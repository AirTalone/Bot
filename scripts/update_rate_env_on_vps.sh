#!/usr/bin/env bash
# Обновление кода + ключей формулы курса на VPS.
# Запуск на сервере из /opt/exchange-bot:
#   bash scripts/update_rate_env_on_vps.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/exchange-bot}"
BRANCH="${REPO_BRANCH:-cursor/exchange-bot-flow-2782}"
cd "$APP_DIR"

# Сначала скачиваем новый код, потом перезапускаем ЭТОТ скрипт уже новой версии:
# bash читает файл по ходу выполнения, и без перезапуска новые шаги сработали бы
# только со второго раза.
if [[ "${EXCHANGE_BOT_SCRIPT_UPDATED:-}" != "1" ]]; then
  echo "==> git fetch/checkout $BRANCH"
  git fetch origin "$BRANCH"
  git checkout "$BRANCH"
  git pull --ff-only origin "$BRANCH"
  exec env EXCHANGE_BOT_SCRIPT_UPDATED=1 bash "$APP_DIR/scripts/update_rate_env_on_vps.sh" "$@"
fi

if [[ ! -f .env ]]; then
  echo "Нет .env в $APP_DIR"
  exit 1
fi

upsert() {
  local key="$1" value="$2"
  if grep -q "^${key}=" .env; then
    sed -i "s|^${key}=.*|${key}=${value}|" .env
  else
    printf '%s=%s\n' "$key" "$value" >> .env
  fi
}

# Записать ключ, только если его ещё нет (не затирать ваши настройки)
add_if_missing() {
  local key="$1" value="$2"
  if ! grep -q "^${key}=" .env; then
    printf '%s=%s\n' "$key" "$value" >> .env
  fi
}

echo "==> обновляю ключи формулы в .env"
upsert RATE_MODE auto
# Формулу курса не перезаписываем: cc (старая) или market (CC + наценка, рынок, мин. прибыль)
add_if_missing RATE_FORMULA cc
add_if_missing TARGET_INCOME_PERCENT 1.25
add_if_missing SUPPORT_CONTACT Georgina771
# Темы в рабочей группе: client — тема на клиента (переписка + заявки), order — тема на заявку
add_if_missing STAFF_TOPIC_MODE client
# Чат инфы для алертов курса CC (пусто — админам в личку). ID — /chatid в том чате
add_if_missing INFO_CHAT_ID ""
# Главный админ (/team) и его канал для изменений в команде и алертов
add_if_missing OWNER_IDS ""
add_if_missing OWNER_CHAT_ID ""
# Комиссия сети (платит клиент), доля тимлида, Google Таблица бухгалтерии
add_if_missing NETWORK_FEE_USDT 1
add_if_missing TEAMLEAD_PERCENT 10
add_if_missing GSHEET_ID ""
add_if_missing GSHEET_CREDENTIALS data/google-sa.json
# Формула market: CC + наценка; не дешевле / не дороже Rapira; минимум чистой прибыли
add_if_missing CC_MARKUP_RUB 0.63
add_if_missing MARKET_MIN_OVER_RUB 0.6
add_if_missing MARKET_MAX_OVER_RUB 1.2
add_if_missing MIN_NET_PROFIT_PERCENT 1
# Тихий режим: вторая формула считается рядом и пишется в лог (сравнить перед включением)
add_if_missing RATE_SHADOW 1
# История заявок CC (фактический доход) — только рабочий аккаунт 2; аккаунт 1 — только курс
add_if_missing CC_HISTORY_ACCOUNTS 2
upsert RATE_REFRESH_SEC 15
# Автопроверка PDF-чеков: заглушку (mock) меняем на свою проверку; http/local не трогаем
if ! grep -q "^RECEIPT_PROVIDER=" .env || grep -q "^RECEIPT_PROVIDER=mock" .env; then
  upsert RECEIPT_PROVIDER local
fi
upsert MARKUP_RUB_DEFAULT 1
upsert CC_EDGE_PERCENT 2
upsert AMOUNT_TIER_30K 30000
upsert AMOUNT_TIER_40K 40000
upsert AMOUNT_DISCOUNT_30K 0.2
upsert AMOUNT_DISCOUNT_40K 0.3
upsert MIN_MARGIN_PERCENT 1
upsert MIN_MARGIN_PERCENT_40K 0.5

if [[ -x .venv/bin/pip ]]; then
  .venv/bin/pip install -q -r requirements.txt
fi

echo "==> smoke_quote"
if ! .venv/bin/python scripts/smoke_quote.py; then
  echo "WARN: smoke_quote упал — всё равно перезапускаю бота"
fi

echo "==> restart exchange-bot"
systemctl restart exchange-bot
systemctl --no-pager --full status exchange-bot | head -20

echo "Готово. В Telegram: /rate и тестовая заявка."
