from __future__ import annotations

from exchange.config import Settings
from exchange.receipt.base import ReceiptChecker
from exchange.receipt.fraudex import FRAUDEX_URL, FraudexReceiptChecker
from exchange.receipt.http_provider import HttpReceiptChecker
from exchange.receipt.mock import MockReceiptChecker
from exchange.receipt.pdf_check import LocalReceiptChecker


def _external(settings: Settings):
    """
    Внешний сервис: FraudEx, если задан RECEIPT_API_KEY и адрес пустой / адрес FraudEx;
    иной RECEIPT_API_URL — универсальный http-адаптер. Ничего не задано — None.
    """
    url = settings.receipt_api_url
    key = settings.receipt_api_key
    if key and (not url or "fraudex" in url.lower()):
        return FraudexReceiptChecker(
            api_key=key, api_url=url or FRAUDEX_URL, timeout_sec=settings.receipt_api_timeout_sec
        )
    if url:
        return HttpReceiptChecker(
            api_url=url, api_key=key, timeout_sec=settings.receipt_api_timeout_sec
        )
    return None


def build_receipt_checker(settings: Settings) -> ReceiptChecker:
    """
    RECEIPT_PROVIDER:
      local — своя проверка PDF (сумма, получатель, время, статус, правки, повторы);
              + FraudEx, если задан RECEIPT_API_KEY (данные платежа берутся из его ответа);
      fraudex — только FraudEx;  http — только универсальный внешний сервис;
      mock  — заглушка для разработки (принимает всё, кроме «fail» в имени файла).
    """
    provider = settings.receipt_provider
    if provider in {"mock", "dev", "test"}:
        return MockReceiptChecker()
    if provider in {"local", "pdf", "auto"}:
        return LocalReceiptChecker(external=_external(settings))
    if provider == "fraudex":
        return FraudexReceiptChecker(
            api_key=settings.receipt_api_key,
            api_url=settings.receipt_api_url or FRAUDEX_URL,
            timeout_sec=settings.receipt_api_timeout_sec,
        )
    if provider in {"http", "api"}:
        return HttpReceiptChecker(
            api_url=settings.receipt_api_url,
            api_key=settings.receipt_api_key,
            timeout_sec=settings.receipt_api_timeout_sec,
        )
    raise ValueError(f"Unknown RECEIPT_PROVIDER: {provider}")


def set_alert_handler(checker, handler) -> None:
    """Куда слать алерты сервиса проверки (кончился баланс FraudEx, неверный ключ…)."""
    for target in (checker, getattr(checker, "external", None)):
        if target is not None and hasattr(target, "on_alert"):
            target.on_alert = handler
