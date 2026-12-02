"""Тесты статусов, сервиса заявок и mock-проверки чека."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from exchange.config import Settings
from exchange.db import Database
from exchange.models import Requisites
from exchange.receipt.mock import MockReceiptChecker
from exchange.services import OrderError, OrderService
from exchange.statuses import OrderStatus, can_transition

# Хеш транзакции Tron (64 hex) для тестов выплаты
TEST_TXID = "69dc1480d04e182fe6c7b46c39438d8e9ec7efa1acb7200dd44f2dfb5ace23b2"


def _settings(**overrides) -> Settings:
    base = dict(
        bot_token="test",
        database_path=Path(":memory:"),
        owner_ids=frozenset(),
        admin_ids=frozenset({1}),
        support_ids=frozenset({2}),
        owner_chat_id=None,
        staff_chat_id=None,
        staff_topic_mode="order",
        info_chat_id=None,
        support_contact="Georgina771",
        usdt_rate_rub=100.0,
        spread_percent=0.0,
        min_amount_rub=1000.0,
        max_amount_rub=100000.0,
        payment_ttl_minutes=30,
        payment_ttl_extended_minutes=60,
        order_max_age_hours=8.0,
        payment_reminder_minutes=10,
        network_fee_usdt=1.0,
        teamlead_percent=10.0,
        gsheet_id="",
        gsheet_credentials="",
        cc_markup_rub=0.63,
        market_min_over_rub=0.6,
        market_max_over_rub=1.2,
        min_net_profit_percent=1.0,
        rate_shadow=False,
        cc_history_accounts=(),
        receipt_provider="mock",
        receipt_api_url="",
        receipt_api_key="",
        receipt_api_timeout_sec=5.0,
        receipt_fail_open_to_support=True,
        rate_mode="static",
        rate_formula="spread",
        target_income_percent=1.25,
        rate_refresh_sec=60,
        rate_timeout_sec=5.0,
        cryptocards_api_url="https://cryptocards.ws/api/account",
        cryptocards_token="",
        cryptocards_ukey="",
        cryptocards_cookie="",
        cryptocards_rate_field="rate",
        cc_max_age_minutes=30,
        cc_max_jump_percent=5.0,
        cc_edge_percent=2.0,
        markup_rub_default=1.0,
        amount_tier_30k=30_000.0,
        amount_tier_40k=40_000.0,
        amount_discount_30k=0.2,
        amount_discount_40k=0.3,
        min_margin_percent=1.0,
        min_margin_percent_40k=0.5,
    )
    base.update(overrides)
    return Settings(**base)


class StatusTests(unittest.TestCase):
    def test_happy_path_transitions(self) -> None:
        path = [
            OrderStatus.AWAITING_REQUISITES,
            OrderStatus.AWAITING_PAYMENT,
            OrderStatus.CHECKING_RECEIPT,
            OrderStatus.AWAITING_SUPPORT_REVIEW,
            OrderStatus.AWAITING_PAYOUT,
            OrderStatus.COMPLETED,
        ]
        for a, b in zip(path, path[1:]):
            self.assertTrue(can_transition(a, b), f"{a} -> {b}")

    def test_reject_then_reupload(self) -> None:
        self.assertTrue(
            can_transition(OrderStatus.CHECKING_RECEIPT, OrderStatus.RECEIPT_REJECTED)
        )
        self.assertTrue(
            can_transition(OrderStatus.RECEIPT_REJECTED, OrderStatus.CHECKING_RECEIPT)
        )


class OrderServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db,
            settings=self.settings,
            receipt_checker=MockReceiptChecker(),
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def test_full_flow(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10,
            client_username="client",
            amount_rub=5000,
            usdt_address="TE7Ut7NwLifP2XPdtz761z57MkEWJUTu7m",
        )
        self.assertEqual(order.status, OrderStatus.AWAITING_REQUISITES)
        # static fallback: USDT_RATE_RUB + markup (100 + 1)
        self.assertAlmostEqual(order.rate, 101.0)
        self.assertAlmostEqual(order.amount_usdt, 49.5)  # 49.50495 → до десятых

        order = await self.orders.assign_requisites(
            order,
            support_tg_id=2,
            requisites=Requisites(
                bank="Сбер",
                detail="+79001234567",
                holder="Иван И.",
            ),
        )
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT)
        self.assertIsNotNone(order.payment_deadline_at)

        order, result = await self.orders.submit_receipt(
            order,
            file_id="file",
            file_unique_id="uniq",
            file_bytes=b"%PDF ok",
            filename="receipt.pdf",
            mime_type="application/pdf",
        )
        self.assertTrue(result.ok)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)

        order = await self.orders.support_approve(order, support_tg_id=2)
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYOUT)

        order = await self.orders.admin_complete_payout(
            order, admin_tg_id=1, txid=TEST_TXID
        )
        self.assertEqual(order.status, OrderStatus.COMPLETED)
        self.assertEqual(order.payout_txid, TEST_TXID)
        from exchange.client_card import client_card

        card = client_card(order)
        self.assertIn(f'<a href="https://tronscan.org/#/transaction/{TEST_TXID}">', card)
        self.assertNotIn(f"<code>{TEST_TXID}", card)

    async def test_receipt_fail(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=11,
            client_username=None,
            amount_rub=2000,
            usdt_address="TQjik9eLzDbhVN47dhEKxU5azDuBM1Lawd",
        )
        order = await self.orders.assign_requisites(
            order,
            support_tg_id=2,
            requisites=Requisites(bank="Тинькофф", detail="2200..."),
        )
        order, result = await self.orders.submit_receipt(
            order,
            file_id="f",
            file_unique_id="u",
            file_bytes=b"x",
            filename="fail-receipt.pdf",
            mime_type="application/pdf",
        )
        self.assertFalse(result.ok)
        self.assertEqual(order.status, OrderStatus.RECEIPT_REJECTED)

        # Саппорт может одобрить вручную
        order = await self.orders.support_approve(
            order, support_tg_id=2, note="Вижу оплату в ЛК"
        )
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYOUT)

    async def test_one_active_order(self) -> None:
        await self.orders.create_order(
            client_tg_id=12,
            client_username=None,
            amount_rub=3000,
            usdt_address="TJ7QxpFMBaptYZTkiTWv2Q3rm5sB3WAmq7",
        )
        with self.assertRaises(OrderError):
            await self.orders.create_order(
                client_tg_id=12,
                client_username=None,
                amount_rub=3000,
                usdt_address="TJ7QxpFMBaptYZTkiTWv2Q3rm5sB3WAmq7",
            )

    async def test_optional_wallet_later(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=13,
            client_username=None,
            amount_rub=4000,
            usdt_address="",
        )
        self.assertFalse(order.has_usdt_address)
        order = await self.orders.assign_requisites(
            order,
            support_tg_id=2,
            requisites=Requisites(bank="Сбер", detail="+79001112233"),
        )
        order, _ = await self.orders.submit_receipt(
            order,
            file_id="f",
            file_unique_id="u",
            file_bytes=b"ok",
            filename="ok.pdf",
            mime_type="application/pdf",
        )
        order = await self.orders.support_approve(order, support_tg_id=2)
        with self.assertRaises(OrderError):
            await self.orders.admin_complete_payout(
                order, admin_tg_id=1, txid=TEST_TXID
            )
        order = await self.orders.set_usdt_address(
            order, usdt_address="TUSQzWDnJfWTmvXrQAx4Vk13LLdp1BJMgC"
        )
        self.assertTrue(order.has_usdt_address)
        order = await self.orders.admin_complete_payout(
            order, admin_tg_id=1, txid=TEST_TXID
        )
        self.assertEqual(order.status, OrderStatus.COMPLETED)


class RateCombineTests(unittest.TestCase):
    def test_max_avg_fallback(self) -> None:
        from exchange.rates.service import combine_rates

        value, formula = combine_rates(
            rapira=80.0, cryptocards=86.96, formula="max", fallback=90.0
        )
        self.assertEqual(formula, "max")
        self.assertAlmostEqual(value, 86.96)

        value, formula = combine_rates(
            rapira=80.0, cryptocards=86.96, formula="avg", fallback=90.0
        )
        self.assertEqual(formula, "avg")
        self.assertAlmostEqual(value, (80.0 + 86.96) / 2)

        value, formula = combine_rates(
            rapira=None, cryptocards=None, formula="max", fallback=90.0
        )
        self.assertEqual(formula, "fallback")
        self.assertAlmostEqual(value, 90.0)


class ClientQuoteTests(unittest.TestCase):
    def test_rapira_plus_one(self) -> None:
        from exchange.rates.pricing import compute_client_quote

        q = compute_client_quote(
            amount_rub=15_000,
            rapira=79.80,
            cryptocards=81.50,
            fallback_rate=90.0,
        )
        self.assertAlmostEqual(q.suggested_rate, 80.8)
        self.assertAlmostEqual(q.effective_cost or 0.0, 81.50 / 1.02, places=3)
        self.assertTrue(q.margin_ok)

    def test_amount_discounts(self) -> None:
        from exchange.rates.pricing import compute_client_quote

        q30 = compute_client_quote(
            amount_rub=35_000,
            rapira=80.0,
            cryptocards=81.0,
            fallback_rate=90.0,
        )
        self.assertAlmostEqual(q30.suggested_rate, 80.8)  # 81 − 0.2
        self.assertAlmostEqual(q30.amount_discount_rub, 0.2)

        q40 = compute_client_quote(
            amount_rub=50_000,
            rapira=80.0,
            cryptocards=81.0,
            fallback_rate=90.0,
        )
        self.assertAlmostEqual(q40.suggested_rate, 80.7)  # 81 − 0.3
        self.assertAlmostEqual(q40.min_margin_percent, 0.5)

    def test_reject_wide_gap_margin(self) -> None:
        """Rapira 78 / CC 83 → Rapira+1 = 79, маржа к CC×0.98 отрицательная."""
        from exchange.rates.pricing import compute_client_quote

        q = compute_client_quote(
            amount_rub=10_000,
            rapira=78.0,
            cryptocards=83.0,
            fallback_rate=90.0,
        )
        self.assertAlmostEqual(q.suggested_rate, 79.0)
        self.assertFalse(q.margin_ok)
        self.assertLess(q.margin_percent or 0.0, 0.0)


class CcFormulaTests(unittest.TestCase):
    """Курс клиенту от курса CryptoCards с вашим доходом N%."""

    def _q(self, **kw):
        from exchange.rates.pricing import compute_client_quote

        base = dict(
            amount_rub=13_000, rapira=86.23, cryptocards=88.4627,
            fallback_rate=90.0, formula="cc", income_percent=1.25,
        )
        base.update(kw)
        return compute_client_quote(**base)

    def test_income_125_gives_8781(self) -> None:
        q = self._q()
        self.assertAlmostEqual(q.suggested_rate, 87.81)
        self.assertTrue(q.formula.startswith("cc"))
        # Доход (маржа к себестоимости) ≈ заданным 1.25%
        self.assertAlmostEqual(q.margin_percent or 0, 1.25, delta=0.02)
        self.assertTrue(q.margin_ok)
        self.assertEqual(q.to_extra()["income_percent"], 1.25)

    def test_income_2_equals_cc_rate(self) -> None:
        # Как на скриншоте CC: 13 000 ₽ по 88.39 = 147.07 USDT, доход 2% целиком ваш
        q = self._q(cryptocards=13000 / 147.07, income_percent=2.0)
        self.assertAlmostEqual(q.suggested_rate, round(13000 / 147.07, 2))

    def test_amount_discount_applies(self) -> None:
        q = self._q(amount_rub=35_000)
        self.assertAlmostEqual(q.suggested_rate, 87.61)  # 87.81 − 0.2

    def test_no_cc_falls_back_to_rapira(self) -> None:
        q = self._q(cryptocards=None)
        self.assertAlmostEqual(q.suggested_rate, 87.23)  # 86.23 + 1
        self.assertTrue(q.formula.startswith("rapira"))
        self.assertIsNone(q.margin_ok)
        self.assertIsNone(q.to_extra()["income_percent"])


class ClientOrderKbTests(unittest.TestCase):
    def test_new_order_button_on_closed(self) -> None:
        from datetime import datetime, timezone

        from exchange.keyboards import client_order_kb
        from exchange.models import Order

        now = datetime.now(timezone.utc)

        def kb_data(status):
            o = Order(
                id=1, public_id="EX-1", client_tg_id=1, client_username=None,
                amount_rub=5000, amount_usdt=57.0, rate=87.8, usdt_address="",
                status=status, created_at=now, updated_at=now,
            )
            return [b.callback_data for row in client_order_kb(o).inline_keyboard for b in row]

        for status in (OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.COMPLETED):
            data = kb_data(status)
            self.assertIn("client:new", data)
            self.assertNotIn("client:status:1", data)
        active = kb_data(OrderStatus.AWAITING_PAYMENT)
        self.assertIn("client:status:1", active)
        self.assertNotIn("client:new", active)
        # На экране оплаты кнопки кошелька нет, после подтверждения — есть
        self.assertNotIn("wallet:set:1", active)
        self.assertIn("wallet:set:1", kb_data(OrderStatus.AWAITING_PAYOUT))


class RequisitesPromptTests(unittest.TestCase):
    def test_bank_buttons_and_skip(self) -> None:
        from exchange.handlers.support import REQ_BANKS, _req_kb

        bank_kb = _req_kb("bank")
        texts = [b.text for row in bank_kb.inline_keyboard for b in row]
        for name in REQ_BANKS:
            self.assertIn(name, texts)
        self.assertIn("✖️ Отменить выдачу", texts)
        holder = [b.callback_data for row in _req_kb("holder").inline_keyboard for b in row]
        self.assertIn("reqholder:skip", holder)


class StaffRateTextTests(unittest.TestCase):
    def test_staff_rate_text(self) -> None:
        from exchange.rates.pricing import compute_client_quote
        from exchange.rates.service import RateService, RateSnapshot, utcnow
        from exchange.staff_card import staff_rate_text

        s = _settings(rate_mode="auto", rate_formula="cc")
        r = RateService(s)
        q = compute_client_quote(
            amount_rub=0, rapira=86.23, cryptocards=88.48, fallback_rate=90,
            formula="cc", income_percent=1.25,
        )
        r._snapshot = RateSnapshot(
            rapira=86.23, cryptocards=88.48, base=88.48,
            client=q.suggested_rate, formula=q.formula, mode="auto",
            updated_at=utcnow(), effective_cost=q.effective_cost,
            expected_margin_percent=q.margin_percent,
        )
        text = staff_rate_text(r, s)
        self.assertIn("CC: <b>88.48</b>", text)
        self.assertIn("Ваш доход: <b>1.25%</b>", text)
        self.assertIn("Курс клиенту: <b>87.83 ₽</b>", text)
        self.assertIn("свыше 30к → 87.63", text)


class CryptoCardsParseTests(unittest.TestCase):
    def test_rate_field_variants(self) -> None:
        from exchange.rates.cryptocards import parse_rate

        self.assertEqual(parse_rate({"rate": 88.46}), 88.46)
        self.assertEqual(parse_rate({"rate": "88,46"}), 88.46)
        self.assertEqual(parse_rate({"data": {"user": {"rate": "87.5"}}}), 87.5)
        self.assertEqual(parse_rate({"data": {"rate": 87.1}}, "data.rate"), 87.1)
        self.assertEqual(parse_rate({"rates": [{"value": 86}]}, "rates.0.value"), 86.0)
        self.assertIsNone(parse_rate({"balance": 10}))
        # Верхний уровень важнее вложенного
        self.assertEqual(parse_rate({"x": {"rate": 1}, "rate": 90}), 90.0)

    def test_interpret_response_kinds(self) -> None:
        from exchange.rates.cryptocards import (
            AUTH, FORMAT, NETWORK, SANITY, CcFetchError, interpret_response,
        )

        self.assertEqual(interpret_response(200, '{"rate": 88.4}'), 88.4)
        cases = [
            (401, "{}", AUTH),
            (403, "", AUTH),
            (502, "bad gateway", NETWORK),
            (429, "", NETWORK),
            (200, '{"success": false, "message": "Unauthorized"}', AUTH),
            (200, '{"success": false}', AUTH),
            (200, "<html><form>Login</form></html>", AUTH),
            (200, "<html>hello</html>", FORMAT),
            (200, "not json", FORMAT),
            (200, '{"balance": 5, "email": "x"}', FORMAT),
            (200, '{"rate": 5}', SANITY),
            (200, '{"rate": 5000}', SANITY),
        ]
        for status, text, kind in cases:
            with self.assertRaises(CcFetchError, msg=(status, text)) as ctx:
                interpret_response(status, text)
            self.assertEqual(ctx.exception.kind, kind, (status, text))

    def test_format_error_lists_keys_not_values(self) -> None:
        from exchange.rates.cryptocards import CcFetchError, interpret_response

        with self.assertRaises(CcFetchError) as ctx:
            interpret_response(200, '{"balance": 5, "email": "secret@x.ru"}')
        self.assertIn("email", str(ctx.exception))
        self.assertNotIn("secret@x.ru", str(ctx.exception))

    def test_normalize_and_mask_secret(self) -> None:
        from exchange.rates.cryptocards import mask_secret, normalize_secret

        self.assertEqual(normalize_secret('"abc123"'), "abc123")
        self.assertEqual(normalize_secret("Bearer abc123"), "abc123")
        self.assertEqual(normalize_secret("token: abc123", prefix="token"), "abc123")
        self.assertEqual(normalize_secret('{"token": "abc123"}'), "abc123")
        masked = mask_secret("abcdefghijklmnop")
        self.assertNotIn("efghijkl", masked)
        self.assertTrue(masked.startswith("abcd"))


class CcTrackerTests(unittest.IsolatedAsyncioTestCase):
    def _tracker(self, results, *, env_token="tok", store=None):
        from datetime import datetime, timedelta, timezone

        from exchange.rates.cryptocards import CcRateTracker

        self.now = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        self.calls = []
        queue = list(results)

        async def fetcher(**kw):
            self.calls.append(kw)
            item = queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        return CcRateTracker(
            api_url="https://cc/api",
            env_token=env_token,
            env_ukey="uk",
            max_age=timedelta(minutes=30),
            max_jump_percent=5.0,
            fetcher=fetcher,
            store=store,
            clock=lambda: self.now,
        )

    def _advance(self, minutes: float) -> None:
        from datetime import timedelta

        self.now += timedelta(minutes=minutes)

    async def test_keeps_last_rate_until_max_age_then_drops(self) -> None:
        from exchange.rates.cryptocards import NETWORK, CcFetchError

        net = CcFetchError(NETWORK, "timeout")
        t = self._tracker([88.0, net, net, net])
        st = await t.update()
        self.assertEqual(st.rate, 88.0)
        self.assertEqual(self.calls[0]["token"], "tok")
        self.assertEqual(self.calls[0]["ukey"], "uk")

        self._advance(10)
        st = await t.update()
        self.assertEqual(st.rate, 88.0)  # последний хороший ещё годен
        self.assertEqual(st.failures, 1)
        self.assertIsNone(t.take_alert())  # одна сетевая ошибка — не тревожим

        self._advance(10)
        await t.update()
        self._advance(15)  # 35 мин с последнего курса
        st = await t.update()
        self.assertIsNone(st.rate)
        self.assertTrue(st.stale)
        self.assertEqual(st.last_rate, 88.0)
        alert = t.take_alert()
        self.assertIn("не обновляется", alert or "")

    async def test_auth_error_alerts_after_three_and_repeats_hourly(self) -> None:
        from exchange.rates.cryptocards import AUTH, CcFetchError

        auth = CcFetchError(AUTH, "HTTP 401")
        t = self._tracker([88.0, auth, auth, auth, auth, auth, 88.2])
        await t.update()
        for _ in range(2):
            self._advance(0.25)  # раз в 15 с
            await t.update()
            self.assertIsNone(t.take_alert())  # 1-я и 2-я неудача — тихо
        self._advance(0.25)
        await t.update()
        alert = t.take_alert()  # 3-я подряд — алерт
        self.assertIn("нужен новый токен", alert or "")
        self.assertIn("3 неудачных проверок подряд", alert or "")
        self.assertIn("/cctoken", alert or "")
        self.assertIn("88.00", alert or "")  # говорит, каким курсом считаем сейчас

        self._advance(5)
        await t.update()
        self.assertIsNone(t.take_alert())  # не спамим

        self._advance(61)
        await t.update()
        self.assertIn("нужен новый токен", t.take_alert() or "")

        await t.update()  # починился
        self.assertIn("снова обновляется", t.take_alert() or "")
        self.assertIsNone(t.status().error)

    async def test_jump_needs_confirmation(self) -> None:
        t = self._tracker([88.0, 99.0, 88.3, 99.0, 99.2])
        await t.update()
        st = await t.update()  # +12.5% — не верим с первого раза
        self.assertEqual(st.rate, 88.0)
        self.assertIn("скачок", st.error or "")
        st = await t.update()  # обычный курс — скачок забыт
        self.assertEqual(st.rate, 88.3)
        await t.update()  # снова 99 — ждём подтверждения
        st = await t.update()  # 99.2 подтверждает
        self.assertEqual(st.rate, 99.2)

    async def test_no_token_is_config_error(self) -> None:
        t = self._tracker([], env_token="")
        st = await t.update()
        self.assertIsNone(st.rate)
        self.assertEqual(st.error_kind, "config")
        self.assertEqual(self.calls, [])
        self.assertIsNone(t.take_alert())
        await t.update()
        await t.update()
        self.assertIn("/cctoken", t.take_alert() or "")

    async def test_one_request_per_check(self) -> None:
        t = self._tracker([88.0])
        await t.update()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["attempts"], 1)

    async def test_set_credentials_saved_only_if_works(self) -> None:
        from exchange.rates.cryptocards import AUTH, NETWORK, CcFetchError, CcStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "cryptocards.json"
        store = CcStore(path)
        t = self._tracker(
            [CcFetchError(AUTH, "HTTP 401"), 87.9, CcFetchError(NETWORK, "timeout")],
            store=store,
        )

        saved, text = await t.set_credentials("bad", "uk1", by=1)
        self.assertFalse(saved)
        self.assertIn("не сохранён", text)
        self.assertEqual(t.credentials(), ("tok", "uk", "env"))

        saved, text = await t.set_credentials('"good"', "uk2", by=1)
        self.assertTrue(saved)
        self.assertIn("87.90", text)
        self.assertEqual(t.credentials(), ("good", "uk2", "bot"))
        self.assertEqual(t.status().rate, 87.9)

        # Без ukey — остаётся прежний; сеть лежит — токен всё равно сохраняем
        saved, text = await t.set_credentials("newer", None, by=1)
        self.assertTrue(saved)
        self.assertIn("проверить не удалось", text)
        self.assertEqual(t.credentials(), ("newer", "uk2", "bot"))

        # Всё пережило перезапуск: токен и последний курс читаются из файла
        again = CcStore(path)
        self.assertEqual((again.token, again.ukey), ("newer", "uk2"))
        self.assertEqual(again.last_rate, 87.9)
        self.assertIsNotNone(again.last_rate_at)

    async def test_status_text_hides_token(self) -> None:
        t = self._tracker([88.0], env_token="supersecrettoken123")
        await t.update()
        text = t.status_text()
        self.assertIn("88.00", text)
        self.assertIn("из .env", text)
        self.assertNotIn("supersecrettoken123", text)


class RateServiceCcTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_uses_cc_and_alerts(self) -> None:
        from unittest import mock

        from exchange.rates.cryptocards import AUTH, CcFetchError
        from exchange.rates.service import RateService

        s = _settings(rate_mode="auto", rate_formula="cc", cryptocards_token="tok")
        r = RateService(s)
        results = [88.48] + [CcFetchError(AUTH, "HTTP 401")] * 3

        async def fetcher(**kw):
            item = results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        r.cc.fetcher = fetcher
        alerts: list[str] = []

        async def on_alert(text: str) -> None:
            alerts.append(text)

        r.on_alert = on_alert
        with mock.patch(
            "exchange.rates.service.fetch_rapira_usdt_rub",
            mock.AsyncMock(return_value=86.23),
        ):
            snap = await r.refresh()
            self.assertEqual(snap.cryptocards, 88.48)
            self.assertAlmostEqual(snap.client, 87.83, places=2)
            self.assertEqual(alerts, [])

            snap = await r.refresh()  # токен протух
            self.assertEqual(snap.cryptocards, 88.48)  # держим последний курс
            self.assertTrue(any("HTTP 401" in e for e in snap.errors))
            self.assertEqual(alerts, [])  # одна неудача — ещё не алерт
            await r.refresh()
            await r.refresh()
            self.assertEqual(len(alerts), 1)  # третья подряд — алерт
            self.assertIn("/cctoken", alerts[0])

    async def test_slow_rapira_does_not_delay_cc(self) -> None:
        import time
        from unittest import mock

        from exchange.rates.service import RateService

        s = _settings(
            rate_mode="auto", rate_formula="cc", cryptocards_token="tok",
            rate_refresh_sec=15, rate_timeout_sec=5.0,
        )
        r = RateService(s)

        async def fetcher(**kw):
            return 88.48

        async def slow_rapira(**kw):
            await asyncio.sleep(60)

        r.cc.fetcher = fetcher
        with mock.patch("exchange.rates.service.fetch_rapira_usdt_rub", slow_rapira):
            started = time.monotonic()
            snap = await r.refresh()
        self.assertLess(time.monotonic() - started, 7)  # Rapira обрезана по времени
        self.assertEqual(snap.cryptocards, 88.48)
        self.assertTrue(any("Rapira" in e for e in snap.errors))


class MockReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_mock_pass_fail(self) -> None:
        checker = MockReceiptChecker()
        ok = await checker.check(
            file_bytes=b"ok",
            filename="a.pdf",
            mime_type="application/pdf",
            expected_amount=1000,
            user_id="1",
            order_public_id="EX-1",
        )
        self.assertTrue(ok.ok)
        bad = await checker.check(
            file_bytes=b"FAIL_RECEIPT",
            filename="x.pdf",
            mime_type="application/pdf",
            expected_amount=1000,
            user_id="1",
            order_public_id="EX-1",
        )
        self.assertFalse(bad.ok)


class UsdtRoundingTests(unittest.TestCase):
    def test_round_usdt_amount(self) -> None:
        from exchange.client_card import fmt_usdt
        from exchange.rates.pricing import round_usdt_amount

        self.assertAlmostEqual(round_usdt_amount(229.2789), 229.3)
        self.assertAlmostEqual(round_usdt_amount(286.5986), 286.6)
        self.assertAlmostEqual(round_usdt_amount(229.2149), 229.2)  # теряет 0.015 — ок
        self.assertAlmostEqual(round_usdt_amount(229.2449), 229.24)  # теряет бы 0.045
        self.assertEqual(fmt_usdt(229.2789), "229.3")
        self.assertEqual(fmt_usdt(229.2449), "229.24")
        self.assertEqual(fmt_usdt(229.0), "229")


class SupportHelpTests(unittest.TestCase):
    def test_help_text_and_button(self) -> None:
        from exchange.handlers.common import help_text
        from exchange.keyboards import support_contact_kb

        s = _settings(payment_ttl_minutes=30, payment_ttl_extended_minutes=60)
        text = help_text(s)
        self.assertIn("30 минут", text)
        self.assertIn("до 60 минут", text)
        self.assertIn("@Georgina771", text)
        kb = support_contact_kb(s.support_contact)
        self.assertEqual(kb.inline_keyboard[0][0].url, "https://t.me/Georgina771")
        self.assertIsNone(support_contact_kb(""))


class ClientCardTests(unittest.TestCase):
    def _order(self, status, **kw):
        from datetime import datetime, timezone

        from exchange.models import Order

        now = datetime(2026, 11, 13, 4, 0, tzinfo=timezone.utc)
        base = dict(
            id=1,
            public_id="EX-ZZV21I",
            client_tg_id=10,
            client_username="client",
            amount_rub=25000.0,
            amount_usdt=286.5986,
            rate=87.23,
            usdt_address="",
            status=status,
            created_at=now,
            updated_at=now,
        )
        base.update(kw)
        return Order(**base)

    def test_all_statuses_both_styles(self) -> None:
        from exchange.client_card import client_card

        for status in OrderStatus:
            for style in ("minimal", "steps"):
                text = client_card(self._order(status), style=style)
                self.assertIn("EX-ZZV21I", text)
                self.assertIn("25 000 ₽", text)
                self.assertIn("87.23", text)

    def test_payment_shows_requisites_msk_and_escapes(self) -> None:
        from datetime import datetime, timezone

        from exchange.client_card import client_card

        order = self._order(
            OrderStatus.AWAITING_PAYMENT,
            requisites_bank="Сбер",
            requisites_detail="+7900<1>",
            requisites_holder="Иван И.",
            payment_deadline_at=datetime(2026, 11, 13, 4, 20, tzinfo=timezone.utc),
        )
        text = client_card(order, style="minimal")
        self.assertIn("+7900&lt;1&gt;", text)
        self.assertIn("07:20", text)  # 04:20 UTC = 07:20 МСК
        self.assertIn("<code>25000</code>", text)

    def test_deadline_timer_and_single_transfer(self) -> None:
        from datetime import datetime, timedelta, timezone

        from exchange.client_card import client_card, deadline_timer

        now = datetime(2026, 11, 15, 5, 0, tzinfo=timezone.utc)
        order = self._order(
            OrderStatus.AWAITING_PAYMENT,
            requisites_detail="79105935831",
            payment_deadline_at=now + timedelta(minutes=23, seconds=10),
        )
        self.assertIn("<b>24 мин</b>", deadline_timer(order, now))
        # Реквизиты не заданы → полоска полная (10 клеток)
        self.assertIn("Осталось <b>", deadline_timer(order, now))
        self.assertNotIn("▓", deadline_timer(order, now))
        self.assertIn("08:23", deadline_timer(order, now))
        self.assertIn("🔥", deadline_timer(order, now + timedelta(minutes=20)))
        self.assertIn("вышло", deadline_timer(order, now + timedelta(minutes=30)))
        self.assertIn("<b>ТОЛЬКО ОДНИМ</b> переводом", client_card(order))
        self.assertIn("потеряется", client_card(order))
        # У нас «Тинькофф», клиент видит «Т-Банк»
        tbank = self._order(
            OrderStatus.AWAITING_PAYMENT, requisites_bank="Тинькофф",
            requisites_detail="79105935831",
        )
        self.assertIn("Т-Банк", client_card(tbank))
        self.assertNotIn("Тинькофф", client_card(tbank))
        # Клиенту — всегда со словом «Банк»
        from exchange.client_card import client_bank_name

        self.assertEqual(client_bank_name("Альфа"), "Альфа Банк")
        self.assertEqual(client_bank_name("Сбер"), "Сбербанк")
        self.assertEqual(client_bank_name("Т-Банк"), "Т-Банк")
        self.assertEqual(client_bank_name(""), "")
        self.assertIn("оплату частями мы не засчитываем", client_card(order))
        self.assertIn("РЕКВИЗИТЫ · СБП", client_card(order))

    def test_payment_timer_finds_pay_button(self) -> None:
        from exchange.keyboards import client_order_kb
        from exchange.payment_timer import _payment_order_id

        paying = self._order(OrderStatus.AWAITING_PAYMENT)
        self.assertEqual(_payment_order_id(client_order_kb(paying)), paying.id)
        checking = self._order(OrderStatus.CHECKING_RECEIPT)
        self.assertIsNone(_payment_order_id(client_order_kb(checking)))

    def test_cancel_reason_hides_tech_id(self) -> None:
        from exchange.client_card import client_card

        order = self._order(
            OrderStatus.CANCELLED, cancel_reason="Курс изменился (by 123456)"
        )
        text = client_card(order)
        self.assertIn("Причина: Курс изменился", text)
        self.assertNotIn("123456", text)
        # Клиент отменил сам — строку «Причина» не показываем
        text = client_card(self._order(OrderStatus.CANCELLED, cancel_reason="Отменена клиентом"))
        self.assertNotIn("Причина", text)


class RequisitesCheckTests(unittest.TestCase):
    """Номер от оператора: ни цифрой больше, ни цифрой меньше."""

    def test_phone_formats(self) -> None:
        from exchange.requisites_check import normalize_phone

        for raw in ("+7 910 593 58 31", "89105935831", "9105935831",
                    "+7 (910) 593-58-31", "79105935831"):
            self.assertEqual(normalize_phone(raw), "+7 910 593-58-31", raw)

    def test_phone_wrong_length_or_prefix(self) -> None:
        from exchange.requisites_check import normalize_phone

        for raw in ("+7 910 593 58 3", "+7 910 593 58 311", "910593583",
                    "+7 495 123-45-67", "123"):
            with self.assertRaises(ValueError, msg=raw):
                normalize_phone(raw)

    def test_card(self) -> None:
        from exchange.requisites_check import normalize_card

        self.assertEqual(normalize_card("4111111111111111"), "4111 1111 1111 1111")
        for raw in ("4111111111111112",  # опечатка в цифре
                    "411111111111111",   # 15 цифр
                    "41111111111111111"):  # 17 цифр, не сходится
            with self.assertRaises(ValueError, msg=raw):
                normalize_card(raw)


class ScreenTrackerTests(unittest.TestCase):
    """«Один экран»: новый шаг пользователя удаляет прошлые сообщения бота."""

    def setUp(self) -> None:
        from exchange.screen import ScreenTracker, Step

        self.Step = Step
        self.t = ScreenTracker()

    def send(self, step, mid, *, chat=10, menu=False):
        return self.t.register_sent(
            step=step, chat_id=chat, message_id=mid, is_menu=menu
        )

    def test_new_step_replaces_previous(self) -> None:
        s1 = self.Step(chat_id=10)
        self.assertEqual(self.send(s1, 1), [])
        s2 = self.Step(chat_id=10)
        self.assertEqual(self.send(s2, 2), [1])

    def test_several_messages_in_one_step_kept_together(self) -> None:
        s1 = self.Step(chat_id=10)
        self.send(s1, 1)
        self.assertEqual(self.send(s1, 2), [])
        self.assertEqual(self.send(s1, 3), [])
        s2 = self.Step(chat_id=10)
        self.assertEqual(self.send(s2, 4), [1, 2, 3])

    def test_pressed_message_is_replaced(self) -> None:
        # Нажали кнопку на уведомлении (id 50), которое не было «шагом»
        step = self.Step(chat_id=10, pressed_message_id=50)
        self.assertEqual(self.send(step, 51), [50])

    def test_user_text_deleted_with_reply(self) -> None:
        self.send(self.Step(chat_id=10), 1)
        # Клиент написал сумму (id 2) → бот ответил → удаляются прошлый ответ и сумма
        step = self.Step(chat_id=10, user_message_id=2)
        self.assertEqual(self.send(step, 3), [1, 2])

    def test_notifications_not_tracked(self) -> None:
        # Саппорт (чат 20) выдаёт реквизиты → сообщение в чат клиента (10)
        support_step = self.Step(chat_id=20)
        self.assertEqual(self.send(support_step, 7, chat=10), [])
        # Фон (expire_loop) — шага нет
        self.assertEqual(self.send(None, 8, chat=10), [])
        # Следующий шаг клиента не удаляет уведомления
        self.assertEqual(self.send(self.Step(chat_id=10), 9), [])

    def test_menu_message_kept_until_next_menu(self) -> None:
        self.send(self.Step(chat_id=10), 1, menu=True)  # /start
        # Следующий шаг не удаляет сообщение с клавиатурой меню
        self.assertEqual(self.send(self.Step(chat_id=10), 2), [])
        # Новое меню заменяет старое меню и прошлый шаг
        self.assertEqual(
            sorted(self.send(self.Step(chat_id=10), 3, menu=True)), [1, 2]
        )


class ScreenGroupTests(unittest.TestCase):
    def test_group_button_never_deletes_in_group(self) -> None:
        from exchange.screen import ScreenTracker, Step

        t = ScreenTracker()
        group, staff = -100500, 77
        # Сотрудник нажал кнопку на карточке в группе (сообщение 5)
        step = Step(chat_id=group, user_id=staff)
        # Обновлённая карточка уходит в группу — не трекается, ничего не удаляет
        self.assertEqual(t.register_sent(step=step, chat_id=group, message_id=6, is_menu=False), [])
        # Вопрос ушёл в личку сотрудника — трекается как его экран
        self.assertEqual(t.register_sent(step=step, chat_id=staff, message_id=1, is_menu=False), [])
        # Следующий шаг в личке заменяет этот вопрос
        step2 = Step(chat_id=staff, user_message_id=2)
        self.assertEqual(
            t.register_sent(step=step2, chat_id=staff, message_id=3, is_menu=False), [1, 2]
        )


class StaffPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from exchange.staff_panel import StaffPanel

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path, staff_chat_id=-100500)
        self.db = Database(db_path)
        await self.db.connect()

        self.calls: list[tuple] = []
        calls = self.calls
        counter = iter(range(1000, 2000))

        class FakeMsg:
            def __init__(self, mid):
                self.message_id = mid

        class FakeBot:
            async def get_chat(self, chat_id):
                from types import SimpleNamespace

                return SimpleNamespace(is_forum=False)  # обычная группа, без тем

            async def send_message(self, chat_id, text, **kw):
                mid = next(counter)
                calls.append(("send", chat_id, mid, text, kw.get("reply_markup")))
                return FakeMsg(mid)

            async def edit_message_text(self, text, chat_id, message_id, **kw):
                calls.append(("edit", chat_id, message_id, text, kw.get("reply_markup")))

            async def delete_message(self, chat_id, message_id):
                calls.append(("delete", chat_id, message_id))

        self.panel = StaffPanel(FakeBot(), self.settings, self.db)
        self.orders = OrderService(
            db=self.db,
            settings=self.settings,
            receipt_checker=MockReceiptChecker(),
            on_change=self.panel.sync,
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def test_card_lifecycle(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=5000,
            usdt_address="TE7Ut7NwLifP2XPdtz761z57MkEWJUTu7m",
        )
        # Новая заявка → карточка в группе с кнопкой «Взять»
        kind, chat, mid, text, kb = self.calls[-1]
        self.assertEqual((kind, chat), ("send", -100500))
        self.assertIn("Никто не взял", text)
        self.assertIn("нужны реквизиты", text)
        self.assertIn("Взять и выдать реквизиты", str(kb))

        # Реквизиты выданы → карточка редактируется на месте
        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        self.assertEqual(self.calls[-1][:3], ("edit", -100500, mid))

        # Чек пришёл → нужна проверка: старая карточка удаляется, новая внизу
        order, _ = await self.orders.submit_receipt(
            order, file_id="f", file_unique_id="u", file_bytes=b"ok",
            filename="ok.pdf", mime_type="application/pdf",
        )
        kinds = [c[0] for c in self.calls[-2:]]
        self.assertEqual(kinds, ["delete", "send"])
        self.assertEqual(self.calls[-2][2], mid)

    async def test_take_and_owner_check(self) -> None:
        from types import SimpleNamespace

        order = await self.orders.create_order(
            client_tg_id=11, client_username=None, amount_rub=5000, usdt_address="",
        )
        support = SimpleNamespace(id=2, username="sup", full_name="Sup")
        other = SimpleNamespace(id=3, username="other", full_name="Other")
        admin = SimpleNamespace(id=1, username="adm", full_name="Adm")

        # Первое действие закрепляет заявку
        self.assertIsNone(await self.panel.ensure_owner(order, support))
        self.assertIn("Ведёт: @sup", self.calls[-1][3])
        # Другой сотрудник не может, админ — может
        self.assertIn("@sup", await self.panel.ensure_owner(order, other) or "")
        self.assertIsNone(await self.panel.ensure_owner(order, admin))
        # «Взять» вторым — владелец не меняется
        owner = await self.db.take_order(order.id, tg_id=3, name="@other")
        self.assertEqual(owner[0], 2)


class StaffTopicsTests(unittest.IsolatedAsyncioTestCase):
    """Группа-форум: у каждой заявки своя тема с карточкой, чеком и видео."""

    async def asyncSetUp(self) -> None:
        from io import BytesIO
        from types import SimpleNamespace

        from exchange.staff_panel import StaffPanel

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path, staff_chat_id=-100500)
        self.db = Database(db_path)
        await self.db.connect()

        calls = self.calls = []
        counter = iter(range(1000, 2000))

        class FakeBot:
            async def get_chat(self, chat_id):
                return SimpleNamespace(is_forum=True)

            async def create_forum_topic(self, chat_id, name):
                calls.append(("topic", name))
                return SimpleNamespace(message_thread_id=77)

            async def edit_forum_topic(self, chat_id, thread, name):
                calls.append(("rename", name))

            async def close_forum_topic(self, chat_id, thread):
                calls.append(("close", thread))

            async def reopen_forum_topic(self, chat_id, thread):
                calls.append(("reopen", thread))

            async def pin_chat_message(self, chat_id, message_id, **kw):
                calls.append(("pin", message_id))

            async def send_message(self, chat_id, text, **kw):
                mid = next(counter)
                calls.append(("send", kw.get("message_thread_id"), mid, text))
                return SimpleNamespace(message_id=mid)

            async def edit_message_text(self, text, chat_id, message_id, **kw):
                calls.append(("edit", message_id, text))

            async def delete_message(self, chat_id, message_id):
                calls.append(("delete", message_id))

            async def download(self, file_id):
                return BytesIO(b"%PDF-1.4 ok")

            async def send_document(self, chat_id, document, **kw):
                name = getattr(document, "filename", document)
                calls.append(("doc", kw.get("message_thread_id"), name))

            async def send_video(self, chat_id, video, **kw):
                calls.append(("video", kw.get("message_thread_id"), video))

        self.panel = StaffPanel(FakeBot(), self.settings, self.db)
        self.orders = OrderService(
            db=self.db, settings=self.settings,
            receipt_checker=MockReceiptChecker(), on_change=self.panel.sync,
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def test_order_topic_lifecycle(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        public = order.public_id
        # Новая заявка → тема с её номером, карточка в теме и закреплена
        self.assertIn(("topic", f"🆕 {public} · 25\xa0000 ₽"), self.calls)
        card = next(c for c in self.calls if c[0] == "send")
        self.assertEqual(card[1], 77)
        self.assertIn(("pin", card[2]), self.calls)

        # Реквизиты → карточка правится на месте, запись в истории, новое название
        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        self.assertIn(("edit", card[2]), [c[:2] for c in self.calls])
        self.assertTrue(any(c[0] == "send" and "ждём оплату" in c[3] for c in self.calls))
        self.assertIn(("rename", f"💳 {public} · 25\xa0000 ₽"), self.calls)

        # Чек с видео → PDF (переименован) и видео сразу в теме, ровно по одному разу
        order, _ = await self.orders.submit_receipt(
            order, file_id="pdf1", file_unique_id="u1", file_bytes=b"ok",
            filename="чек.pdf", mime_type="application/pdf",
            video_file_id="vid1", video_kind="video",
        )
        docs = [c for c in self.calls if c[0] == "doc"]
        videos = [c for c in self.calls if c[0] == "video"]
        self.assertEqual(docs, [("doc", 77, f"{public}_25000.pdf")])
        self.assertEqual(videos, [("video", 77, "vid1")])
        await self.panel.sync(order)  # повторная синхронизация файлы не дублирует
        self.assertEqual(len([c for c in self.calls if c[0] == "doc"]), 1)

        # Отмена → тема закрывается
        await self.orders.cancel(order, reason="тест")
        self.assertIn(("close", 77), self.calls)
        # Новой темы не создавалось, карточка в общий чат не уходила
        self.assertEqual(len([c for c in self.calls if c[0] == "topic"]), 1)
        self.assertTrue(all(c[1] == 77 for c in self.calls if c[0] == "send"))


def _tg_message(*, chat_id, user_id, text=None, thread=None, chat_type="private",
                first_name="Иван", username="ivan", message_id=1, **extra):
    from datetime import datetime, timezone

    from aiogram.types import Chat, Message, User

    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name=first_name, username=username),
        text=text,
        message_thread_id=thread,
        is_topic_message=thread is not None or None,
        **extra,
    )


class ClientTopicFakeBot:
    """Фейковый бот для режима «тема на клиента»: пишет все вызовы в calls."""

    def __init__(self, calls):
        from itertools import count

        self.calls = calls
        self._mid = count(1000)
        self._thread = count(77)
        self.gone_threads: set[int] = set()
        self.blocked: set[int] = set()

    async def get_chat(self, chat_id):
        from types import SimpleNamespace

        return SimpleNamespace(is_forum=True)

    async def create_forum_topic(self, chat_id, name):
        from types import SimpleNamespace

        thread = next(self._thread)
        self.calls.append(("topic", thread, name))
        return SimpleNamespace(message_thread_id=thread)

    async def edit_forum_topic(self, chat_id, thread, name):
        self.calls.append(("rename", thread, name))

    async def close_forum_topic(self, chat_id, thread):
        self.calls.append(("close", thread))

    async def reopen_forum_topic(self, chat_id, thread):
        self.calls.append(("reopen", thread))

    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.calls.append(("pin", message_id))

    async def unpin_chat_message(self, chat_id, message_id=None, **kw):
        self.calls.append(("unpin", message_id))

    def _check(self, chat_id, thread):
        from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

        if thread in self.gone_threads:
            raise TelegramBadRequest(method=None, message="Bad Request: message thread not found")
        if chat_id in self.blocked:
            raise TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user")

    async def send_message(self, chat_id, text, **kw):
        from types import SimpleNamespace

        thread = kw.get("message_thread_id")
        self._check(chat_id, thread)
        mid = next(self._mid)
        self.calls.append(("send", chat_id, thread, mid, text))
        return SimpleNamespace(message_id=mid)

    async def copy_message(self, chat_id, from_chat_id, message_id, **kw):
        from types import SimpleNamespace

        thread = kw.get("message_thread_id")
        self._check(chat_id, thread)
        self.calls.append(("copy", chat_id, thread, message_id, kw.get("caption")))
        return SimpleNamespace(message_id=next(self._mid))

    async def edit_message_text(self, text, chat_id, message_id, **kw):
        self.calls.append(("edit", message_id, text))

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete", message_id))

    async def download(self, file_id):
        from io import BytesIO

        return BytesIO(b"%PDF-1.4 ok")

    async def send_document(self, chat_id, document, **kw):
        self.calls.append(("doc", kw.get("message_thread_id"), getattr(document, "filename", document)))

    async def send_video(self, chat_id, video, **kw):
        self.calls.append(("video", kw.get("message_thread_id"), video))

    async def set_message_reaction(self, chat_id, message_id, reaction):
        self.calls.append(("react", message_id, reaction[0].emoji))


class ClientTopicsTests(unittest.IsolatedAsyncioTestCase):
    """STAFF_TOPIC_MODE=client: у каждого клиента одна тема — переписка и все его заявки."""

    GROUP = -100500

    async def asyncSetUp(self) -> None:
        from exchange.staff_panel import StaffPanel

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(
            database_path=db_path, staff_chat_id=self.GROUP, staff_topic_mode="client",
        )
        self.db = Database(db_path)
        await self.db.connect()
        self.calls = []
        self.bot = ClientTopicFakeBot(self.calls)
        self.panel = StaffPanel(self.bot, self.settings, self.db)
        self.orders = OrderService(
            db=self.db, settings=self.settings,
            receipt_checker=MockReceiptChecker(), on_change=self.panel.sync,
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def _of(self, kind):
        return [c for c in self.calls if c[0] == kind]

    async def test_no_video_notice_in_client_topic(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        old_card = (await self.db.get_staff_card(order.id))[1]
        pdf = {"pdf_file_id": "pdf1", "pdf_file_unique_id": "u1",
               "pdf_filename": "чек.pdf", "pdf_mime": "application/pdf"}
        order = await self.db.update_fields(
            order.id, extra={**order.extra, "no_video": True, "pending_pdf": pdf}
        )
        start = len(self.calls)
        await self.panel.no_video_notice(order)
        new = self.calls[start:]

        # 1. Событие в теме клиента
        notice = [c for c in new if c[0] == "send" and "Нет видео" in c[4]]
        self.assertEqual(len(notice), 1)
        self.assertEqual(notice[0][2], 77)
        # 2. Сам PDF-чек — следом
        self.assertEqual([c for c in new if c[0] == "doc"], [("doc", 77, f"{order.public_id}_25000.pdf")])
        # 3. Карточка с кнопками — вниз, последней
        self.assertIn(("delete", old_card), new)
        cards = [c for c in new if c[0] == "send" and "━" in c[4]]
        self.assertGreater(new.index(cards[-1]), new.index(notice[0]))
        self.assertIn("у клиента нет видео", cards[-1][4])
        # В журнале переписки
        log = await self.db.list_chat_log(10)
        self.assertTrue(any("Нет видео" in r["text"] for r in log))

        # Тот же чек после «Принять без видео» в тему второй раз не выкладывается
        order = await self.orders.waive_video_once(order, by_tg_id=2)
        await self.orders.submit_receipt(
            order, file_id="pdf1", file_unique_id="u1", file_bytes=b"ok",
            filename="чек.pdf", mime_type="application/pdf",
        )
        self.assertEqual(len(self._of("doc")), 1)

    async def test_orders_live_in_one_client_topic(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        public = order.public_id
        # Одна тема на клиента, сначала без значка заявки, потом — значок статуса
        self.assertEqual(self._of("topic"), [("topic", 77, "💬 @c")])
        self.assertIn(("rename", 77, "🆕 @c"), self.calls)
        sends = self._of("send")
        self.assertIn("ID: <code>10</code>", sends[0][4])  # шапка темы
        card = sends[1]
        self.assertEqual(card[2], 77)
        self.assertIn(("pin", card[3]), self.calls)

        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        self.assertIn(card[3], [c[1] for c in self._of("edit")])
        self.assertTrue(any(
            f"<b>{public}</b>" in c[4] and "ждём оплату" in c[4] for c in self._of("send")
        ))
        self.assertIn(("rename", 77, "💳 @c"), self.calls)

        order, _ = await self.orders.submit_receipt(
            order, file_id="pdf1", file_unique_id="u1", file_bytes=b"ok",
            filename="чек.pdf", mime_type="application/pdf",
            video_file_id="vid1", video_kind="video",
        )
        self.assertEqual(self._of("doc"), [("doc", 77, f"{public}_25000.pdf")])
        self.assertEqual(self._of("video"), [("video", 77, "vid1")])
        # Нужно действие сотрудника → карточка с кнопками переехала вниз, под чек и видео
        self.assertIn(("delete", card[3]), self.calls)
        names = [c[0] for c in self.calls]
        last_card = [c for c in self._of("send") if public in c[4] and "━" in c[4]][-1]
        self.assertGreater(self.calls.index(last_card), names.index("video"))
        self.assertIn(("pin", last_card[3]), self.calls)
        await self.panel.sync(order)
        self.assertEqual(len(self._of("doc")), 1)  # не дублируется

        await self.orders.cancel(order, reason="тест")
        # Нет активной заявки — значок показывает итог последней
        self.assertIn(("rename", 77, "❌ @c"), self.calls)
        self.assertIn(("unpin", last_card[3]), self.calls)
        self.assertEqual(self._of("close"), [])  # тема клиента не закрывается

        # Следующая заявка того же клиента — в ту же тему, новая карточка
        await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=5000, usdt_address="",
        )
        self.assertEqual(len(self._of("topic")), 1)
        self.assertTrue(all(c[2] == 77 for c in self._of("send")))
        self.assertEqual(len(self._of("pin")), 3)  # 1-я заявка, она же после переноса, 2-я

        # Всё попало в журнал
        log = await self.db.list_chat_log(10)
        self.assertTrue(all(r["direction"] == "event" for r in log))
        self.assertTrue(any("ждём оплату" in r["text"] for r in log))
        self.assertFalse(any("<" in r["text"] for r in log))  # без HTML

    async def test_switch_from_order_topics_closes_old_topic(self) -> None:
        from dataclasses import replace

        self.panel.settings = replace(self.settings, staff_topic_mode="order")
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        old_thread = self._of("topic")[0][1]
        self.panel.settings = self.settings  # обновили бота → темы клиентов
        self.panel.clients.settings = self.settings
        await self.panel.sync(order)
        new_thread = self._of("topic")[1][1]
        self.assertNotEqual(old_thread, new_thread)
        self.assertTrue(any(
            c[2] == old_thread and "перенесена в тему клиента" in c[4] for c in self._of("send")
        ))
        self.assertIn(("close", old_thread), self.calls)
        self.assertEqual(self._of("send")[-1][2], new_thread)  # новая карточка — в теме клиента

    async def test_client_message_goes_to_topic_and_reply_goes_back(self) -> None:
        clients = self.panel.clients
        msg = _tg_message(chat_id=10, user_id=10, text="Когда реквизиты? <скоро>")
        self.assertTrue(await clients.from_client(msg))
        self.assertEqual(self._of("topic"), [("topic", 77, "💬 Иван @ivan")])
        relayed = self._of("send")[-1]
        self.assertEqual(relayed[2], 77)
        self.assertEqual(relayed[4], "👤 Когда реквизиты? &lt;скоро&gt;")

        photo = _tg_message(
            chat_id=10, user_id=10, message_id=2, caption="чек",
            photo=[{"file_id": "ph", "file_unique_id": "u", "width": 1, "height": 1}],
        )
        self.assertTrue(await clients.from_client(photo))
        self.assertEqual(self._of("copy")[-1], ("copy", self.GROUP, 77, 2, "👤 чек"))

        reply = _tg_message(
            chat_id=self.GROUP, user_id=2, text="Через 5 минут", thread=77,
            chat_type="supergroup", first_name="Оля", username="olya", message_id=50,
        )
        ok, error = await clients.to_client(reply, 10)
        self.assertTrue(ok, error)
        out = self._of("send")[-1]
        self.assertEqual(out[1], 10)
        self.assertIn("Поддержка", out[4])
        self.assertIn("Через 5 минут", out[4])

        self.bot.blocked.add(10)
        ok, error = await clients.to_client(reply, 10)
        self.assertFalse(ok)
        self.assertIn("заблокировал", error)

        log = await self.db.list_chat_log(10)
        self.assertEqual([r["direction"] for r in log], ["in", "in", "out"])
        self.assertEqual(log[1]["kind"], "photo")
        self.assertEqual(log[2]["author_name"], "@olya")

        history = await clients.history_file(10)
        text = history.data.decode("utf-8")
        self.assertIn("👤 Клиент: Когда реквизиты?", text)
        self.assertIn("👤 Клиент: [фото] чек", text)
        self.assertIn("💬 Поддержка (@olya): Через 5 минут", text)

    async def test_deleted_topic_is_recreated(self) -> None:
        clients = self.panel.clients
        await clients.from_client(_tg_message(chat_id=10, user_id=10, text="раз"))
        self.bot.gone_threads.add(77)  # тему удалили руками
        self.assertTrue(await clients.from_client(
            _tg_message(chat_id=10, user_id=10, text="два", message_id=2)
        ))
        self.assertEqual([c[1] for c in self._of("topic")], [77, 78])
        self.assertEqual(self._of("send")[-1][2], 78)
        self.assertEqual((await self.db.get_client_topic(10))["thread_id"], 78)

    async def test_staff_handler_note_reply_and_ignores(self) -> None:
        from exchange.handlers.client_chat import staff_to_client

        clients = self.panel.clients
        await clients.from_client(_tg_message(chat_id=10, user_id=10, text="привет"))
        sent_before = len(self._of("send"))

        def staff_msg(text, mid, user_id=2):
            return _tg_message(
                chat_id=self.GROUP, user_id=user_id, text=text, thread=77,
                chat_type="supergroup", first_name="Оля", username="olya", message_id=mid,
            )

        await staff_to_client(staff_msg("!клиент нервный", 60), self.settings, self.db, self.panel)
        await staff_to_client(staff_msg("/stats", 61), self.settings, self.db, self.panel)
        await staff_to_client(staff_msg("я не сотрудник", 62, user_id=999), self.settings, self.db, self.panel)
        self.assertEqual(len(self._of("send")), sent_before)  # клиенту ничего не ушло
        self.assertIn(("react", 60, "👀"), self.calls)

        await staff_to_client(staff_msg("Здравствуйте!", 63), self.settings, self.db, self.panel)
        self.assertEqual(self._of("send")[-1][1], 10)
        self.assertIn(("react", 63, "👍"), self.calls)
        log = await self.db.list_chat_log(10)
        self.assertEqual([r["direction"] for r in log], ["in", "note", "out"])

    async def test_relay_from_fallback(self) -> None:
        from exchange.handlers.fallback import relay_to_support
        from exchange.models import utcnow

        self.panel.clients._last_ack[10] = utcnow()  # без «передали оператору»
        msg = _tg_message(chat_id=10, user_id=10, text="вопрос")
        self.assertTrue(await relay_to_support(msg, self.settings, self.panel))
        cmd = _tg_message(chat_id=10, user_id=10, text="/unknown", message_id=2)
        self.assertFalse(await relay_to_support(cmd, self.settings, self.panel))
        staff = _tg_message(chat_id=2, user_id=2, text="я саппорт", message_id=3)
        self.assertFalse(await relay_to_support(staff, self.settings, self.panel))
        self.assertEqual(len(await self.db.list_chat_log(10)), 1)

    async def test_bot_service_messages_are_deleted(self) -> None:
        from aiogram.types import ForumTopicEdited

        from exchange.handlers.client_chat import hide_bot_service_message

        self.bot.id = 555

        def service(mid, user_id):
            return _tg_message(
                chat_id=self.GROUP, user_id=user_id, thread=77, chat_type="supergroup",
                message_id=mid, forum_topic_edited=ForumTopicEdited(name="💳 @c"),
            )

        await hide_bot_service_message(service(70, 555), self.settings, self.bot)
        await hide_bot_service_message(service(71, 2), self.settings, self.bot)  # человек
        other = _settings(staff_chat_id=-1, staff_topic_mode="client")
        await hide_bot_service_message(service(72, 555), other, self.bot)  # чужая группа
        self.assertEqual(self._of("delete"), [("delete", 70)])

    def test_ack_throttled_and_help_text(self) -> None:
        from exchange.handlers.common import help_text

        clients = self.panel.clients
        self.assertTrue(clients.need_ack(10))
        self.assertFalse(clients.need_ack(10))
        self.assertTrue(clients.need_ack(11))
        text = help_text(self.settings)
        self.assertIn("Напишите вопрос прямо в этот чат", text)
        self.assertNotIn("@Georgina771", text)
        old = help_text(_settings(staff_topic_mode="order"))
        self.assertIn("@Georgina771", old)


class StaleOrderTests(unittest.IsolatedAsyncioTestCase):
    """ORDER_MAX_AGE_HOURS: неоплаченная заявка старше 8 ч — отмена, оплаченная — алерт."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.changed = []

        async def on_change(order):
            self.changed.append((order.public_id, order.status))

        self.orders = OrderService(
            db=self.db, settings=self.settings,
            receipt_checker=MockReceiptChecker(), on_change=on_change,
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def _order(self, client_id, *, hours_ago, status=None):
        from datetime import timedelta

        from exchange.models import iso, utcnow

        order = await self.orders.create_order(
            client_tg_id=client_id, client_username=f"c{client_id}",
            amount_rub=25000, usdt_address="",
        )
        if status is not None:
            order = await self.db.update_fields(order.id, status=status)
        await self.db.conn.execute(
            "UPDATE orders SET created_at = ? WHERE id = ?",
            (iso(utcnow() - timedelta(hours=hours_ago)), order.id),
        )
        await self.db.conn.commit()
        return await self.db.get_order_by_id(order.id)

    async def test_unpaid_cancelled_paid_only_alerted_once(self) -> None:
        old_new = await self._order(1, hours_ago=9)
        old_pay = await self._order(2, hours_ago=9, status=OrderStatus.AWAITING_PAYMENT)
        fresh = await self._order(3, hours_ago=1)
        paid = await self._order(4, hours_ago=9, status=OrderStatus.AWAITING_PAYOUT)
        review = await self._order(5, hours_ago=8.5, status=OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.changed.clear()

        cancelled, stale = await self.orders.handle_stale()
        self.assertEqual(
            [(o.public_id, was) for o, was in cancelled],
            [(old_new.public_id, OrderStatus.AWAITING_REQUISITES),
             (old_pay.public_id, OrderStatus.AWAITING_PAYMENT)],
        )
        for order, _ in cancelled:
            self.assertEqual(order.status, OrderStatus.CANCELLED)
            self.assertIn("Не оплачена за 8 ч", order.cancel_reason)
        # Панель и тема клиента узнали об отмене
        self.assertIn((old_new.public_id, OrderStatus.CANCELLED), self.changed)
        # Оплаченные не отменены — только алерт
        self.assertEqual({o.public_id for o in stale}, {paid.public_id, review.public_id})
        self.assertEqual(
            (await self.db.get_order_by_id(paid.id)).status, OrderStatus.AWAITING_PAYOUT
        )
        self.assertEqual(
            (await self.db.get_order_by_id(fresh.id)).status, OrderStatus.AWAITING_REQUISITES
        )

        # Повторный проход: ничего нового
        cancelled, stale = await self.orders.handle_stale()
        self.assertEqual((cancelled, stale), ([], []))

    async def test_disabled_with_zero(self) -> None:
        from dataclasses import replace

        await self._order(1, hours_ago=100)
        self.orders.settings = replace(self.settings, order_max_age_hours=0)
        self.assertEqual(await self.orders.handle_stale(), ([], []))

    async def test_alert_texts(self) -> None:
        from exchange.staff_card import stale_cancel_alert, stale_hold_alert

        order = await self._order(1, hours_ago=9)
        text = stale_cancel_alert(order, hours=8, was=OrderStatus.AWAITING_REQUISITES)
        self.assertIn(f"{order.public_id} отменена по таймеру", text)
        self.assertIn("Не оплачена за 8 ч", text)
        self.assertIn("Ожидает реквизиты", text)
        self.assertIn("@c1", text)
        hold = stale_hold_alert(order, hours=8, owner="@olya")
        self.assertIn("висит больше 8 ч", hold)
        self.assertIn("не отменена", hold)
        self.assertIn("Ведёт: @olya", hold)
        self.assertIn("Никто не взял", stale_hold_alert(order, hours=8, owner=None))


class TopicInputIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """
    Сквозной сценарий в теме клиента (диспетчер бота, Telegram подменён):
    сотрудник выдаёт реквизиты прямо в теме, а не в личке.
    """

    GROUP = -100500
    THREAD = 77

    async def asyncSetUp(self) -> None:
        from datetime import datetime, timezone

        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.fsm.strategy import FSMStrategy
        from aiogram.methods import (
            AnswerCallbackQuery, CopyMessage, CreateForumTopic, GetMe, SendMessage,
        )
        from aiogram.types import Chat, ForumTopic, Message, MessageId, User

        from exchange.context import AppContext, ContextMiddleware
        from exchange.handlers import setup_routers
        from exchange.rates import RateService
        from exchange.screen import setup_screen
        from exchange.staff_panel import StaffPanel

        calls = self.calls = []
        thread_id = self.THREAD

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                calls.append(method)
                now = datetime.now(timezone.utc)
                if isinstance(method, SendMessage):
                    private = method.chat_id > 0
                    return Message(
                        message_id=len(calls), date=now,
                        chat=Chat(id=method.chat_id, type="private" if private else "supergroup"),
                        text=method.text, message_thread_id=method.message_thread_id,
                    )
                if isinstance(method, CreateForumTopic):
                    return ForumTopic(message_thread_id=thread_id, name=method.name, icon_color=0)
                if isinstance(method, CopyMessage):
                    return MessageId(message_id=len(calls))
                if isinstance(method, GetMe):
                    return User(id=999, is_bot=True, first_name="bot", username="testbot")
                if isinstance(method, AnswerCallbackQuery):
                    return True
                return True

            async def stream_content(self, *a, **kw):
                yield b""

            async def close(self):
                pass

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        settings = _settings(
            database_path=db_path, staff_chat_id=self.GROUP, staff_topic_mode="client",
        )
        self.db = Database(db_path)
        await self.db.connect()
        self.bot = Bot("123:abc", session=FakeSession())
        panel = StaffPanel(self.bot, settings, self.db)
        panel._forum = True
        self.orders = OrderService(
            db=self.db, settings=settings, receipt_checker=MockReceiptChecker(),
            on_change=panel.sync,
        )
        ctx = AppContext(settings=settings, db=self.db, orders=self.orders,
                         rates=RateService(settings), panel=panel)
        self.dp = Dispatcher(storage=MemoryStorage(), fsm_strategy=FSMStrategy.USER_IN_TOPIC)
        self.dp.update.middleware(ContextMiddleware(ctx))
        setup_screen(self.bot, self.dp)
        setup_routers(self.dp)
        self.upd = 0

    async def asyncTearDown(self) -> None:
        for router in list(self.dp.sub_routers):
            router._parent_router = None
        self.dp.sub_routers.clear()
        await self.db.close()
        self.tmp.cleanup()

    async def _feed(self, user_id: int, *, data: str | None = None, text: str | None = None):
        from datetime import datetime, timezone

        from aiogram.types import CallbackQuery, Chat, Message, Update, User

        self.upd += 1
        user = User(id=user_id, is_bot=False, first_name=f"S{user_id}", username=f"s{user_id}")
        chat = Chat(id=self.GROUP, type="supergroup", is_forum=True)
        now = datetime.now(timezone.utc)
        topic = dict(message_thread_id=self.THREAD, is_topic_message=True)
        if data is not None:
            m = Message(message_id=500 + self.upd, date=now, chat=chat, text="card", **topic)
            update = Update(update_id=self.upd, callback_query=CallbackQuery(
                id=str(self.upd), from_user=user, chat_instance="x", message=m, data=data))
        else:
            update = Update(update_id=self.upd, message=Message(
                message_id=600 + self.upd, date=now, chat=chat, from_user=user,
                text=text, **topic))
        await self.dp.feed_update(self.bot, update)

    def _sent(self, chat_id):
        from aiogram.methods import SendMessage

        return [m for m in self.calls if isinstance(m, SendMessage) and m.chat_id == chat_id]

    def _alerts(self):
        from aiogram.methods import AnswerCallbackQuery

        return [m.text for m in self.calls if isinstance(m, AnswerCallbackQuery) and m.show_alert]

    async def test_requisites_entered_in_client_topic(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        to_client_before = len(self._sent(10))

        # 1. «Выдать реквизиты» в теме → вопрос в ту же тему, не в личку
        await self._feed(2, data=f"support:req:{order.id}")
        prompt = self._sent(self.GROUP)[-1]
        self.assertEqual(prompt.message_thread_id, self.THREAD)
        self.assertIn("ответьте здесь", prompt.text)
        self.assertIn("Шаг 1 из 3", prompt.text)
        self.assertEqual(self._sent(2), [])  # в личку ничего

        # 2. Банк кнопкой; чужая кнопка не срабатывает
        await self._feed(1, data="reqbank:0")
        self.assertTrue(any("другой сотрудник" in (a or "") for a in self._alerts()))
        await self._feed(2, data="reqbank:0")
        self.assertIn("Шаг 2 из 3", self._sent(self.GROUP)[-1].text)
        self.assertEqual(self._sent(self.GROUP)[-1].message_thread_id, self.THREAD)

        # 3. Номер текстом в теме — это ответ боту, клиенту он не уходит
        await self._feed(2, text="+7 900 123-45-67")
        self.assertIn("Шаг 3 из 3", self._sent(self.GROUP)[-1].text)
        self.assertEqual(len(self._sent(10)), to_client_before)

        # 4. Получатель — пропустить, проверка, отправить клиенту
        await self._feed(2, data="reqholder:skip")
        self.assertIn("Проверьте реквизиты", self._sent(self.GROUP)[-1].text)
        await self._feed(2, data="reqconfirm")
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT)
        self.assertIn("9001234567", order.requisites_detail.replace(" ", "").replace("-", ""))
        client_msgs = self._sent(10)[to_client_before:]
        self.assertEqual(len(client_msgs), 1)  # одна карточка с реквизитами
        self.assertFalse(client_msgs[0].text.startswith("💬 <b>Поддержка</b>"))
        self.assertIn("+7 900 123-45-67", client_msgs[0].text)

        # 5. Ввод закончен — сообщение в теме снова уходит клиенту
        await self._feed(2, text="Реквизиты отправил, ждём оплату")
        last = self._sent(10)[-1]
        self.assertTrue(last.text.startswith("💬 <b>Поддержка</b>"))
        self.assertIn("ждём оплату", last.text)

    async def test_cancel_input_button(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        await self._feed(2, data=f"support:rate:{order.id}")
        prompt = self._sent(self.GROUP)[-1]
        self.assertIn("Введите новый курс", prompt.text)
        buttons = [b.callback_data for row in prompt.reply_markup.inline_keyboard for b in row]
        self.assertIn("staffinput:cancel", buttons)

        await self._feed(1, data="staffinput:cancel")  # чужой ввод не отменить
        self.assertTrue(any("другой сотрудник" in (a or "") for a in self._alerts()))
        await self._feed(2, data="staffinput:cancel")
        await self._feed(2, text="Здравствуйте!")
        self.assertTrue(self._sent(10)[-1].text.startswith("💬 <b>Поддержка</b>"))  # снова переписка
        self.assertEqual((await self.db.get_order_by_id(order.id)).rate, order.rate)

    async def test_change_amount_in_topic(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        await self._feed(2, data=f"support:amount:{order.id}")
        prompt = self._sent(self.GROUP)[-1]
        self.assertEqual(prompt.message_thread_id, self.THREAD)
        self.assertIn("Введите новую сумму", prompt.text)
        await self._feed(2, text="35 000")
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.amount_rub, 35000)
        event = [m.text for m in self._sent(self.GROUP) if "сумму изменил" in (m.text or "")][-1]
        self.assertIn("25 000 → <b>35 000 ₽</b>", event)
        self.assertIn("Сумма заявки изменена", self._sent(10)[-1].text)
        # Сообщение в теме — это ответ боту, клиенту «35 000» не уходит
        self.assertFalse(any((m.text or "").startswith("💬 <b>Поддержка</b>\n35") for m in self._sent(10)))

    async def test_wallet_in_topic_no_duplicate_card(self) -> None:
        from aiogram.methods import DeleteMessage

        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        card_id = (await self.db.get_staff_card(order.id))[1]
        await self._feed(1, data=f"wallet:set:{order.id}")  # админ, кнопка в теме
        self.assertIn("Вставьте адрес, который прислал клиент", self._sent(self.GROUP)[-1].text)
        before = len(self._sent(self.GROUP))
        await self._feed(1, text="TDGFSGMSriVkwGS6ocWV17NT3K7dzTdUfB")

        new = self._sent(self.GROUP)[before:]
        self.assertIn(f"<b>{order.public_id}</b>: кошелёк указал @s1", new[0].text)
        self.assertIsNone(new[0].reply_markup)  # без второй копии карточки и кнопок
        # Карточка с кнопками переехала вниз: старая удалена, новая — последней
        self.assertTrue(any(isinstance(m, DeleteMessage) and m.message_id == card_id
                            for m in self.calls))
        self.assertIn(order.public_id, new[-1].text)
        self.assertIsNotNone(new[-1].reply_markup)
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.usdt_address, "TDGFSGMSriVkwGS6ocWV17NT3K7dzTdUfB")
        # Клиенту пришло уведомление с адресом
        self.assertIn("Оператор указал кошелёк", self._sent(10)[-1].text)
        self.assertIn("TDGFSGMSriVkwGS6ocWV17NT3K7dzTdUfB", self._sent(10)[-1].text)

        # Смена адреса: в теме — кто сменил, было → стало; вопрос — для сотрудника
        await self._feed(1, data=f"wallet:set:{order.id}")
        self.assertIn("Вставьте адрес, который прислал клиент", self._sent(self.GROUP)[-1].text)
        await self._feed(1, text="TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")
        event = [m.text for m in self._sent(self.GROUP) if "кошелёк сменил" in (m.text or "")][-1]
        self.assertIn("было: <code>TDGFSGMSriVkwGS6ocWV17NT3K7dzTdUfB</code>", event)
        self.assertIn("стало: <code>TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t</code>", event)
        self.assertIn("Оператор сменил кошелёк", self._sent(10)[-1].text)
        log = await self.db.list_chat_log(10)
        self.assertTrue(any("кошелёк сменил" in r["text"] for r in log))


class PaymentReminderTests(unittest.IsolatedAsyncioTestCase):
    """Пока заявка ждёт оплату — напоминание клиенту каждые 10 минут."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db, settings=self.settings, receipt_checker=MockReceiptChecker()
        )
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        self.order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        self.t0 = self.order.requisites_at

        calls = self.calls = []
        blocked = self.blocked = set()

        class FakeBot:
            async def send_message(self, chat_id, text, **kw):
                from types import SimpleNamespace

                from aiogram.exceptions import TelegramForbiddenError

                if chat_id in blocked:
                    raise TelegramForbiddenError(method=None, message="Forbidden: blocked")
                mid = 100 + len(calls)
                calls.append(("send", chat_id, mid, text, kw.get("reply_markup")))
                return SimpleNamespace(message_id=mid)

            async def delete_message(self, chat_id, message_id):
                calls.append(("delete", chat_id, message_id))

        self.bot = FakeBot()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def _run(self, minutes: float):
        from datetime import timedelta

        from exchange.payment_reminders import send_payment_reminders

        return await send_payment_reminders(
            self.bot, self.db, self.settings, now=self.t0 + timedelta(minutes=minutes)
        )

    def _sends(self):
        return [c for c in self.calls if c[0] == "send"]

    async def test_every_ten_minutes_until_deadline(self) -> None:
        self.assertEqual(await self._run(5), [])  # рано
        self.assertEqual(len(await self._run(10)), 1)
        first = self._sends()[-1]
        self.assertEqual(first[1], 10)
        self.assertIn("Осталось 20 мин на оплату", first[3])
        self.assertIn(self.order.public_id, first[3])
        button = first[4].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, f"client:open:{self.order.id}:0")

        self.assertEqual(await self._run(15), [])  # 5 мин после прошлого — рано
        self.assertEqual(len(await self._run(20)), 1)
        self.assertIn("Осталось 10 мин", self._sends()[-1][3])
        self.assertIn(("delete", 10, first[2]), self.calls)  # прошлое удалено

        self.assertEqual(await self._run(29), [])  # до конца < 2 мин — не тревожим
        self.assertEqual(len(self._sends()), 2)

        # Срок продлили до 60 мин — напоминания продолжаются
        await self.orders.extend_payment(self.order, support_tg_id=2)
        self.assertEqual(len(await self._run(30)), 1)
        self.assertIn("Осталось 30 мин", self._sends()[-1][3])

    async def test_stops_after_receipt_and_when_disabled(self) -> None:
        from dataclasses import replace

        await self.orders.submit_receipt(
            self.order, file_id="pdf1", file_unique_id="u1", file_bytes=b"ok",
            filename="чек.pdf", mime_type="application/pdf",
        )
        self.assertEqual(await self._run(10), [])

        order = await self.orders.create_order(
            client_tg_id=11, client_username="d", amount_rub=5000, usdt_address="",
        )
        await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7901")
        )
        self.settings = replace(self.settings, payment_reminder_minutes=0)
        self.assertEqual(await self._run(60 * 24), [])
        self.assertEqual(self._sends(), [])

    async def test_blocked_client_not_retried_every_minute(self) -> None:
        self.blocked.add(10)
        self.assertEqual(await self._run(10), [])
        order = await self.db.get_order_by_id(self.order.id)
        self.assertIn("reminder_at", order.extra)  # время отмечено — следующая попытка через 10 мин
        self.assertEqual(await self._run(11), [])


class StatsTests(unittest.IsolatedAsyncioTestCase):
    async def test_stats_text(self) -> None:
        from exchange.stats import build_stats_text

        tmp = tempfile.TemporaryDirectory()
        db = Database(Path(tmp.name) / "s.db")
        await db.connect()
        try:
            orders = OrderService(
                db=db, settings=_settings(), receipt_checker=MockReceiptChecker()
            )
            o = await orders.create_order(
                client_tg_id=1, client_username=None, amount_rub=10000,
                usdt_address="TE7Ut7NwLifP2XPdtz761z57MkEWJUTu7m",
            )
            # Завершённая заявка с известной себестоимостью
            await db.update_fields(
                o.id, status=OrderStatus.COMPLETED,
                extra={"effective_cost": 95.0, "margin_percent": 6.3},
            )
            await db.take_order(o.id, tg_id=2, name="@sup")
            o2 = await orders.create_order(
                client_tg_id=5, client_username=None, amount_rub=3000, usdt_address="",
            )
            await orders.cancel(o2, reason="тест")

            text = await build_stats_text(db)
            self.assertIn("Сегодня", text)
            self.assertIn("Заявок: <b>2</b> · завершено 1", text)
            self.assertIn("10 000 ₽", text)
            self.assertIn("@sup — 1", text)
            self.assertIn("Прибыль", text)
        finally:
            await db.close()
            tmp.cleanup()


class ScreenMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_middleware_deletes_previous(self) -> None:
        from datetime import datetime, timezone

        from aiogram.methods import SendMessage
        from aiogram.types import Chat, Message

        from exchange.screen import (
            ScreenRequestMiddleware,
            ScreenTracker,
            Step,
            _current_step,
        )

        deleted: list[int] = []

        class FakeBot:
            async def delete_message(self, *, chat_id, message_id):
                deleted.append(message_id)

        counter = iter(range(100, 200))

        async def make_request(bot, method):
            return Message(
                message_id=next(counter),
                date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
            )

        mw = ScreenRequestMiddleware(ScreenTracker())
        bot = FakeBot()

        token = _current_step.set(Step(chat_id=10))
        await mw(make_request, bot, SendMessage(chat_id=10, text="шаг 1"))
        _current_step.reset(token)
        self.assertEqual(deleted, [])

        token = _current_step.set(Step(chat_id=10))
        await mw(make_request, bot, SendMessage(chat_id=10, text="шаг 2"))
        _current_step.reset(token)
        self.assertEqual(deleted, [100])


class PaymentDeadlineTests(unittest.IsolatedAsyncioTestCase):
    """30 минут на оплату; саппорт продлевает до 60 (клиент говорит с банком)."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db,
            settings=_settings(database_path=db_path),
            receipt_checker=MockReceiptChecker(),
        )
        order = await self.orders.create_order(
            client_tg_id=20, client_username=None, amount_rub=5000, usdt_address="",
        )
        self.order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def _minutes(self, order) -> float:
        return (order.payment_deadline_at - order.requisites_at).total_seconds() / 60

    async def test_default_30_then_extend_to_60_once(self) -> None:
        self.assertAlmostEqual(self._minutes(self.order), 30, delta=0.1)
        order = await self.orders.extend_payment(self.order, support_tg_id=2)
        self.assertAlmostEqual(self._minutes(order), 60, delta=0.1)
        self.assertTrue(order.extra.get("deadline_extended"))
        with self.assertRaises(OrderError):
            await self.orders.extend_payment(order, support_tg_id=2)

    async def test_extend_only_while_awaiting_payment(self) -> None:
        order = await self.orders.cancel(self.order, reason="тест")
        with self.assertRaises(OrderError):
            await self.orders.extend_payment(order, support_tg_id=2)

    async def test_repay_gives_fresh_deadline(self) -> None:
        from datetime import datetime, timezone

        order, _ = await self.orders.submit_receipt(
            self.order, file_id="f", file_unique_id="u", file_bytes=b"ok",
            filename="ok.pdf", mime_type="application/pdf",
        )
        order = await self.orders.support_request_new_payment(order, support_tg_id=2)
        left = (order.payment_deadline_at - datetime.now(timezone.utc)).total_seconds() / 60
        self.assertAlmostEqual(left, 30, delta=0.2)


class PdfVideoTrustedTests(unittest.IsolatedAsyncioTestCase):
    """Чек только PDF; видео перевода; доверенным клиентам видео не нужно."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db,
            settings=_settings(database_path=db_path),
            receipt_checker=MockReceiptChecker(),
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def _paid_order(self, client_id: int):
        order = await self.orders.create_order(
            client_tg_id=client_id, client_username="c", amount_rub=5000, usdt_address="",
        )
        return await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )

    async def test_new_client_needs_video_and_it_is_stored(self) -> None:
        from exchange.client_card import client_card
        from exchange.keyboards import support_order_kb
        from exchange.staff_card import staff_card

        order = await self._paid_order(30)
        self.assertTrue(order.extra["video_required"])
        self.assertIn("запись экрана", client_card(order))
        self.assertNotIn("скриншот", client_card(order))
        order, _ = await self.orders.submit_receipt(
            order, file_id="pdf", file_unique_id="u", file_bytes=b"ok",
            filename="check.pdf", mime_type="application/pdf",
            video_file_id="vid", video_kind="video",
        )
        self.assertEqual(order.extra["payment_video_file_id"], "vid")
        self.assertIn("🎥 Видео перевода: есть", staff_card(order))
        data = [b.callback_data for row in support_order_kb(order).inline_keyboard for b in row]
        self.assertIn(f"support:video:{order.id}", data)
        self.assertIn(f"staff:trust:{order.id}", data)

    async def test_trusted_client_skips_video(self) -> None:
        from exchange.client_card import client_card
        from exchange.keyboards import support_order_kb
        from exchange.staff_card import staff_card

        # Отметили доверенным по прошлой заявке — активная тоже обновилась
        first = await self._paid_order(31)
        first = await self.orders.set_client_trusted(first, trusted=True, by_tg_id=2)
        self.assertFalse(first.extra["video_required"])
        self.assertTrue(await self.db.is_trusted(31))
        self.assertNotIn("запись экрана", client_card(first))
        self.assertIn("⭐ доверенный", staff_card(first))
        data = [b.callback_data for row in support_order_kb(first).inline_keyboard for b in row]
        self.assertIn(f"staff:untrust:{first.id}", data)

        # Новая заявка доверенного — сразу без видео
        await self.orders.cancel(first, reason="тест")
        second = await self._paid_order(31)
        self.assertFalse(second.extra["video_required"])

        # Убрали из доверенных — снова нужно видео
        second = await self.orders.set_client_trusted(second, trusted=False, by_tg_id=2)
        self.assertTrue(second.extra["video_required"])
        self.assertFalse(await self.db.is_trusted(31))

    def test_help_has_no_screenshot(self) -> None:
        from exchange.handlers.common import help_text

        text = help_text(_settings())
        self.assertNotIn("скриншот", text.lower())
        self.assertIn("PDF", text)
        self.assertIn("видео перевода", text)

    def test_pdf_detection(self) -> None:
        from types import SimpleNamespace

        from exchange.handlers.client import _is_pdf

        self.assertTrue(_is_pdf(SimpleNamespace(mime_type="application/pdf", file_name="a")))
        self.assertTrue(_is_pdf(SimpleNamespace(mime_type=None, file_name="Чек.PDF")))
        self.assertFalse(_is_pdf(SimpleNamespace(mime_type="image/jpeg", file_name="a.jpg")))


class ReceiptFlowIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """
    Сквозной сценарий через диспетчер бота (Telegram подменён):
    «Я оплатил» → PDF → видео / «Нет видео».
    """

    async def asyncSetUp(self) -> None:
        from datetime import datetime, timezone

        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.methods import GetFile, GetMe, SendMessage
        from aiogram.types import Chat, File, Message, User

        from exchange.context import AppContext, ContextMiddleware
        from exchange.handlers import setup_routers
        from exchange.rates import RateService
        from exchange.staff_panel import StaffPanel

        sent = self.sent = []

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                if isinstance(method, SendMessage):
                    sent.append(method.text)
                    return Message(
                        message_id=len(sent), date=datetime.now(timezone.utc),
                        chat=Chat(id=method.chat_id, type="private"), text=method.text,
                    )
                if isinstance(method, GetMe):
                    return User(id=999, is_bot=True, first_name="bot", username="testbot")
                if isinstance(method, GetFile):
                    return File(file_id=method.file_id, file_unique_id="u", file_path="f.pdf")
                return True

            async def stream_content(self, url, headers=None, timeout=30,
                                     chunk_size=65536, raise_for_status=True):
                yield b"%PDF-1.4 ok"

            async def close(self):
                pass

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.bot = Bot("123:abc", session=FakeSession())
        panel = StaffPanel(self.bot, settings, self.db)
        self.orders = OrderService(
            db=self.db, settings=settings, receipt_checker=MockReceiptChecker(),
            on_change=panel.sync,
        )
        ctx = AppContext(settings=settings, db=self.db, orders=self.orders,
                         rates=RateService(settings), panel=panel)
        self.dp = Dispatcher(storage=MemoryStorage())
        self.dp.update.middleware(ContextMiddleware(ctx))
        setup_routers(self.dp)
        self.upd = 0

    async def asyncTearDown(self) -> None:
        # Роутеры — общие на модуль: отцепляем, чтобы следующий тест
        # мог подключить их к своему диспетчеру
        for router in list(self.dp.sub_routers):
            router._parent_router = None
        self.dp.sub_routers.clear()
        await self.db.close()
        self.tmp.cleanup()

    async def _feed(self, user_id: int, *, data: str | None = None, **msg) -> None:
        from datetime import datetime, timezone

        from aiogram.types import CallbackQuery, Chat, Message, Update, User

        self.upd += 1
        user = User(id=user_id, is_bot=False, first_name="C", username="c")
        chat = Chat(id=user_id, type="private")
        now = datetime.now(timezone.utc)
        if data is not None:
            m = Message(message_id=500 + self.upd, date=now, chat=chat, text="card")
            update = Update(update_id=self.upd, callback_query=CallbackQuery(
                id=str(self.upd), from_user=user, chat_instance="x", message=m, data=data))
        else:
            update = Update(update_id=self.upd, message=Message(
                message_id=self.upd, date=now, chat=chat, from_user=user, **msg))
        await self.dp.feed_update(self.bot, update)

    async def _order_waiting_payment(self, client_id: int):
        order = await self.orders.create_order(
            client_tg_id=client_id, client_username="c", amount_rub=5000, usdt_address="",
        )
        return await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )

    def _pdf(self):
        from aiogram.types import Document

        return {"document": Document(file_id="pdf1", file_unique_id="p1",
                                     file_name="чек.pdf", mime_type="application/pdf")}

    async def test_cancel_upload_goes_to_my_orders(self) -> None:
        order = await self._order_waiting_payment(42)
        await self._feed(42, data=f"client:upload:{order.id}")
        await self._feed(42, text="/cancel", entities=[
            {"type": "bot_command", "offset": 0, "length": 7}])
        self.assertIn("Ваши заявки", self.sent[-1])
        self.assertIn("5\xa0000 ₽", self.sent[-1])
        # Загрузка брошена: PDF после отмены уже не принимается как чек
        self.assertIsNone(await self.dp.fsm.get_context(
            self.bot, chat_id=42, user_id=42).get_state())

    async def test_photo_rejected_pdf_then_video(self) -> None:
        from aiogram.types import PhotoSize, Video

        order = await self._order_waiting_payment(40)
        await self._feed(40, data=f"client:upload:{order.id}")
        self.assertIn("чек в формате PDF", self.sent[-1])
        # Фото не принимаем
        await self._feed(40, photo=[PhotoSize(file_id="ph", file_unique_id="ph", width=1, height=1)])
        self.assertIn("Нужен <b>чек в формате PDF</b>", self.sent[-1])
        # PDF → просим видео
        await self._feed(40, **self._pdf())
        self.assertIn("Шаг 2 из 2", self.sent[-1])
        # Видео → чек уходит на проверку вместе с видео
        await self._feed(40, video=Video(file_id="vid1", file_unique_id="v1",
                                         width=1, height=1, duration=5))
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertEqual(order.receipt_file_id, "pdf1")
        self.assertEqual(order.extra["payment_video_file_id"], "vid1")

    async def test_no_video_not_trusted_goes_to_support(self) -> None:
        order = await self._order_waiting_payment(41)
        await self._feed(41, data=f"client:upload:{order.id}")
        await self._feed(41, **self._pdf())
        await self._feed(41, data="client:novideo")
        self.assertIn("Georgina771", self.sent[-1])
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT)  # ждёт видео/оператора
        self.assertTrue(order.extra.get("no_video"))

    async def test_no_video_trusted_goes_on(self) -> None:
        order = await self._order_waiting_payment(42)
        order = await self.orders.set_client_trusted(order, trusted=True, by_tg_id=1)
        await self._feed(42, data=f"client:upload:{order.id}")
        await self._feed(42, **self._pdf())
        await self._feed(42, data="client:novideo")
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertIsNone(order.extra.get("payment_video_file_id"))


class SavedReceiptTests(unittest.IsolatedAsyncioTestCase):
    """
    PDF-чек сохраняется в заявке: клиент нажал «Нет видео», ушёл к оператору —
    второй раз чек не просим, а «Сделать доверенным» сразу отправляет его на проверку.
    """

    CLIENT = 10

    async def asyncSetUp(self) -> None:
        from datetime import datetime, timezone

        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.fsm.strategy import FSMStrategy
        from aiogram.methods import GetFile, GetMe, SendMessage
        from aiogram.types import Chat, File, Message, User

        from exchange.context import AppContext, ContextMiddleware
        from exchange.handlers import setup_routers
        from exchange.rates import RateService
        from exchange.screen import setup_screen
        from exchange.staff_panel import StaffPanel

        calls = self.calls = []

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                calls.append(method)
                now = datetime.now(timezone.utc)
                if isinstance(method, SendMessage):
                    return Message(
                        message_id=len(calls), date=now,
                        chat=Chat(id=method.chat_id, type="private"), text=method.text,
                    )
                if isinstance(method, GetFile):
                    return File(file_id=method.file_id, file_unique_id="u", file_path="r.pdf")
                if isinstance(method, GetMe):
                    return User(id=999, is_bot=True, first_name="bot", username="testbot")
                return True

            async def stream_content(self, *a, **kw):
                yield b"%PDF-1.4 ok"

            async def close(self):
                pass

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.bot = Bot("123:abc", session=FakeSession())
        panel = StaffPanel(self.bot, settings, self.db)
        self.orders = OrderService(
            db=self.db, settings=settings, receipt_checker=MockReceiptChecker(),
            on_change=panel.sync,
        )
        ctx = AppContext(settings=settings, db=self.db, orders=self.orders,
                         rates=RateService(settings), panel=panel)
        self.dp = Dispatcher(storage=MemoryStorage(), fsm_strategy=FSMStrategy.USER_IN_TOPIC)
        self.dp.update.middleware(ContextMiddleware(ctx))
        setup_screen(self.bot, self.dp)
        setup_routers(self.dp)
        self.upd = 0

        order = await self.orders.create_order(
            client_tg_id=self.CLIENT, client_username="c", amount_rub=35000, usdt_address="",
        )
        self.order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )

    async def asyncTearDown(self) -> None:
        for router in list(self.dp.sub_routers):
            router._parent_router = None
        self.dp.sub_routers.clear()
        await self.db.close()
        self.tmp.cleanup()

    async def _feed(self, user_id: int, *, data: str | None = None, pdf: bool = False):
        from datetime import datetime, timezone

        from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User

        self.upd += 1
        user = User(id=user_id, is_bot=False, first_name=f"U{user_id}")
        chat = Chat(id=user_id, type="private")
        now = datetime.now(timezone.utc)
        if data is not None:
            m = Message(message_id=500 + self.upd, date=now, chat=chat, text="card")
            update = Update(update_id=self.upd, callback_query=CallbackQuery(
                id=str(self.upd), from_user=user, chat_instance="x", message=m, data=data))
        else:
            doc = Document(file_id="pdf1", file_unique_id="pdfu1", file_name="чек.pdf",
                           mime_type="application/pdf") if pdf else None
            update = Update(update_id=self.upd, message=Message(
                message_id=600 + self.upd, date=now, chat=chat, from_user=user,
                document=doc, text=None if pdf else "Привет"))
        await self.dp.feed_update(self.bot, update)

    def _to_client(self):
        from aiogram.methods import SendMessage

        return [m.text for m in self.calls
                if isinstance(m, SendMessage) and m.chat_id == self.CLIENT]

    async def _pdf_then_no_video(self):
        await self._feed(self.CLIENT, data=f"client:upload:{self.order.id}")
        self.assertIn("Шаг 1 из 2", self._to_client()[-1])
        await self._feed(self.CLIENT, pdf=True)
        self.assertIn("Шаг 2 из 2", self._to_client()[-1])
        await self._feed(self.CLIENT, data="client:novideo")
        self.assertIn("чек сохранён", self._to_client()[-1])
        from aiogram.methods import SendMessage

        kb = [m for m in self.calls if isinstance(m, SendMessage)][-1].reply_markup
        buttons = [b.callback_data for row in kb.inline_keyboard for b in row]
        self.assertIn("client:orders:0", buttons)  # « К моим заявкам
        self.assertIn(f"client:open:{self.order.id}:0", buttons)
        order = await self.db.get_order_by_id(self.order.id)
        self.assertEqual(order.extra["pending_pdf"]["pdf_file_id"], "pdf1")
        self.assertTrue(order.extra["no_video"])
        return order

    async def test_receipt_not_asked_twice(self) -> None:
        await self._pdf_then_no_video()
        # После «Нет видео» диалог загрузки закрыт — «Привет» не просит видео
        await self._feed(self.CLIENT)
        self.assertNotIn("видео перевода", self._to_client()[-1])

        # Снова «Я оплатил» → сразу шаг видео, чек не просим
        await self._feed(self.CLIENT, data=f"client:upload:{self.order.id}")
        last = self._to_client()[-1]
        self.assertIn("Чек уже получен", last)
        self.assertNotIn("Шаг 1 из 2", last)

        # «Прислать другой чек» — можно заменить
        await self._feed(self.CLIENT, data="client:repdf")
        self.assertIn("Шаг 1 из 2", self._to_client()[-1])

    async def test_trusted_after_no_video_submits_saved_receipt(self) -> None:
        await self._pdf_then_no_video()
        # Саппорт: «⭐ Сделать доверенным» → сохранённый чек сразу на проверку
        await self._feed(2, data=f"staff:trust:{self.order.id}")
        order = await self.db.get_order_by_id(self.order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertEqual(order.receipt_file_id, "pdf1")
        self.assertNotIn("pending_pdf", order.extra)
        self.assertNotIn("no_video", order.extra)
        self.assertIn("видео по этой заявке не нужно", self._to_client()[-1])

    async def test_trusted_then_client_opens_order(self) -> None:
        # Доверенным сделали до «Нет видео»: клиент на шаге видео жмёт «Нет видео»
        await self._feed(self.CLIENT, data=f"client:upload:{self.order.id}")
        await self._feed(self.CLIENT, pdf=True)
        await self._feed(2, data=f"staff:trust:{self.order.id}")
        order = await self.db.get_order_by_id(self.order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        # Диалог загрузки у клиента закрыт — кнопка «Нет видео» больше не сработает
        await self._feed(self.CLIENT, data="client:novideo")
        order = await self.db.get_order_by_id(self.order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)

    async def test_waive_video_once_then_warn_next_time(self) -> None:
        from exchange.client_card import client_card
        from exchange.keyboards import staff_order_kb

        await self._pdf_then_no_video()
        order = await self.db.get_order_by_id(self.order.id)
        buttons = [b.callback_data for row in staff_order_kb(order).inline_keyboard for b in row]
        self.assertIn(f"staff:novideo_once:{order.id}", buttons)

        # Саппорт: «✅ Принять без видео (разово)» → сохранённый чек на проверку
        await self._feed(2, data=f"staff:novideo_once:{order.id}")
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertTrue(order.extra["video_waived_once"])
        self.assertFalse(await self.db.is_trusted(self.CLIENT))  # не доверенный
        self.assertIn("в этот раз проверим оплату без видео", self._to_client()[-1])
        self.assertIn("В следующий раз", self._to_client()[-1])

        # Следующая заявка клиента — предупреждение, что видео обязательно
        await self.db.update_fields(order.id, status=OrderStatus.COMPLETED)
        nxt = await self.orders.create_order(
            client_tg_id=self.CLIENT, client_username="c", amount_rub=5000, usdt_address="",
        )
        self.assertEqual(nxt.extra["video_warned_after"], order.public_id)
        self.assertTrue(nxt.extra["video_required"])
        nxt = await self.orders.assign_requisites(
            nxt, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        self.assertIn("В прошлый раз мы приняли оплату без видео", client_card(nxt))
        await self._feed(self.CLIENT, data=f"client:upload:{nxt.id}")
        await self._feed(self.CLIENT, pdf=True)
        self.assertIn("в этот раз без видео подтвердить оплату не сможем", self._to_client()[-1])

    async def test_waive_before_receipt_then_only_pdf(self) -> None:
        await self._feed(2, data=f"staff:novideo_once:{self.order.id}")
        self.assertIn("в этот раз видео перевода не нужно", self._to_client()[-1])
        # Клиент: «Я оплатил» → только PDF, без шага видео
        await self._feed(self.CLIENT, data=f"client:upload:{self.order.id}")
        self.assertNotIn("Шаг 1 из 2", self._to_client()[-1])
        await self._feed(self.CLIENT, pdf=True)
        order = await self.db.get_order_by_id(self.order.id)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertFalse(any("Шаг 2 из 2" in t for t in self._to_client()))

def _make_pdf(lines, *, producer="iText 7", creator="Bank", mod=None) -> bytes:
    """Простой PDF с текстом (латиница/цифры) и метаданными — для тестов чтения."""
    content = "BT /F1 11 Tf 40 800 Td 14 TL " + " ".join(
        "(" + line.replace("(", "[").replace(")", "]") + ") '" for line in lines
    ) + " ET"
    mod = mod or "D:20261201122103+03'00'"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        "/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Producer ({producer}) /Creator ({creator}) "
        f"/CreationDate (D:20261201122103+03'00') /ModDate ({mod}) >>",
    ]
    out = "%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out.encode("latin-1")))
        out += f"{i} 0 obj\n{body}\nendobj\n"
    xref = len(out.encode("latin-1"))
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n"
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R /Info 6 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


SBER_TEXT = """СБЕР
Чек по операции
01.12.2026 12:21:03 (МСК)
Операция Перевод по СБП
ФИО получателя Иван Иванович И.
Телефон получателя +7 (900) 123-45-67
Банк получателя Т-Банк
ФИО отправителя Петр Петрович П.
Счет отправителя **** 1234
Сумма перевода 35 000,00 ₽
Комиссия 0,00 ₽
Идентификатор операции A5335094419391040000060011560401
Статус Успешно"""

TBANK_TEXT = """Т-Банк
01.12.2026
12:21:03
Итого 35 000 ₽
Перевод По номеру телефона
Статус Успешно
Сумма 35 000 ₽
Комиссия Без комиссии
Отправитель Петр Петров
Телефон получателя +7 (900) ***-**-67
Получатель Иван И.
Банк получателя Сбербанк
Квитанция № 1-23-456-789-012"""

ALFA_TEXT = """Альфа-Банк
Квитанция о переводе
Дата и время перевода 1 декабря 2026 г. 12:21
Сумма перевода 35 000,00 RUR
Карта отправителя 4276 55** **** 9876
Карта получателя 2200 70** **** 4321
Статус Выполнен
Номер операции C821120012345678"""


class PdfReceiptParseTests(unittest.TestCase):
    """Своя автопроверка PDF: чтение текста чека и сверка с заявкой."""

    def setUp(self) -> None:
        from datetime import datetime, timezone

        # Реквизиты выданы 01.12 12:05 МСК (09:05 UTC), сейчас 12:30 МСК
        self.issued = datetime(2026, 12, 1, 9, 5, tzinfo=timezone.utc)
        self.now = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)

    def _eval(self, text, *, amount=35000, detail="+7 900 123-45-67", producer="iText"):
        from exchange.receipt.pdf_check import PdfInfo, evaluate, normalize_text

        info = PdfInfo(ok=True, text=normalize_text(text), producer=producer)
        verdict, checks, facts = evaluate(
            info, expected_amount=amount, requisites_detail=detail,
            requisites_at=self.issued, now=self.now,
        )
        return verdict, {c.key: c for c in checks}, facts

    def test_sber_receipt_passes(self) -> None:
        verdict, checks, facts = self._eval(SBER_TEXT)
        self.assertEqual(verdict, "passed", [c.note for c in checks.values()])
        self.assertEqual(facts.bank, "Сбер")
        self.assertIn("A5335094419391040000060011560401", facts.operation_ids)

    def test_tbank_masked_phone_and_split_time(self) -> None:
        verdict, checks, facts = self._eval(TBANK_TEXT)
        self.assertEqual(verdict, "passed", [c.note for c in checks.values()])
        self.assertTrue(facts.has_time)
        self.assertEqual(facts.paid_at.strftime("%H:%M"), "12:21")

    def test_alfa_card_transfer(self) -> None:
        verdict, checks, _ = self._eval(ALFA_TEXT, detail="2200 7012 3456 4321")
        self.assertEqual(verdict, "passed", [c.note for c in checks.values()])
        # Карта отправителя не должна сойти за получателя
        verdict, checks, _ = self._eval(ALFA_TEXT, detail="2200 7012 3456 1111")
        self.assertEqual(checks["recipient"].verdict, "failed")

    def test_wrong_amount_recipient_old_and_declined(self) -> None:
        verdict, checks, _ = self._eval(SBER_TEXT, amount=40000)
        self.assertEqual(verdict, "failed")
        self.assertIn("35 000", checks["amount"].note)
        self.assertEqual(checks["amount"].client, "сумма в чеке не совпадает с суммой заявки")

        verdict, checks, _ = self._eval(SBER_TEXT, detail="+7 911 000-00-00")
        self.assertEqual(checks["recipient"].verdict, "failed")

        old = SBER_TEXT.replace("01.12.2026 12:21:03", "28.11.2026 18:00:00")
        verdict, checks, _ = self._eval(old)
        self.assertEqual(checks["time"].verdict, "failed")

        declined = SBER_TEXT.replace("Статус Успешно", "Статус Отклонен")
        verdict, checks, _ = self._eval(declined)
        self.assertEqual(checks["status"].verdict, "failed")

    def test_unreadable_parts_go_to_manual_review(self) -> None:
        text = "Перевод выполнен\nСумма 35 000 ₽\n01.12.2026 12:21"
        verdict, checks, _ = self._eval(text)  # телефона в чеке нет
        self.assertEqual(verdict, "review")
        self.assertEqual(checks["recipient"].verdict, "review")
        # Другой часовой пояс (Калининград −1 ч) — не провал, а ручная проверка
        verdict, checks, _ = self._eval(SBER_TEXT.replace("12:21:03", "11:21:03"))
        self.assertEqual(checks["time"].verdict, "review")

    def test_edited_or_printed_pdf(self) -> None:
        verdict, checks, _ = self._eval(SBER_TEXT, producer="iLovePDF")
        self.assertEqual(checks["file"].verdict, "failed")
        verdict, checks, _ = self._eval(SBER_TEXT, producer="Skia/PDF m120")
        self.assertEqual(verdict, "review")

    def test_read_real_pdf_bytes(self) -> None:
        from exchange.receipt.pdf_check import read_pdf

        data = _make_pdf(["Status: Success", "Summa 35 000,00 RUB", "+7 900 123-45-67",
                          "01.12.2026 12:21:03"])
        info = read_pdf(data)
        self.assertTrue(info.ok)
        self.assertIn("35 000,00 RUB", info.text)
        self.assertEqual(info.producer, "iText 7")
        self.assertFalse(read_pdf(b"not a pdf").ok)
        self.assertFalse(read_pdf(b"%PDF-1.4 broken").ok)


class LocalReceiptCheckerTests(unittest.IsolatedAsyncioTestCase):
    """RECEIPT_PROVIDER=local целиком: заявка → проверка → статус, повторы чеков."""

    async def asyncSetUp(self) -> None:
        from exchange.receipt.pdf_check import LocalReceiptChecker

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db, settings=_settings(database_path=db_path, receipt_provider="local"),
            receipt_checker=LocalReceiptChecker(),
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def _order(self, client: int, amount: float = 35000):
        order = await self.orders.create_order(
            client_tg_id=client, client_username="c", amount_rub=amount, usdt_address="",
        )
        return await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7 900 123-45-67")
        )

    async def _submit(self, order, data: bytes):
        return await self.orders.submit_receipt(
            order, file_id="f", file_unique_id="u", file_bytes=data,
            filename="r.pdf", mime_type="application/pdf",
        )

    async def test_checks_and_duplicates(self) -> None:
        from exchange.models import utcnow

        stamp = utcnow().astimezone(__import__("zoneinfo").ZoneInfo("Europe/Moscow"))
        pdf = _make_pdf([
            "Status: Success", "Summa 35 000,00 RUB", "Telefon +7 900 123-45-67",
            stamp.strftime("%d.%m.%Y %H:%M:%S"), "Nomer operacii A5335094419391040000060011560401",
        ])
        first = await self._order(10)
        order, result = await self._submit(first, pdf)
        self.assertEqual(result.status, "passed", result.message)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)

        # Тот же чек — в другой заявке другого клиента
        second = await self._order(11)
        order, result = await self._submit(second, pdf)
        self.assertEqual(result.status, "failed")
        self.assertEqual(order.status, OrderStatus.RECEIPT_REJECTED)
        self.assertIn(first.public_id, result.message)
        self.assertEqual(order.extra["receipt_client_reason"],
                         "этот чек уже использовался в другой заявке")

        from exchange.client_card import client_card

        card = client_card(order)
        self.assertIn("Этот чек уже использовался", card)
        self.assertNotIn(first.public_id, card)  # клиенту — без подробностей

        # Не та сумма
        third = await self._order(12, amount=50000)
        other = _make_pdf(["Status: Success", "Summa 35 000,00 RUB", "+7 900 123-45-67",
                           stamp.strftime("%d.%m.%Y %H:%M:%S")])
        order, result = await self._submit(third, other)
        self.assertEqual(order.status, OrderStatus.RECEIPT_REJECTED)
        self.assertIn("сумма ❌", order.receipt_check_message)

    async def test_heavy_pdf_goes_to_manual_review(self) -> None:
        import time
        from unittest import mock

        from exchange.receipt import pdf_check

        order = await self._order(20)
        pdf = _make_pdf(["Status: Success"])
        # Слишком большой файл — не разбираем, к саппорту вручную
        with mock.patch.object(pdf_check, "MAX_RECEIPT_BYTES", 10):
            order2, result = await self._submit(order, pdf)
        self.assertEqual(result.status, "review")
        self.assertIn("слишком большой", result.message)
        self.assertEqual(order2.status, OrderStatus.AWAITING_SUPPORT_REVIEW)

        # Разбор завис — бот не ждёт дольше таймаута, чек к саппорту вручную
        def slow(_data):
            time.sleep(1)

        checker = pdf_check.LocalReceiptChecker()
        with mock.patch.object(pdf_check, "PDF_PARSE_TIMEOUT_SEC", 0.1), \
                mock.patch.object(pdf_check, "read_pdf", slow):
            started = time.monotonic()
            result = await checker.check(
                file_bytes=pdf, filename="r.pdf", mime_type="application/pdf",
                expected_amount=35000, user_id="20", order_public_id="EX-X", order=order,
            )
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertEqual(result.status, "review")
        self.assertIn("не удалось прочитать", result.message)

    async def test_external_service_combined(self) -> None:
        from exchange.receipt.base import ReceiptCheckResult
        from exchange.receipt.pdf_check import LocalReceiptChecker

        class External:
            def __init__(self, **kw):
                self.kw = kw

            async def check(self, **_):
                return ReceiptCheckResult(provider="http", **self.kw)

        pdf = _make_pdf(["Status: Success", "Summa 35 000,00 RUB", "+7 900 123-45-67"])
        order = await self._order(10)
        for kw, expected in [
            (dict(ok=True, message="valid"), "сервис ✅"),
            (dict(ok=False, message="подделка"), "сервис ❌"),
            (dict(ok=False, message="timeout", error=True), "сервис ⚠️"),
        ]:
            checker = LocalReceiptChecker(external=External(**kw))
            result = await checker.check(
                file_bytes=pdf, filename="r.pdf", mime_type="application/pdf",
                expected_amount=35000, user_id="10", order_public_id=order.public_id, order=order,
            )
            self.assertIn(expected, result.message)
            self.assertEqual(result.ok, expected != "сервис ❌")

def _fraudex_payload(status="good", *, amount=35000.0, phone="79001234567", card=None,
                     ts=None, tags=(), transfer=True, op="A61571202423310O0G10020011770901"):
    """Ответ FraudEx как в документации (PDF Check API, 19.09.2026)."""
    return {
        "ok": True, "status": status, "check_id": "abc123",
        "charged_usdt": 0.5, "balance_usdt": 12.4,
        "result": {
            "verdict": {
                "passed": status in {"good", "warning"},
                "summary": "…", "failed_count": len(tags),
                "tags": [{"code": c, "label": l} for c, l in tags],
            },
            "document": {"bank_code": "tbank", "bank": "Т-Банк", "type": "Общая",
                         "payment_method": "СБП", "platform": "original"},
            "payment": {
                "date": ts, "amount": amount, "commission": 0.0,
                "recipient_phone": phone, "recipient_card": card,
                "recipient_bank": "Сбербанк", "recipient_bank_code": "sber",
                "recipient_person_name": "Иван И.", "sender_person_name": "Петр П.",
                "operation_number": op, "transfer_status": transfer,
            },
        },
    }


class FraudexInterpretTests(unittest.TestCase):
    """Ответы FraudEx → вердикт. ok=true — только «запрос обработан», итог по status."""

    def test_statuses(self) -> None:
        from exchange.receipt.fraudex import interpret

        expect = {"good": ("passed", True), "warning": ("review", True), "bad": ("failed", False),
                  "skam": ("failed", False), "unknown": ("review", True), "error": ("review", True)}
        for status, (verdict, ok) in expect.items():
            r = interpret(200, _fraudex_payload(status, tags=[("known_fake", "Совпадение с известной подделкой")]))
            self.assertEqual((r.status, r.ok), (verdict, ok), status)
        r = interpret(200, _fraudex_payload("skam", tags=[("known_fake", "Совпадение с известной подделкой")]))
        self.assertIn("Совпадение с известной подделкой", r.message)
        self.assertEqual(r.client_message, "чек не прошёл проверку подлинности")
        self.assertEqual(r.raw["check_id"], "abc123")
        self.assertEqual(r.raw["tags"], ["known_fake"])
        facts = r.raw["facts"]
        self.assertEqual((facts["amount"], facts["phone"], facts["bank"]), (35000.0, "9001234567", "Т-Банк"))

    def test_api_errors_are_not_fakes(self) -> None:
        from exchange.receipt.fraudex import interpret

        r = interpret(402, {"ok": False, "reason": "insufficient_balance", "balance_usdt": 0.2})
        self.assertTrue(r.error)
        self.assertEqual(r.status, "review")  # не «подделка» — к саппорту вручную
        self.assertIn("пополните", r.raw["alert"])
        r = interpret(403, {"detail": "invalid api key"})
        self.assertIn("RECEIPT_API_KEY", r.raw["alert"])
        r = interpret(504, {"ok": False, "reason": "PDF check API timeout"})
        self.assertTrue(r.error)
        self.assertIsNone(r.raw["alert"])  # таймаут — разовый, без алерта


class FraudexCombinedTests(unittest.IsolatedAsyncioTestCase):
    """Своя проверка + FraudEx: данные платежа из FraudEx сверяются с заявкой."""

    async def asyncSetUp(self) -> None:
        from aiohttp import web

        self.requests = []
        self.reply = (200, _fraudex_payload())

        async def handler(request):
            form = await request.post()
            file = form.get("file")
            self.requests.append({
                "key": request.headers.get("X-API-KEY"),
                "filename": getattr(file, "filename", None),
                "type": getattr(file, "content_type", None),
                "size": len(file.file.read()) if file is not None else 0,
            })
            status, body = self.reply
            return web.json_response(body, status=status)

        app = web.Application()
        app.router.add_post("/v1/pdf/check", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/v1/pdf/check"

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        settings = _settings(
            database_path=db_path, receipt_provider="local",
            receipt_api_url=self.url.replace("127.0.0.1", "127.0.0.1"),  # адрес-заглушка
            receipt_api_key="test-key",
        )
        from exchange.receipt.fraudex import FraudexReceiptChecker
        from exchange.receipt.pdf_check import LocalReceiptChecker

        self.alerts = []

        async def on_alert(text):
            self.alerts.append(text)

        self.checker = LocalReceiptChecker(
            external=FraudexReceiptChecker(api_key="test-key", api_url=self.url, on_alert=on_alert)
        )
        self.orders = OrderService(db=self.db, settings=settings, receipt_checker=self.checker)
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=35000, usdt_address="",
        )
        self.order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7 900 123-45-67")
        )
        self.ts = int(self.order.requisites_at.timestamp()) + 120  # оплатил через 2 минуты
        # Текст PDF без нужных данных — их даёт FraudEx
        self.pdf = _make_pdf(["Kvitanciya", "Spasibo"])

    async def asyncTearDown(self) -> None:
        await self.runner.cleanup()
        await self.db.close()
        self.tmp.cleanup()

    async def _submit(self):
        return await self.orders.submit_receipt(
            self.order, file_id="f", file_unique_id="u", file_bytes=self.pdf,
            filename="чек.pdf", mime_type="application/pdf",
        )

    async def test_good_receipt_with_fraudex_facts(self) -> None:
        self.reply = (200, _fraudex_payload("good", ts=self.ts))
        order, result = await self._submit()
        self.assertEqual(result.status, "passed", result.message)
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertIn("FraudEx ✅ good", order.receipt_check_message)
        self.assertIn("получатель ✅", order.receipt_check_message)
        req = self.requests[-1]
        self.assertEqual(req["key"], "test-key")
        self.assertEqual(req["type"], "application/pdf")
        self.assertEqual(req["size"], len(self.pdf))
        self.assertIn('"check_id": "abc123"', order.receipt_check_raw)

    async def test_genuine_pdf_but_wrong_order(self) -> None:
        # FraudEx: настоящий чек — но другая сумма и другой получатель
        self.reply = (200, _fraudex_payload("good", ts=self.ts, amount=3000.0, phone="79110000000"))
        order, result = await self._submit()
        self.assertEqual(order.status, OrderStatus.RECEIPT_REJECTED)
        self.assertIn("сумма ❌", result.message)
        self.assertIn("получатель ❌", result.message)

    async def test_skam_rejected(self) -> None:
        self.reply = (200, _fraudex_payload("skam", ts=self.ts,
                                            tags=[("text_changed", "Подмена текста")]))
        order, result = await self._submit()
        self.assertEqual(order.status, OrderStatus.RECEIPT_REJECTED)
        self.assertIn("Подмена текста", result.message)
        self.assertEqual(order.extra["receipt_client_reason"], "чек не прошёл проверку подлинности")

    async def test_old_receipt_and_processing(self) -> None:
        self.reply = (200, _fraudex_payload("good", ts=self.ts - 3 * 86400))
        order, result = await self._submit()
        self.assertIn("время ❌", result.message)

        order2 = await self.orders.create_order(
            client_tg_id=11, client_username="d", amount_rub=35000, usdt_address="",
        )
        self.order = await self.orders.assign_requisites(
            order2, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7 900 123-45-67")
        )
        self.pdf = _make_pdf(["Kvitanciya", "2"])
        self.reply = (200, _fraudex_payload("good", ts=self.ts, transfer=False,
                                            op="B11111111111111111111111111111111"))
        order, result = await self._submit()
        self.assertEqual(result.status, "review")
        self.assertIn("в обработке", result.message)

    async def test_balance_over_goes_to_manual_review_with_alert(self) -> None:
        self.reply = (402, {"ok": False, "reason": "insufficient_balance"})
        order, result = await self._submit()
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)
        self.assertEqual(result.status, "review")
        self.assertIn("FraudEx ⚠️", result.message)
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("пополните", self.alerts[0])
        # Повтор той же ошибки — без второго алерта (раз в час)
        await self.checker.external.check(
            file_bytes=self.pdf, filename="r.pdf", mime_type=None, expected_amount=1,
            user_id="1", order_public_id="x",
        )
        self.assertEqual(len(self.alerts), 1)

    async def test_factory_picks_fraudex(self) -> None:
        from exchange.receipt import build_receipt_checker
        from exchange.receipt.fraudex import FRAUDEX_URL, FraudexReceiptChecker

        checker = build_receipt_checker(_settings(receipt_provider="local", receipt_api_key="k"))
        self.assertIsInstance(checker.external, FraudexReceiptChecker)
        self.assertEqual(checker.external.api_url, FRAUDEX_URL)
        checker = build_receipt_checker(_settings(receipt_provider="local"))
        self.assertIsNone(checker.external)

class TronAddressTests(unittest.IsolatedAsyncioTestCase):
    """Адрес USDT TRC-20: контрольная сумма ловит опечатки, понятные подсказки."""

    GOOD = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"  # контракт USDT в Tron — заведомо верный

    def test_validation(self) -> None:
        from exchange.tron import check_trc20_address

        self.assertEqual(check_trc20_address(self.GOOD), (self.GOOD, None))
        # Пробелы / перенос строки / префикс tron: — убираем
        self.assertEqual(check_trc20_address(f" tron:{self.GOOD[:10]} {self.GOOD[10:]}\n")[1], None)
        cases = {
            self.GOOD[:-1] + "u": "опечатка",            # один символ изменён
            self.GOOD[:-3]: "скопирован не полностью",   # обрезан
            "0x" + "a" * 40: "ERC-20",                   # другая сеть
            "B" + self.GOOD[1:]: "начинается с буквы",
            self.GOOD[:-1] + "0": "недопустимые символы",
            self.GOOD[:-1] + "<": "недопустимые символы",
        }
        for address, expected in cases.items():
            error = check_trc20_address(address)[1]
            self.assertIsNotNone(error, address)
            self.assertIn(expected, error, address)
        self.assertNotIn("<b><", check_trc20_address(self.GOOD[:-1] + "<")[1])  # экранировано

    async def test_order_and_wallet_reject_typos(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        db = Database(Path(tmp.name) / "t.db")
        await db.connect()
        try:
            orders = OrderService(db=db, settings=_settings(), receipt_checker=MockReceiptChecker())
            with self.assertRaises(OrderError) as err:
                await orders.create_order(
                    client_tg_id=1, client_username=None, amount_rub=10000,
                    usdt_address=self.GOOD[:-1] + "u",
                )
            self.assertIn("опечатка", str(err.exception))
            order = await orders.create_order(
                client_tg_id=1, client_username=None, amount_rub=10000, usdt_address="",
            )
            with self.assertRaises(OrderError):
                await orders.set_usdt_address(order, usdt_address=self.GOOD[:20])
            order = await orders.set_usdt_address(order, usdt_address=f" {self.GOOD} ")
            self.assertEqual(order.usdt_address, self.GOOD)
        finally:
            await db.close()
            tmp.cleanup()

class PremiumEmojiTests(unittest.IsolatedAsyncioTestCase):
    """Премиум-эмодзи: подставляются сами; если Telegram их не даёт — обычные."""

    def test_premiumize(self) -> None:
        from exchange.premium_emoji import PREMIUM, premiumize, strip_premium_emoji

        wave = f'<tg-emoji emoji-id="{PREMIUM["👋"]}">👋</tg-emoji>'
        self.assertEqual(premiumize("👋 <b>Обмен</b>"), f"{wave} <b>Обмен</b>")
        # ⚠ с вариационным селектором и без — один эмодзи
        self.assertIn(PREMIUM["⚠️"], premiumize("⚠️ раз ⚠ два"))
        self.assertEqual(premiumize("⚠️ раз ⚠ два").count("<tg-emoji"), 2)
        # Не трогаем code, атрибуты тегов и уже размеченные
        self.assertEqual(premiumize("<code>⏳</code>"), "<code>⏳</code>")
        self.assertEqual(premiumize(wave), wave)
        self.assertEqual(premiumize("✅ нет в списке"), "✅ нет в списке")
        self.assertEqual(strip_premium_emoji(premiumize("⏳ 5 мин 🔥")), "⏳ 5 мин 🔥")

    async def test_send_and_fallback(self) -> None:
        from datetime import datetime, timezone

        from aiogram import Bot
        from aiogram.client.session.base import BaseSession
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.types import Chat, Message

        from exchange.premium_emoji import PREMIUM, setup_premium_emoji

        sent = []
        allow = {"premium": False}

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                if "<tg-emoji" in method.text and not allow["premium"]:
                    raise TelegramBadRequest(method=method, message="Bad Request: can't use custom emoji")
                if method.text == "boom":
                    raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
                sent.append(method.text)
                return Message(message_id=1, date=datetime.now(timezone.utc),
                               chat=Chat(id=method.chat_id, type="private"), text=method.text)

            async def stream_content(self, *a, **kw):
                yield b""

            async def close(self):
                pass

        # Бот без премиум-эмодзи: сообщение всё равно уходит, с обычными
        bot = Bot("123:abc", session=FakeSession())
        setup_premium_emoji(bot)
        await bot.send_message(1, "👋 <b>Обмен</b>", parse_mode="HTML")
        self.assertEqual(sent, ["👋 <b>Обмен</b>"])
        await bot.send_message(1, "⏳ ещё", parse_mode="HTML")
        self.assertEqual(sent[-1], "⏳ ещё")
        with self.assertRaises(TelegramBadRequest):  # чужие ошибки не глотаются
            await bot.send_message(1, "boom")

        # Бот с премиум-эмодзи: подставляются сами; без HTML — не трогаем
        sent.clear()
        allow["premium"] = True
        bot2 = Bot("123:abc", session=FakeSession())
        setup_premium_emoji(bot2)
        await bot2.send_message(1, "🎉 <b>Обмен завершён</b>", parse_mode="HTML")
        self.assertIn(f'emoji-id="{PREMIUM["🎉"]}"', sent[-1])
        await bot2.send_message(1, "🎉 просто текст")
        self.assertEqual(sent[-1], "🎉 просто текст")


class TeamTests(unittest.IsolatedAsyncioTestCase):
    """/team: главный админ добавляет и убирает админов и саппортов прямо в боте."""

    OWNER = 5
    GROUP = -100500
    OWNER_CHAT = -200

    async def asyncSetUp(self) -> None:
        from datetime import datetime, timezone

        from aiogram import Bot, Dispatcher
        from aiogram.client.session.base import BaseSession
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.fsm.strategy import FSMStrategy
        from aiogram.methods import CreateChatInviteLink, GetChat, GetMe, SendMessage
        from aiogram.types import Chat, ChatInviteLink, Message, User

        from exchange.context import AppContext, ContextMiddleware
        from exchange.handlers import setup_routers
        from exchange.notify import Notifier
        from exchange.rates import RateService
        from exchange.staff_panel import StaffPanel
        from exchange.team import TEAM

        TEAM.clear()
        calls = self.calls = []

        class FakeSession(BaseSession):
            async def make_request(self, bot, method, timeout=None):
                calls.append(method)
                now = datetime.now(timezone.utc)
                if isinstance(method, SendMessage):
                    return Message(message_id=len(calls), date=now,
                                   chat=Chat(id=method.chat_id, type="private"), text=method.text)
                if isinstance(method, CreateChatInviteLink):
                    return ChatInviteLink(invite_link="https://t.me/+abc", creator=User(
                        id=999, is_bot=True, first_name="bot"), creates_join_request=False,
                        is_primary=False, is_revoked=False)
                if isinstance(method, GetChat):
                    raise TelegramBadRequest(method=method, message="chat not found")
                if isinstance(method, GetMe):
                    return User(id=999, is_bot=True, first_name="bot", username="testbot")
                return True

            async def stream_content(self, *a, **kw):
                yield b""

            async def close(self):
                pass

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(
            database_path=db_path, owner_ids=frozenset({self.OWNER}),
            staff_chat_id=self.GROUP, owner_chat_id=self.OWNER_CHAT,
        )
        self.db = Database(db_path)
        await self.db.connect()
        self.bot = Bot("123:abc", session=FakeSession())
        panel = StaffPanel(self.bot, self.settings, self.db)
        orders = OrderService(db=self.db, settings=self.settings, receipt_checker=MockReceiptChecker())
        ctx = AppContext(settings=self.settings, db=self.db, orders=orders,
                         rates=RateService(self.settings), panel=panel,
                         notify=Notifier(self.bot, self.settings))
        self.dp = Dispatcher(storage=MemoryStorage(), fsm_strategy=FSMStrategy.USER_IN_TOPIC)
        self.dp.update.middleware(ContextMiddleware(ctx))
        setup_routers(self.dp)
        self.upd = 0

    async def asyncTearDown(self) -> None:
        from exchange.team import TEAM

        TEAM.clear()
        for router in list(self.dp.sub_routers):
            router._parent_router = None
        self.dp.sub_routers.clear()
        await self.db.close()
        self.tmp.cleanup()

    async def _feed(self, user_id: int, *, data: str | None = None, text: str | None = None):
        from datetime import datetime, timezone

        from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User

        self.upd += 1
        user = User(id=user_id, is_bot=False, first_name=f"U{user_id}", username=f"u{user_id}")
        chat = Chat(id=user_id, type="private")
        now = datetime.now(timezone.utc)
        if data is not None:
            m = Message(message_id=500 + self.upd, date=now, chat=chat, text="x")
            update = Update(update_id=self.upd, callback_query=CallbackQuery(
                id=str(self.upd), from_user=user, chat_instance="x", message=m, data=data))
        else:
            ents = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))] \
                if text.startswith("/") else None
            update = Update(update_id=self.upd, message=Message(
                message_id=600 + self.upd, date=now, chat=chat, from_user=user,
                text=text, entities=ents))
        await self.dp.feed_update(self.bot, update)

    def _sent(self, chat_id=None):
        from aiogram.methods import SendMessage

        return [m for m in self.calls if isinstance(m, SendMessage)
                and (chat_id is None or m.chat_id == chat_id)]

    async def test_owner_adds_and_removes_support(self) -> None:
        from aiogram.methods import BanChatMember, CreateChatInviteLink
        from exchange.team import TEAM

        # Не главный админ — /team молчит
        await self._feed(1, text="/team")
        self.assertEqual(self._sent(1), [])

        await self._feed(self.OWNER, text="/team")
        self.assertIn("Команда", self._sent(self.OWNER)[-1].text)

        # ➕ Саппорт → ID числом
        await self._feed(self.OWNER, data="team:add:support")
        self.assertIn("Новый саппорт", self._sent(self.OWNER)[-1].text)
        self.assertFalse(self.settings.is_support(777))
        await self._feed(self.OWNER, text="777")
        self.assertTrue(self.settings.is_support(777))
        self.assertFalse(self.settings.is_admin(777))
        self.assertEqual([m.role for m in await self.db.list_team()], ["support"])
        self.assertTrue(any(isinstance(m, CreateChatInviteLink) and m.member_limit == 1
                            for m in self.calls))
        self.assertIn("Вас добавили в команду", self._sent(777)[-1].text)
        self.assertIn("https://t.me/+abc", self._sent(777)[-1].text)
        self.assertIn("добавил в команду", self._sent(self.OWNER_CHAT)[-1].text)
        self.assertIn(777, self.settings.all_staff_ids())

        # ✖️ Убрать → подтверждение → роль снята, удалён из рабочей группы
        await self._feed(self.OWNER, data="team:rm:777")
        await self._feed(self.OWNER, data="team:rmok:777")
        self.assertFalse(self.settings.is_support(777))
        self.assertIsNone(TEAM.get(777))
        self.assertEqual(await self.db.list_team(), [])
        self.assertTrue(any(isinstance(m, BanChatMember) and m.chat_id == self.GROUP
                            and m.user_id == 777 for m in self.calls))
        self.assertIn("убрал из команды", self._sent(self.OWNER_CHAT)[-1].text)

    async def test_admin_role_stats_and_myid(self) -> None:
        await self._feed(self.OWNER, data="team:add:admin")
        await self._feed(self.OWNER, text="888")
        self.assertTrue(self.settings.is_admin(888))
        self.assertIn(888, self.settings.all_admin_ids())

        # /stats — только админы: саппорт (2) не видит, админ из бота (888) видит
        await self._feed(2, text="/stats")
        self.assertEqual(self._sent(2), [])
        await self._feed(888, text="/stats")
        self.assertTrue(self._sent(888))

        # Главного админа и сотрудников из .env через бота не меняют
        await self._feed(self.OWNER, data="team:add:support")
        await self._feed(self.OWNER, text="2")
        self.assertIn("настройках сервера", self._sent(self.OWNER)[-1].text)

        await self._feed(42, text="/myid")
        self.assertIn("<code>42</code>", self._sent(42)[-1].text)

class AccountingTests(unittest.IsolatedAsyncioTestCase):
    """Бухгалтерия: деньги по заявке, итоги периода, ночная сводка, комиссия сети."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db, settings=self.settings, receipt_checker=MockReceiptChecker()
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def _order(self, **kw):
        from datetime import datetime, timezone

        from exchange.models import Order

        now = datetime.now(timezone.utc)
        base = dict(
            id=1, public_id="EX-ACC001", client_tg_id=10, client_username="c",
            amount_rub=35000.0, amount_usdt=399.63, rate=87.58, usdt_address="",
            status=OrderStatus.COMPLETED, created_at=now, updated_at=now,
            extra={"cryptocards": 87.16, "effective_cost": 87.16 / 1.02, "network_fee_usdt": 1.0},
        )
        base.update(kw)
        return Order(**base)

    def test_order_money(self) -> None:
        from exchange.accounting import order_money

        m = order_money(self._order(), teamlead_percent=10)
        self.assertTrue(m.known)
        # CC начислил 35000 / (87.16 / 1.02) ≈ 409.59 USDT
        self.assertAlmostEqual(m.usdt_from_cc, 409.59, places=2)
        # Доход площадки = 2% сверху от 35000 / 87.16 ≈ 8.03 USDT
        self.assertAlmostEqual(m.platform_income, 8.03, places=2)
        # Прибыль до тимлида: начислено − ушло клиенту и сети (399.63) ≈ 9.96
        self.assertAlmostEqual(m.profit_before_teamlead, 9.96, places=2)
        self.assertAlmostEqual(m.markup, 9.96 - 8.03, places=1)
        # Тимлиду 10% от дохода площадки, не от всей прибыли
        self.assertAlmostEqual(m.teamlead, 0.80, places=2)
        self.assertAlmostEqual(m.net_profit, 9.16, places=2)
        # Без курса CC — прибыль не считаем
        self.assertFalse(order_money(self._order(extra={}), teamlead_percent=10).known)

    def test_network_fee_paid_by_client(self) -> None:
        o = self._order()
        self.assertEqual(o.payout_usdt, 398.63)
        self.assertEqual(o.payout_exact, "398.63")
        # Старые заявки (до комиссии) — без изменений
        self.assertEqual(self._order(extra={}).payout_usdt, 399.63)

    def test_report_text(self) -> None:
        from exchange.accounting import build_report, format_report

        rep = build_report(
            "Итоги", [self._order(), self._order(id=2, extra={})], 1, 10,
            owners={1: (2, "@olya"), 2: (2, "@olya")},
        )
        self.assertEqual((rep.completed, rep.cancelled, rep.unknown), (2, 1, 1))
        self.assertAlmostEqual(rep.sent_usdt, 398.63 + 399.63, places=2)
        text = format_report(rep, 10)
        self.assertIn("Чистая прибыль: 9.16 USDT", text)
        self.assertIn("Тимлиду 10%", text)
        self.assertIn("без курса CC", text)
        self.assertIn("@olya — 2 · 70", text)

    async def test_new_order_has_fee_and_daily_report_once(self) -> None:
        from datetime import datetime, timedelta, timezone

        from exchange.accounting import daily_reports_tick

        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        self.assertEqual(order.network_fee, 1.0)
        self.assertAlmostEqual(order.payout_usdt, order.amount_usdt - 1, places=4)

        # Заявка выплачена вчера в 15:00 МСК
        now = datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc)  # 09:00 МСК
        paid = now - timedelta(hours=18)
        await self.db.update_fields(
            order.id, status=OrderStatus.COMPLETED, payout_at=paid.isoformat(),
            extra={**order.extra, "cryptocards": 87.16, "effective_cost": 87.16 / 1.02},
        )
        sent = []

        async def send(text):
            sent.append(text)

        # 00:02 — ещё рано
        early = datetime(2026, 12, 1, 21, 2, tzinfo=timezone.utc)
        self.assertEqual(await daily_reports_tick(self.db, self.settings, send, early), [])
        await daily_reports_tick(self.db, self.settings, send, now)
        self.assertEqual(len(sent), 1)
        self.assertIn("Итоги за 01.12", sent[0])
        self.assertIn("Заявок: <b>1</b> завершено", sent[0])
        # Повторно в тот же день — не шлём (и после перезапуска бота тоже — отметка в БД)
        await daily_reports_tick(self.db, self.settings, send, now + timedelta(hours=1))
        self.assertEqual(len(sent), 1)
        # 1-е число — сводка за вчера и за прошлый месяц
        first = datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc)
        await daily_reports_tick(self.db, self.settings, send, first)
        self.assertEqual(len(sent), 3)
        self.assertIn("декабрь 2026", sent[-1])

class CcTransfersTests(unittest.IsolatedAsyncioTestCase):
    """История заявок CC: фактический доход, поиск заявки, два аккаунта."""

    # Формат ответа кабинета (POST /api/transfers/history, 02.12.2026)
    PAGE = {
        "hasNext": False,
        "history": [
            {"amount": 35000, "amount_in_cur": 404.15, "bank": None, "bank_id": 0, "bank_name": None,
             "fee": 5.119, "id": 21499196, "label": None, "paid_at": "2026-12-02T07:05:00.000Z",
             "system_id": 57, "wallet": "*4567"},
            {"amount": 70000, "amount_in_cur": 805.547, "bank": None, "bank_id": 0, "bank_name": None,
             "fee": 9.805, "id": 21498084, "label": None, "paid_at": "2026-12-01T20:16:34.000Z",
             "system_id": 57, "wallet": "*9991"},
        ],
    }

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.settings = _settings(database_path=db_path)
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(db=self.db, settings=self.settings, receipt_checker=MockReceiptChecker())

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def test_parse_history(self) -> None:
        from exchange.cc_transfers import history_url, parse_history
        from exchange.rates.cryptocards import CcFetchError

        items, has_next = parse_history(self.PAGE, account="2")
        self.assertFalse(has_next)
        t = items[0]
        self.assertEqual((t.id, t.amount, t.usd, t.income, t.account), (21499196, 35000, 404.15, 5.119, "2"))
        self.assertAlmostEqual(t.percent, 1.27, places=2)
        self.assertEqual(t.paid_at.hour, 7)
        self.assertEqual(history_url("https://cryptocards.ws/api/account"),
                         "https://cryptocards.ws/api/transfers/history")
        with self.assertRaises(CcFetchError):
            parse_history({"error": "x"})

    async def _paid_order(self, amount=35000, detail="+7 900 123-45-67", minutes_ago=30, client=10):
        from datetime import datetime, timedelta, timezone

        order = await self.orders.create_order(
            client_tg_id=client, client_username="c", amount_rub=amount, usdt_address="",
        )
        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Т-Банк", detail=detail)
        )
        issued = datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc) - timedelta(minutes=minutes_ago - 30)
        return await self.db.update_fields(
            order.id, status=OrderStatus.AWAITING_SUPPORT_REVIEW, requisites_at=issued.isoformat(),
        )

    async def test_linker_finds_order_in_second_account(self) -> None:
        from datetime import datetime, timezone

        from exchange.accounting import order_money
        from exchange.cc_transfers import CcLinker, parse_history

        order = await self._paid_order()
        calls = []

        class Tracker:
            api_url = "https://cryptocards.ws/api/account"

            def account_credentials(self):
                return [("1", "t1", "u1", "bot"), ("2", "t2", "u2", "bot")]

        page = self.PAGE

        async def fetcher(*, url, token, ukey, page: int, account, **kw):
            calls.append((account, page))
            if account == "1":
                return [], False  # в первом аккаунте этой заявки нет
            return parse_history(page_data, account)

        page_data = page
        linker = CcLinker(Tracker(), fetcher=fetcher)
        now = datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc)
        linked = await linker.run(self.db, now)
        self.assertEqual(len(linked), 1)
        self.assertIn(("1", 1), calls)  # смотрели оба аккаунта
        order = await self.db.get_order_by_id(order.id)
        self.assertEqual(order.extra["cc_order_id"], 21499196)
        self.assertEqual(order.extra["cc_account"], "2")
        self.assertEqual(order.extra["cc_percent"], 1.27)
        # Бухгалтерия — по факту CC (1.27%), а не по 2%
        m = order_money(order, 10)
        self.assertTrue(m.actual)
        self.assertAlmostEqual(m.platform_income, 5.119, places=3)
        self.assertAlmostEqual(m.teamlead, 0.5119, places=4)
        # Повторно не связываем, и не чаще раза в 5 минут
        self.assertEqual(await linker.run(self.db, now), [])
        self.assertEqual(await self.db.linked_cc_ids(), {21499196})

    async def test_history_only_from_work_account(self) -> None:
        from datetime import datetime, timezone

        from exchange.cc_transfers import CcLinker, parse_history

        await self._paid_order()
        calls = []

        class Tracker:
            api_url = "https://cryptocards.ws/api/account"

            def account_credentials(self):
                return [("1", "t1", "u1", "bot"), ("2", "t2", "u2", "bot")]

        page = self.PAGE

        async def fetcher(*, account, page: int, **kw):
            calls.append(account)
            return parse_history(page_data, account)

        page_data = page
        # CC_HISTORY_ACCOUNTS=2: аккаунт 1 — только курс, его историю не трогаем
        linker = CcLinker(Tracker(), fetcher=fetcher, accounts=("2",))
        self.assertEqual([a[0] for a in linker.history_accounts()], ["2"])
        linked = await linker.run(self.db, datetime(2026, 12, 2, 7, 30, tzinfo=timezone.utc))
        self.assertEqual(len(linked), 1)
        self.assertNotIn("1", calls)
        self.assertEqual(set(calls), {"2"})

    async def test_no_match_on_other_card_or_old_transfer(self) -> None:
        from datetime import datetime, timezone

        from exchange.cc_transfers import candidates, parse_history

        items, _ = parse_history(self.PAGE)
        other_card = await self._paid_order(detail="+7 900 000-11-22")
        self.assertEqual(candidates(other_card, items, set()), [])
        right = await self._paid_order(amount=35000, client=11)
        self.assertEqual([t.id for t in candidates(right, items, set())], [21499196])
        self.assertEqual(candidates(right, items, {21499196}), [])  # уже связана с другой
        # Реквизиты выданы позже оплаты заявки CC на сутки — это не она
        late = await self.db.update_fields(
            right.id, requisites_at=datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc).isoformat()
        )
        self.assertEqual(candidates(late, items, set()), [])

    async def test_rate_from_second_account_when_first_fails(self) -> None:
        from datetime import datetime, timezone

        from exchange.rates.cryptocards import AUTH, CcFetchError, CcRateTracker, CcStore

        store = CcStore(Path(self.tmp.name) / "cc.json")
        now = datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc)
        store.save_credentials("token-one-aaaaaaaaaaaaaaaa", "u1", by=1, at=now, account="1")
        store.save_credentials("token-two-bbbbbbbbbbbbbbbb", "u2", by=1, at=now, account="2")

        async def fetcher(*, token, **kw):
            if token.startswith("token-one"):
                raise CcFetchError(AUTH, "токен не принят")
            return 87.16

        tracker = CcRateTracker(api_url="https://cryptocards.ws/api/account", store=store,
                                fetcher=fetcher, clock=lambda: now)
        status = await tracker.update()
        self.assertEqual(status.rate, 87.16)
        self.assertEqual(tracker.used_account, "2")
        self.assertIn("токен не принят", tracker.account_errors["1"])
        self.assertEqual(tracker.failures, 0)  # курс есть — тревоги нет
        text = tracker.status_text()
        self.assertIn("Аккаунт 1", text)
        self.assertIn("Аккаунт 2", text)
        self.assertNotIn("token-two-bbbbbbbbbbbbbbbb", text)  # токены замаскированы

        # Старый формат файла (один токен в корне) — это аккаунт 1
        legacy = CcStore(Path(self.tmp.name) / "legacy.json")
        legacy.data = {"token": "old-token", "ukey": "old-ukey"}
        self.assertEqual(legacy.token, "old-token")
        self.assertEqual(list(legacy.accounts()), ["1"])

class MarketRateTests(unittest.IsolatedAsyncioTestCase):
    """RATE_FORMULA=market: CC + наценка, не дешевле/не дороже рынка, ≥ 1% чистыми, пауза."""

    def _q(self, cc, rp, amount=20000, edge=1.4):
        from exchange.rates.pricing import compute_market_quote

        return compute_market_quote(
            amount_rub=amount, rapira=rp, cryptocards=cc, fallback_rate=90, edge_percent=edge,
        )

    def test_scenarios(self) -> None:
        from exchange.rates.pricing import net_profit_percent

        # Обычный день: CC + 0.63, скидки за сумму
        self.assertEqual(self._q(86.57, 86.32).suggested_rate, 87.20)
        self.assertEqual(self._q(86.57, 86.32, 35000).suggested_rate, 87.00)
        self.assertEqual(self._q(86.57, 86.32, 50000).suggested_rate, 86.90)
        # CC подрос — не дороже рынка (Rapira + 1.2), прибыль ≥ 1%
        q = self._q(87.30, 86.32)
        self.assertEqual((q.suggested_rate, q.paused), (87.52, False))
        self.assertGreaterEqual(net_profit_percent(q.suggested_rate, 87.30, 1.4, 10), 1.0)
        # CC резко вырос — пауза, временно минимальный курс, ориентиры для оператора
        q = self._q(88.50, 86.32)
        self.assertTrue(q.paused)
        self.assertEqual((q.ceiling, q.suggested_rate, q.floor), (87.52, 88.28, 88.28))
        self.assertIn("CC 88.50", q.pause_reason)
        extra = q.to_extra()
        self.assertTrue(extra["rate_pending"])
        self.assertEqual(extra["rate_floor"], 88.28)
        # CC упал — держим рынок (Rapira + 0.6), прибыль выше
        q = self._q(85.00, 86.32)
        self.assertEqual(q.suggested_rate, 86.92)
        self.assertGreater(net_profit_percent(86.92, 85.00, 1.4, 10), 3)
        # Нет курса CC — запасной Rapira + 1, без проверки прибыли
        q = self._q(None, 86.32)
        self.assertEqual((q.suggested_rate, q.paused, q.margin_ok), (87.32, False, None))
        # Чем меньше фактический доход CC, тем выше минимум
        self.assertGreater(self._q(86.57, 86.32, edge=1.1).floor, self._q(86.57, 86.32, edge=2).floor)

    async def test_order_during_pause(self) -> None:
        from exchange.keyboards import staff_order_kb
        from exchange.client_card import client_card
        from exchange.rates import RateService
        from exchange.rates.service import RateSnapshot
        from exchange.staff_card import staff_card
        from exchange.staff_panel import rate_pause_alert
        from exchange.models import utcnow

        tmp = tempfile.TemporaryDirectory()
        db = Database(Path(tmp.name) / "t.db")
        await db.connect()
        try:
            settings = _settings(database_path=Path(tmp.name) / "t.db", rate_mode="auto", rate_formula="market")
            rates = RateService(settings)
            rates.edge_percent = 1.4
            rates._snapshot = RateSnapshot(
                rapira=86.32, cryptocards=88.50, base=88.5, client=88.28, formula="market:pause",
                mode="auto", updated_at=utcnow(), paused=True,
            )
            orders = OrderService(db=db, settings=settings, receipt_checker=MockReceiptChecker(), rates=rates)
            order = await orders.create_order(
                client_tg_id=10, client_username="c", amount_rub=20000, usdt_address="",
            )
            self.assertTrue(order.extra["rate_pending"])
            # Клиент не видит временный курс; саппорт видит ориентиры и кнопку «Поставить курс»
            self.assertIn("уточняет оператор", client_card(order))
            self.assertNotIn("88.28", client_card(order))
            self.assertIn("ждёт оператора", staff_card(order))
            buttons = [b.callback_data for row in staff_order_kb(order).inline_keyboard for b in row]
            self.assertEqual(buttons[0], f"support:rate:{order.id}")
            self.assertNotIn(f"support:req:{order.id}", buttons)
            alert = rate_pause_alert(order)
            self.assertIn("до <b>87.52</b>", alert)
            self.assertIn("от <b>88.28</b>", alert)
            # Оператор ставит курс → пауза по заявке снята, можно выдавать реквизиты
            order = await orders.set_client_rate(order, rate=87.9, support_tg_id=2)
            self.assertNotIn("rate_pending", order.extra)
            self.assertFalse(order.extra["margin_ok"])  # ниже минимума 1% — карточка предупредит
            buttons = [b.callback_data for row in staff_order_kb(order).inline_keyboard for b in row]
            self.assertIn(f"support:req:{order.id}", buttons)
            self.assertIn("87.90", client_card(order))
        finally:
            await db.close()
            tmp.cleanup()

    async def test_pause_alerts_and_edge(self) -> None:
        from exchange.cc_transfers import CcLinker, parse_history
        from exchange.rates import RateService
        from exchange.rates.service import RateSnapshot
        from exchange.models import utcnow

        settings = _settings(rate_mode="auto", rate_formula="market")
        rates = RateService(settings)
        alerts = []

        async def on_alert(text):
            alerts.append(text)

        rates.on_alert = on_alert
        snap = RateSnapshot(rapira=86.32, cryptocards=88.5, base=88.5, client=88.28,
                            formula="market:pause", mode="auto", updated_at=utcnow(),
                            paused=True, pause_reason="CC 88.50 слишком высоко")
        await rates._pause_alert(False, snap)
        await rates._pause_alert(True, snap)  # всё ещё пауза — без повтора
        normal = RateSnapshot(rapira=86.32, cryptocards=86.57, base=86.57, client=87.2,
                              formula="market:cc+0.63", mode="auto", updated_at=utcnow())
        await rates._pause_alert(True, normal)
        self.assertEqual(len(alerts), 2)
        self.assertIn("на паузе", alerts[0])
        self.assertIn("снова считается", alerts[1])

        # Средний доход CC по истории — взвешенный по сумме
        page = {"hasNext": False, "history": [
            {"id": i, "amount": 35000, "amount_in_cur": 400.0, "fee": fee,
             "paid_at": "2026-12-02T07:00:00Z", "wallet": "*1"}
            for i, fee in enumerate([8.0, 4.0, 6.0, 6.0, 6.0])
        ]}

        class Tracker:
            api_url = "https://cryptocards.ws/api/account"

            def account_credentials(self):
                return [("1", "t", "u", "bot")]

        async def fetcher(**kw):
            return parse_history(page, kw.get("account", "1"))

        tmp = tempfile.TemporaryDirectory()
        try:
            from exchange.rates.cryptocards import CcStore

            rates.cc.store = CcStore(Path(tmp.name) / "cc.json")
            edge = await CcLinker(Tracker(), fetcher=fetcher, rates=rates).refresh_edge(force=True)
            self.assertAlmostEqual(edge, 1.5, places=3)  # 30 / 2000
            self.assertEqual(rates.cc_edge_used, 1.5)
            self.assertEqual(rates.cc.store.data["avg_edge_percent"], 1.5)
        finally:
            tmp.cleanup()

class ChangeAmountTests(unittest.IsolatedAsyncioTestCase):
    """Саппорт меняет сумму заявки: пересчёт курса (ступени скидки), USDT, дохода."""

    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db, settings=_settings(database_path=db_path), receipt_checker=MockReceiptChecker()
        )

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    async def test_recalculation(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        base_rate = order.rate  # до 30 000 — без скидки
        # Перешли ступень 30 000 → скидка 0.2 ₽
        order, before = await self.orders.change_amount(order, amount_rub=35000, support_tg_id=2)
        self.assertEqual(before["amount_rub"], 25000)
        self.assertEqual(order.amount_rub, 35000)
        self.assertAlmostEqual(order.rate, round(base_rate - 0.2, 2), places=2)
        self.assertAlmostEqual(order.amount_usdt, round(35000 / order.rate, 2), places=1)
        self.assertAlmostEqual(order.payout_usdt, order.amount_usdt - 1, places=4)  # комиссия сети
        self.assertEqual(order.extra["amount_discount_rub"], 0.2)
        # Обратно ниже 30 000 — курс возвращается
        order, _ = await self.orders.change_amount(order, amount_rub=20000, support_tg_id=2)
        self.assertAlmostEqual(order.rate, base_rate, places=2)
        self.assertEqual([c["to"] for c in order.extra["amount_changes"]], [35000, 20000])

    async def test_manual_rate_kept_and_limits(self) -> None:
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        order = await self.orders.set_client_rate(order, rate=88.0, support_tg_id=2)
        order, _ = await self.orders.change_amount(order, amount_rub=45000, support_tg_id=2)
        self.assertEqual(order.rate, 88.0)  # курс ставили вручную — не трогаем
        self.assertAlmostEqual(order.amount_usdt, round(45000 / 88.0, 2), places=1)
        with self.assertRaises(OrderError):
            await self.orders.change_amount(order, amount_rub=100, support_tg_id=2)  # ниже минимума
        with self.assertRaises(OrderError):
            await self.orders.change_amount(order, amount_rub=45000, support_tg_id=2)  # та же
        await self.db.update_fields(order.id, status=OrderStatus.AWAITING_PAYOUT)
        order = await self.db.get_order_by_id(order.id)
        with self.assertRaises(OrderError):
            await self.orders.change_amount(order, amount_rub=30000, support_tg_id=2)

class PaymentTimeoutTests(unittest.IsolatedAsyncioTestCase):
    """Время оплаты вышло: заявка не закрывается — саппорт продлевает или отменяет."""

    async def asyncSetUp(self) -> None:
        from datetime import timedelta

        self.tmp = tempfile.TemporaryDirectory()
        db_path = Path(self.tmp.name) / "t.db"
        self.db = Database(db_path)
        await self.db.connect()
        self.orders = OrderService(
            db=self.db, settings=_settings(database_path=db_path), receipt_checker=MockReceiptChecker()
        )
        order = await self.orders.create_order(
            client_tg_id=10, client_username="c", amount_rub=25000, usdt_address="",
        )
        order = await self.orders.assign_requisites(
            order, support_tg_id=2, requisites=Requisites(bank="Сбер", detail="+7900")
        )
        from exchange.models import iso, utcnow

        await self.db.update_fields(
            order.id, payment_deadline_at=iso(utcnow() - timedelta(minutes=1)),
            extra={**order.extra, "reminder_at": iso(utcnow())},
        )
        [self.order] = await self.orders.expire_overdue()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.tmp.cleanup()

    def _buttons(self, kb):
        return [b.callback_data for row in kb.inline_keyboard for b in row]

    async def test_timeout_is_not_closed(self) -> None:
        from exchange.client_card import client_card
        from exchange.keyboards import client_order_kb, staff_order_kb
        from exchange.staff_card import staff_card

        o = self.order
        self.assertEqual(o.status, OrderStatus.PAYMENT_TIMEOUT)
        self.assertIsNone(o.cancel_reason)
        # Сотрудник: «Продлить» и «Отменить — время вышло»
        buttons = self._buttons(staff_order_kb(o))
        self.assertEqual(buttons[:2], [f"support:reopen:{o.id}", f"support:expcancel:{o.id}"])
        self.assertIn("Продлить оплату (+30 мин)", staff_order_kb(o).inline_keyboard[0][0].text)
        self.assertIn("продлите или отмените", staff_card(o))
        # Клиент: может прислать чек, если оплатил; новую заявку пока не создать
        self.assertIn("Если вы уже оплатили", client_card(o))
        self.assertIn(f"client:upload:{o.id}", self._buttons(client_order_kb(o)))
        with self.assertRaises(OrderError):
            await self.orders.create_order(
                client_tg_id=10, client_username="c", amount_rub=5000, usdt_address="",
            )

    async def test_reopen_and_cancel(self) -> None:
        from datetime import timedelta

        from exchange.models import utcnow

        order = await self.orders.reopen_payment(self.order, support_tg_id=2)
        self.assertEqual(order.status, OrderStatus.AWAITING_PAYMENT)
        left = order.payment_deadline_at - utcnow()
        self.assertTrue(timedelta(minutes=29) < left <= timedelta(minutes=30))
        self.assertNotIn("reminder_at", order.extra)  # напоминания — заново
        self.assertEqual(order.extra["payment_reopened"], 1)
        # Снова вышло → отмена одной кнопкой
        await self.db.update_fields(order.id, status=OrderStatus.PAYMENT_TIMEOUT)
        order = await self.db.get_order_by_id(order.id)
        order = await self.orders.cancel(order, reason="Время на оплату истекло", by_tg_id=2)
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        with self.assertRaises(OrderError):
            await self.orders.reopen_payment(order, support_tg_id=2)

    async def test_late_receipt_and_stale(self) -> None:
        from datetime import timedelta

        from exchange.models import utcnow

        # Клиент оплатил с опозданием — чек принимается
        order, _ = await self.orders.submit_receipt(
            self.order, file_id="f", file_unique_id="u", file_bytes=b"ok",
            filename="чек.pdf", mime_type="application/pdf",
        )
        self.assertEqual(order.status, OrderStatus.AWAITING_SUPPORT_REVIEW)

        # Никто не решил за 8 ч — отменяется по таймеру
        other = await self.orders.create_order(
            client_tg_id=11, client_username="d", amount_rub=5000, usdt_address="",
        )
        await self.db.update_fields(other.id, status=OrderStatus.PAYMENT_TIMEOUT)
        cancelled, _ = await self.orders.handle_stale(now=utcnow() + timedelta(hours=9))
        self.assertIn(other.id, [o.id for o, _ in cancelled])

if __name__ == "__main__":
    unittest.main()
