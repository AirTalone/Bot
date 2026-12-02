"""SQLite-хранилище заявок (aiosqlite)."""

from __future__ import annotations

import json
import secrets
import string
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import aiosqlite

from exchange.models import Order, Requisites, iso, parse_dt, utcnow
from exchange.statuses import OrderStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT NOT NULL UNIQUE,
    client_tg_id INTEGER NOT NULL,
    client_username TEXT,
    amount_rub REAL NOT NULL,
    amount_usdt REAL NOT NULL,
    rate REAL NOT NULL,
    usdt_address TEXT NOT NULL,
    status TEXT NOT NULL,
    requisites_bank TEXT,
    requisites_detail TEXT,
    requisites_holder TEXT,
    requisites_sbp_url TEXT,
    requisites_by INTEGER,
    requisites_at TEXT,
    payment_deadline_at TEXT,
    receipt_file_id TEXT,
    receipt_file_unique_id TEXT,
    receipt_check_status TEXT,
    receipt_check_message TEXT,
    receipt_check_raw TEXT,
    support_reviewed_by INTEGER,
    support_reviewed_at TEXT,
    support_note TEXT,
    payout_txid TEXT,
    payout_by INTEGER,
    payout_at TEXT,
    cancel_reason TEXT,
    extra_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_orders_client ON orders(client_tg_id);
CREATE INDEX IF NOT EXISTS idx_orders_deadline ON orders(payment_deadline_at);

-- Карточка заявки в рабочей группе сотрудников (одно сообщение на заявку)
CREATE TABLE IF NOT EXISTS staff_cards (
    order_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    status TEXT NOT NULL
);

-- Доверенные клиенты: им не нужно присылать видео перевода
-- Разовые исключения «принять без видео» (клиент не доверенный):
-- в следующей заявке клиента предупреждаем, что видео обязательно
CREATE TABLE IF NOT EXISTS video_waivers (
    client_tg_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    by_tg_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (client_tg_id, order_id)
);

-- Сотрудники, добавленные главным админом через бота (/team)
CREATE TABLE IF NOT EXISTS team_members (
    tg_id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,
    name TEXT,
    added_by INTEGER,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trusted_clients (
    tg_id INTEGER PRIMARY KEY,
    username TEXT,
    added_by INTEGER NOT NULL,
    added_at TEXT NOT NULL
);

-- Кто из сотрудников ведёт заявку (кнопка «Взять»)
CREATE TABLE IF NOT EXISTS order_owners (
    order_id INTEGER PRIMARY KEY,
    tg_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    taken_at TEXT NOT NULL
);

-- Тема (топик) заявки в рабочей группе-форуме: карточка, чек, видео, история
CREATE TABLE IF NOT EXISTS staff_topics (
    order_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    receipt_posted TEXT,          -- file_unique_id чека, уже выложенного в тему
    video_posted TEXT,            -- file_id видео, уже выложенного в тему
    owner_id INTEGER,             -- кто вёл заявку при прошлой синхронизации
    closed INTEGER NOT NULL DEFAULT 0
);

-- Режим «тема на клиента» (STAFF_TOPIC_MODE=client): одна тема на клиента
CREATE TABLE IF NOT EXISTS client_topics (
    client_tg_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    name TEXT NOT NULL DEFAULT '',     -- имя клиента в Telegram
    username TEXT,                     -- @username без @
    title TEXT NOT NULL DEFAULT '',    -- текущее название темы
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_client_topics_thread ON client_topics(chat_id, thread_id);

-- Что по заявке уже выложено в тему клиента (карточка лежит в staff_cards)
CREATE TABLE IF NOT EXISTS client_order_posts (
    order_id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    receipt_posted TEXT,
    video_posted TEXT,
    owner_id INTEGER
);

-- Отпечатки чеков: тот же файл (sha256) или тот же номер операции
-- в другой заявке = повтор чека (автопроверка RECEIPT_PROVIDER=local)
-- Служебные отметки (например, за какой день уже отправлена сводка)
CREATE TABLE IF NOT EXISTS app_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Наша заявка ↔ заявка CryptoCards (номер CC уникален)
CREATE TABLE IF NOT EXISTS cc_links (
    cc_id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL,
    account TEXT,
    linked_at TEXT NOT NULL
);

-- Какие заявки уже выгружены в Google Таблицу
CREATE TABLE IF NOT EXISTS sheet_exports (
    order_id INTEGER PRIMARY KEY,
    exported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipt_prints (
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, value, order_id)
);

-- Вся переписка с клиентом и события заявок (копия на случай удаления темы)
CREATE TABLE IF NOT EXISTS chat_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    client_tg_id INTEGER NOT NULL,
    direction TEXT NOT NULL,           -- in: клиент · out: поддержка клиенту · note: заметка · event: заявка
    author_id INTEGER,
    author_name TEXT,
    kind TEXT NOT NULL,                -- text / photo / document / video / voice / ...
    text TEXT,
    file_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_log_client ON chat_log(client_tg_id, id);
"""

CLIENT_TOPIC_FIELDS = frozenset({"name", "username", "title"})
CLIENT_POST_FIELDS = frozenset({"receipt_posted", "video_posted", "owner_id"})

# Поля staff_topics, которые можно менять через update_staff_topic
STAFF_TOPIC_FIELDS = frozenset(
    {"title", "receipt_posted", "video_posted", "owner_id", "closed"}
)


def _new_public_id() -> str:
    alphabet = string.ascii_uppercase + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(6))
    return f"EX-{body}"


def _client_filter(
    client_tg_id: int, statuses: Iterable[OrderStatus] | None
) -> tuple[str, tuple]:
    """WHERE для заявок клиента, по желанию — только с этими статусами."""
    if statuses is None:
        return "client_tg_id = ?", (client_tg_id,)
    values = [OrderStatus(s).value for s in statuses]
    placeholders = ",".join("?" for _ in values) or "NULL"
    return (
        f"client_tg_id = ? AND status IN ({placeholders})",
        (client_tg_id, *values),
    )


def _row_to_order(row: aiosqlite.Row) -> Order:
    extra_raw = row["extra_json"] or "{}"
    try:
        extra = json.loads(extra_raw)
    except json.JSONDecodeError:
        extra = {}
    return Order(
        id=row["id"],
        public_id=row["public_id"],
        client_tg_id=row["client_tg_id"],
        client_username=row["client_username"],
        amount_rub=row["amount_rub"],
        amount_usdt=row["amount_usdt"],
        rate=row["rate"],
        usdt_address=row["usdt_address"],
        status=OrderStatus(row["status"]),
        created_at=parse_dt(row["created_at"]) or utcnow(),
        updated_at=parse_dt(row["updated_at"]) or utcnow(),
        requisites_bank=row["requisites_bank"],
        requisites_detail=row["requisites_detail"],
        requisites_holder=row["requisites_holder"],
        requisites_sbp_url=row["requisites_sbp_url"],
        requisites_by=row["requisites_by"],
        requisites_at=parse_dt(row["requisites_at"]),
        payment_deadline_at=parse_dt(row["payment_deadline_at"]),
        receipt_file_id=row["receipt_file_id"],
        receipt_file_unique_id=row["receipt_file_unique_id"],
        receipt_check_status=row["receipt_check_status"],
        receipt_check_message=row["receipt_check_message"],
        receipt_check_raw=row["receipt_check_raw"],
        support_reviewed_by=row["support_reviewed_by"],
        support_reviewed_at=parse_dt(row["support_reviewed_at"]),
        support_note=row["support_note"],
        payout_txid=row["payout_txid"],
        payout_by=row["payout_by"],
        payout_at=parse_dt(row["payout_at"]),
        cancel_reason=row["cancel_reason"],
        extra=extra,
    )


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def create_order(
        self,
        *,
        client_tg_id: int,
        client_username: str | None,
        amount_rub: float,
        amount_usdt: float,
        rate: float,
        usdt_address: str,
        extra: dict | None = None,
    ) -> Order:
        now = iso(utcnow())
        public_id = _new_public_id()
        extra_json = json.dumps(extra or {}, ensure_ascii=False)
        for _ in range(5):
            try:
                cursor = await self.conn.execute(
                    """
                    INSERT INTO orders (
                        public_id, client_tg_id, client_username,
                        amount_rub, amount_usdt, rate, usdt_address,
                        status, extra_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        public_id,
                        client_tg_id,
                        client_username,
                        amount_rub,
                        amount_usdt,
                        rate,
                        usdt_address,
                        OrderStatus.AWAITING_REQUISITES.value,
                        extra_json,
                        now,
                        now,
                    ),
                )
                await self.conn.commit()
                return await self.get_order_by_id(cursor.lastrowid)  # type: ignore[arg-type]
            except aiosqlite.IntegrityError:
                public_id = _new_public_id()
        raise RuntimeError("Failed to allocate unique public_id")

    async def get_order_by_id(self, order_id: int) -> Order | None:
        cursor = await self.conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        )
        row = await cursor.fetchone()
        return _row_to_order(row) if row else None

    async def get_order_by_public_id(self, public_id: str) -> Order | None:
        cursor = await self.conn.execute(
            "SELECT * FROM orders WHERE public_id = ?", (public_id.upper(),)
        )
        row = await cursor.fetchone()
        return _row_to_order(row) if row else None

    async def list_by_statuses(
        self, statuses: Iterable[OrderStatus], *, limit: int = 20
    ) -> list[Order]:
        status_values = [s.value for s in statuses]
        if not status_values:
            return []
        placeholders = ",".join("?" for _ in status_values)
        cursor = await self.conn.execute(
            f"""
            SELECT * FROM orders
            WHERE status IN ({placeholders})
            ORDER BY id ASC
            LIMIT ?
            """,
            (*status_values, limit),
        )
        rows = await cursor.fetchall()
        return [_row_to_order(r) for r in rows]

    async def list_client_orders(
        self,
        client_tg_id: int,
        *,
        limit: int = 10,
        offset: int = 0,
        statuses: Iterable[OrderStatus] | None = None,
    ) -> list[Order]:
        where, params = _client_filter(client_tg_id, statuses)
        cursor = await self.conn.execute(
            f"""
            SELECT * FROM orders
            WHERE {where}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        )
        rows = await cursor.fetchall()
        return [_row_to_order(r) for r in rows]

    async def count_client_orders(
        self, client_tg_id: int, *, statuses: Iterable[OrderStatus] | None = None
    ) -> int:
        where, params = _client_filter(client_tg_id, statuses)
        cursor = await self.conn.execute(
            f"SELECT COUNT(*) FROM orders WHERE {where}", params
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def active_client_order(self, client_tg_id: int) -> Order | None:
        from exchange.statuses import CLIENT_VISIBLE_ACTIVE

        statuses = list(CLIENT_VISIBLE_ACTIVE)
        placeholders = ",".join("?" for _ in statuses)
        cursor = await self.conn.execute(
            f"""
            SELECT * FROM orders
            WHERE client_tg_id = ? AND status IN ({placeholders})
            ORDER BY id DESC
            LIMIT 1
            """,
            (client_tg_id, *[s.value for s in statuses]),
        )
        row = await cursor.fetchone()
        return _row_to_order(row) if row else None

    async def update_fields(self, order_id: int, **fields: object) -> Order:
        if not fields:
            order = await self.get_order_by_id(order_id)
            if order is None:
                raise KeyError(order_id)
            return order

        fields = dict(fields)
        fields["updated_at"] = iso(utcnow())
        if "status" in fields and isinstance(fields["status"], OrderStatus):
            fields["status"] = fields["status"].value
        if "extra" in fields:
            fields["extra_json"] = json.dumps(fields.pop("extra"), ensure_ascii=False)

        columns = ", ".join(f"{key} = ?" for key in fields)
        await self.conn.execute(
            f"UPDATE orders SET {columns} WHERE id = ?",
            (*fields.values(), order_id),
        )
        await self.conn.commit()
        order = await self.get_order_by_id(order_id)
        if order is None:
            raise KeyError(order_id)
        return order

    async def assign_requisites(
        self,
        order_id: int,
        *,
        support_tg_id: int,
        requisites: Requisites,
        ttl_minutes: int,
    ) -> Order:
        now = utcnow()
        deadline = now + timedelta(minutes=ttl_minutes)
        return await self.update_fields(
            order_id,
            status=OrderStatus.AWAITING_PAYMENT,
            requisites_bank=requisites.bank,
            requisites_detail=requisites.detail,
            requisites_holder=requisites.holder or None,
            requisites_sbp_url=requisites.sbp_url or None,
            requisites_by=support_tg_id,
            requisites_at=iso(now),
            payment_deadline_at=iso(deadline),
        )

    async def list_orders_since(self, since: datetime) -> list[Order]:
        """Заявки, созданные начиная с момента since (для статистики)."""
        cursor = await self.conn.execute(
            "SELECT * FROM orders WHERE created_at >= ? ORDER BY id ASC",
            (iso(since),),
        )
        rows = await cursor.fetchall()
        return [_row_to_order(r) for r in rows]

    # ----- Карточки в группе сотрудников -----

    async def get_staff_card(self, order_id: int) -> tuple[int, int, str] | None:
        """(chat_id, message_id, status) или None."""
        cursor = await self.conn.execute(
            "SELECT chat_id, message_id, status FROM staff_cards WHERE order_id = ?",
            (order_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return int(row["chat_id"]), int(row["message_id"]), str(row["status"])

    async def set_staff_card(
        self, order_id: int, *, chat_id: int, message_id: int, status: str
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO staff_cards (order_id, chat_id, message_id, status)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                message_id = excluded.message_id,
                status = excluded.status
            """,
            (order_id, chat_id, message_id, status),
        )
        await self.conn.commit()

    # ----- Темы заявок в группе-форуме -----

    async def get_staff_topic(self, order_id: int) -> dict | None:
        cursor = await self.conn.execute(
            "SELECT * FROM staff_topics WHERE order_id = ?", (order_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def create_staff_topic(
        self, order_id: int, *, chat_id: int, thread_id: int, title: str
    ) -> dict:
        await self.conn.execute(
            """
            INSERT INTO staff_topics (order_id, chat_id, thread_id, title)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                thread_id = excluded.thread_id,
                title = excluded.title,
                receipt_posted = NULL,
                video_posted = NULL,
                owner_id = NULL,
                closed = 0
            """,
            (order_id, chat_id, thread_id, title),
        )
        await self.conn.commit()
        return await self.get_staff_topic(order_id)  # type: ignore[return-value]

    async def update_staff_topic(self, order_id: int, **fields) -> None:
        unknown = set(fields) - STAFF_TOPIC_FIELDS
        if unknown:
            raise ValueError(f"unknown staff_topics fields: {unknown}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        await self.conn.execute(
            f"UPDATE staff_topics SET {assignments} WHERE order_id = ?",
            (*fields.values(), order_id),
        )
        await self.conn.commit()

    # ----- Темы клиентов (STAFF_TOPIC_MODE=client) -----

    async def get_client_topic(self, client_tg_id: int) -> dict | None:
        cursor = await self.conn.execute(
            "SELECT * FROM client_topics WHERE client_tg_id = ?", (client_tg_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def find_client_by_thread(self, chat_id: int, thread_id: int) -> dict | None:
        cursor = await self.conn.execute(
            "SELECT * FROM client_topics WHERE chat_id = ? AND thread_id = ?",
            (chat_id, thread_id),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def save_client_topic(
        self,
        client_tg_id: int,
        *,
        chat_id: int,
        thread_id: int,
        name: str,
        username: str | None,
        title: str,
    ) -> dict:
        await self.conn.execute(
            """
            INSERT INTO client_topics
                (client_tg_id, chat_id, thread_id, name, username, title, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client_tg_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                thread_id = excluded.thread_id,
                name = excluded.name,
                username = excluded.username,
                title = excluded.title,
                created_at = excluded.created_at
            """,
            (client_tg_id, chat_id, thread_id, name, username, title, iso(utcnow())),
        )
        await self.conn.commit()
        return await self.get_client_topic(client_tg_id)  # type: ignore[return-value]

    async def update_client_topic(self, client_tg_id: int, **fields) -> None:
        unknown = set(fields) - CLIENT_TOPIC_FIELDS
        if unknown:
            raise ValueError(f"unknown client_topics fields: {unknown}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        await self.conn.execute(
            f"UPDATE client_topics SET {assignments} WHERE client_tg_id = ?",
            (*fields.values(), client_tg_id),
        )
        await self.conn.commit()

    async def delete_client_topic(self, client_tg_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM client_topics WHERE client_tg_id = ?", (client_tg_id,)
        )
        await self.conn.commit()

    async def get_client_order_post(self, order_id: int) -> dict | None:
        cursor = await self.conn.execute(
            "SELECT * FROM client_order_posts WHERE order_id = ?", (order_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def save_client_order_post(
        self, order_id: int, *, chat_id: int, thread_id: int
    ) -> dict:
        await self.conn.execute(
            """
            INSERT INTO client_order_posts (order_id, chat_id, thread_id)
            VALUES (?, ?, ?)
            ON CONFLICT(order_id) DO UPDATE SET
                chat_id = excluded.chat_id,
                thread_id = excluded.thread_id,
                receipt_posted = NULL,
                video_posted = NULL,
                owner_id = NULL
            """,
            (order_id, chat_id, thread_id),
        )
        await self.conn.commit()
        return await self.get_client_order_post(order_id)  # type: ignore[return-value]

    async def update_client_order_post(self, order_id: int, **fields) -> None:
        unknown = set(fields) - CLIENT_POST_FIELDS
        if unknown:
            raise ValueError(f"unknown client_order_posts fields: {unknown}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        await self.conn.execute(
            f"UPDATE client_order_posts SET {assignments} WHERE order_id = ?",
            (*fields.values(), order_id),
        )
        await self.conn.commit()

    async def find_receipt_print(
        self, prints: list[tuple[str, str]], *, exclude_order_id: int
    ) -> tuple[str, int] | None:
        """Первый отпечаток чека, уже встречавшийся в другой заявке: (kind, order_id)."""
        for kind, value in prints:
            async with self.conn.execute(
                "SELECT order_id FROM receipt_prints WHERE kind=? AND value=? AND order_id<>? "
                "ORDER BY created_at LIMIT 1",
                (kind, value, exclude_order_id),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                return kind, int(row[0])
        return None

    async def save_receipt_prints(self, order_id: int, prints: list[tuple[str, str]]) -> None:
        now = utcnow().isoformat()
        await self.conn.executemany(
            "INSERT OR IGNORE INTO receipt_prints (kind, value, order_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            [(kind, value, order_id, now) for kind, value in prints],
        )
        await self.conn.commit()

    async def add_chat_log(
        self,
        client_tg_id: int,
        *,
        direction: str,
        kind: str,
        text: str | None = None,
        file_id: str | None = None,
        author_id: int | None = None,
        author_name: str | None = None,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO chat_log
                (client_tg_id, direction, author_id, author_name, kind, text, file_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (client_tg_id, direction, author_id, author_name, kind, text, file_id,
             iso(utcnow())),
        )
        await self.conn.commit()

    async def list_chat_log(self, client_tg_id: int) -> list[dict]:
        cursor = await self.conn.execute(
            "SELECT * FROM chat_log WHERE client_tg_id = ? ORDER BY id", (client_tg_id,)
        )
        return [dict(r) for r in await cursor.fetchall()]

    # ----- Кто ведёт заявку -----

    async def get_owner(self, order_id: int) -> tuple[int, str] | None:
        """(tg_id, имя) сотрудника, который ведёт заявку, или None."""
        cursor = await self.conn.execute(
            "SELECT tg_id, name FROM order_owners WHERE order_id = ?", (order_id,)
        )
        row = await cursor.fetchone()
        return (int(row["tg_id"]), str(row["name"])) if row else None

    async def take_order(self, order_id: int, *, tg_id: int, name: str) -> tuple[int, str]:
        """
        Закрепить заявку за сотрудником, если она свободна.
        Возвращает фактического владельца (если успел другой — его).
        """
        await self.conn.execute(
            """
            INSERT OR IGNORE INTO order_owners (order_id, tg_id, name, taken_at)
            VALUES (?, ?, ?, ?)
            """,
            (order_id, tg_id, name, iso(utcnow())),
        )
        await self.conn.commit()
        owner = await self.get_owner(order_id)
        assert owner is not None
        return owner

    async def release_order(self, order_id: int) -> None:
        await self.conn.execute("DELETE FROM order_owners WHERE order_id = ?", (order_id,))
        await self.conn.commit()

    # ----- Бухгалтерия -----

    async def list_completed_between(self, start: datetime, end: datetime) -> list[Order]:
        """Завершённые заявки, выплаченные в [start, end)."""
        cursor = await self.conn.execute(
            "SELECT * FROM orders WHERE status = ? AND payout_at >= ? AND payout_at < ? "
            "ORDER BY payout_at ASC",
            (OrderStatus.COMPLETED.value, iso(start), iso(end)),
        )
        return [_row_to_order(r) for r in await cursor.fetchall()]

    async def count_cancelled_between(self, start: datetime, end: datetime) -> int:
        cursor = await self.conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status IN (?, ?) AND updated_at >= ? AND updated_at < ?",
            (OrderStatus.CANCELLED.value, OrderStatus.EXPIRED.value, iso(start), iso(end)),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def list_orders_for_cc_link(self, since: datetime) -> list[Order]:
        """Оплаченные заявки (проверка / выплата / завершены) с реквизитами после since."""
        statuses = [
            OrderStatus.CHECKING_RECEIPT.value, OrderStatus.RECEIPT_REJECTED.value,
            OrderStatus.AWAITING_SUPPORT_REVIEW.value, OrderStatus.AWAITING_PAYOUT.value,
            OrderStatus.COMPLETED.value, OrderStatus.DISPUTED.value,
        ]
        marks = ",".join("?" * len(statuses))
        cursor = await self.conn.execute(
            f"SELECT * FROM orders WHERE status IN ({marks}) AND requisites_at >= ? "
            "ORDER BY requisites_at ASC",
            (*statuses, iso(since)),
        )
        return [_row_to_order(r) for r in await cursor.fetchall()]

    async def linked_cc_ids(self) -> set[int]:
        cursor = await self.conn.execute("SELECT cc_id FROM cc_links")
        return {int(r[0]) for r in await cursor.fetchall()}

    async def link_cc(self, cc_id: int, order_id: int, account: str | None) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO cc_links (cc_id, order_id, account, linked_at) VALUES (?, ?, ?, ?)",
            (cc_id, order_id, account, iso(utcnow())),
        )
        await self.conn.commit()

    async def get_meta(self, key: str) -> str | None:
        cursor = await self.conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return str(row[0]) if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO app_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.conn.commit()

    async def list_unexported_completed(self, limit: int = 200) -> list[Order]:
        """Завершённые заявки, которых ещё нет в Google Таблице (старые — первыми)."""
        cursor = await self.conn.execute(
            "SELECT o.* FROM orders o LEFT JOIN sheet_exports e ON e.order_id = o.id "
            "WHERE o.status = ? AND e.order_id IS NULL ORDER BY o.payout_at ASC LIMIT ?",
            (OrderStatus.COMPLETED.value, limit),
        )
        return [_row_to_order(r) for r in await cursor.fetchall()]

    async def mark_exported(self, order_ids: Iterable[int]) -> None:
        now = iso(utcnow())
        await self.conn.executemany(
            "INSERT OR IGNORE INTO sheet_exports (order_id, exported_at) VALUES (?, ?)",
            [(oid, now) for oid in order_ids],
        )
        await self.conn.commit()

    async def owners_for(self, order_ids: Iterable[int]) -> dict[int, tuple[int, str]]:
        ids = list(order_ids)
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        cursor = await self.conn.execute(
            f"SELECT order_id, tg_id, name FROM order_owners WHERE order_id IN ({placeholders})",
            ids,
        )
        rows = await cursor.fetchall()
        return {int(r["order_id"]): (int(r["tg_id"]), str(r["name"])) for r in rows}

    # ----- Доверенные клиенты (без видео перевода) -----

    async def is_trusted(self, tg_id: int) -> bool:
        cursor = await self.conn.execute(
            "SELECT 1 FROM trusted_clients WHERE tg_id = ?", (tg_id,)
        )
        return await cursor.fetchone() is not None

    async def set_trusted(
        self, tg_id: int, *, username: str | None, added_by: int
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO trusted_clients (tg_id, username, added_by, added_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET username = excluded.username
            """,
            (tg_id, username, added_by, iso(utcnow())),
        )
        await self.conn.commit()

    async def add_video_waiver(self, client_tg_id: int, order_id: int, *, by_tg_id: int) -> None:
        await self.conn.execute(
            "INSERT OR IGNORE INTO video_waivers (client_tg_id, order_id, by_tg_id, created_at) "
            "VALUES (?, ?, ?, ?)",
            (client_tg_id, order_id, by_tg_id, iso(utcnow())),
        )
        await self.conn.commit()

    async def last_video_waiver(self, client_tg_id: int) -> int | None:
        """id заявки, по которой клиенту в последний раз разово простили видео."""
        cursor = await self.conn.execute(
            "SELECT order_id FROM video_waivers WHERE client_tg_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (client_tg_id,),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else None

    async def list_team(self):
        from exchange.team import Member

        cursor = await self.conn.execute("SELECT tg_id, role, name FROM team_members")
        return [Member(int(r[0]), str(r[1]), str(r[2] or "")) for r in await cursor.fetchall()]

    async def set_team_member(self, tg_id: int, *, role: str, name: str, added_by: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO team_members (tg_id, role, name, added_by, added_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET role = excluded.role, name = excluded.name
            """,
            (tg_id, role, name, added_by, iso(utcnow())),
        )
        await self.conn.commit()

    async def remove_team_member(self, tg_id: int) -> None:
        await self.conn.execute("DELETE FROM team_members WHERE tg_id = ?", (tg_id,))
        await self.conn.commit()

    async def remove_trusted(self, tg_id: int) -> None:
        await self.conn.execute("DELETE FROM trusted_clients WHERE tg_id = ?", (tg_id,))
        await self.conn.commit()

    async def list_trusted(self) -> list[tuple[int, str | None, str]]:
        """[(tg_id, username, added_at)] — новые сверху."""
        cursor = await self.conn.execute(
            "SELECT tg_id, username, added_at FROM trusted_clients ORDER BY added_at DESC"
        )
        rows = await cursor.fetchall()
        return [(int(r["tg_id"]), r["username"], str(r["added_at"])) for r in rows]

    async def list_created_before(
        self, statuses: Iterable[OrderStatus], before: datetime
    ) -> list[Order]:
        """Заявки с этими статусами, созданные раньше before."""
        values = [OrderStatus(s).value for s in statuses]
        if not values:
            return []
        if before.tzinfo is None:
            before = before.replace(tzinfo=timezone.utc)
        placeholders = ",".join("?" for _ in values)
        cursor = await self.conn.execute(
            f"SELECT * FROM orders WHERE status IN ({placeholders}) AND created_at < ? "
            "ORDER BY id",
            (*values, iso(before)),
        )
        return [_row_to_order(row) for row in await cursor.fetchall()]

    async def expire_overdue(self, now: datetime | None = None) -> list[Order]:
        now = now or utcnow()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cursor = await self.conn.execute(
            """
            SELECT * FROM orders
            WHERE status = ? AND payment_deadline_at IS NOT NULL
              AND payment_deadline_at < ?
            """,
            (OrderStatus.AWAITING_PAYMENT.value, iso(now)),
        )
        rows = await cursor.fetchall()
        expired: list[Order] = []
        for row in rows:
            order = await self.update_fields(
                row["id"],
                status=OrderStatus.EXPIRED,
                cancel_reason="Истёк срок оплаты по реквизитам",
            )
            expired.append(order)
        return expired
