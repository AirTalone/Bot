"""
FraudEx Open API — проверка PDF-чека на подделку.

POST https://fraudex-api.fraudex-service.top/v1/pdf/check
  заголовок X-API-KEY, multipart поле file (PDF, до 25 МиБ).

ВАЖНО: ok=true в ответе значит «запрос обработан», а НЕ «чек настоящий».
Итог — по status: good (прошёл) / warning (прошёл с замечаниями) / bad (не прошёл) /
skam (признаки подделки) / unknown (банк/формат не определён) / error.
Платные: good, warning, bad, skam; unknown и error — бесплатно.

Кроме вердикта FraudEx возвращает распознанные данные платежа (сумма, получатель,
дата, номер операции, статус перевода) — LocalReceiptChecker сверяет их с заявкой
вместо своего разбора текста, когда они есть (raw["facts"]).
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Awaitable, Callable

import aiohttp

from exchange.receipt.base import FAILED, PASSED, REVIEW, ReceiptCheckResult

logger = logging.getLogger(__name__)

FRAUDEX_URL = "https://fraudex-api.fraudex-service.top/v1/pdf/check"

STATUS_VERDICT = {
    "good": PASSED,
    "warning": REVIEW,
    "bad": FAILED,
    "skam": FAILED,
    "unknown": REVIEW,
    "error": REVIEW,
}
STATUS_ICON = {"good": "✅", "warning": "⚠️", "bad": "❌", "skam": "❌", "unknown": "⚠️", "error": "⚠️"}

# Ошибки, которые сами не пройдут — нужен человек (ключ, баланс, тариф)
_ALERT_REASONS = {
    "insufficient_balance": "на балансе FraudEx закончились средства/проверки — пополните в @FraudexBot",
    "invalid api key": "API-ключ FraudEx неверный или неактивен — проверьте RECEIPT_API_KEY",
    "x-api-key required": "не задан API-ключ FraudEx (RECEIPT_API_KEY)",
    "business access denied": "у ключа FraudEx нет доступа к проверке PDF",
    "profile_not_linked": "API-ключ не привязан к профилю FraudEx",
    "pdf_check_unavailable": "PDF-проверки FraudEx недоступны для этого ключа/тарифа",
}
ALERT_REPEAT_SEC = 3600


def _phone10(value: Any) -> str | None:
    s = re.sub(r"[^\d*]", "", str(value or ""))
    if len(s) == 11 and s[0] in "78":
        return s[1:]
    return s if len(s) == 10 else None


def normalize_facts(result: dict[str, Any]) -> dict[str, Any]:
    """result.document / result.payment → простые поля для сверки с заявкой."""
    document = result.get("document") or {}
    payment = result.get("payment") or {}
    facts: dict[str, Any] = {}
    if isinstance(payment.get("amount"), (int, float)):
        facts["amount"] = float(payment["amount"])
    phone = _phone10(payment.get("recipient_phone"))
    if phone:
        facts["phone"] = phone
    card = re.sub(r"[^\d*]", "", str(payment.get("recipient_card") or ""))
    if len(card) >= 8:
        facts["card"] = card
    date = payment.get("date")
    if isinstance(date, (int, float)) and date > 0:
        facts["paid_ts"] = int(date)
    elif isinstance(date, str) and date.strip().isdigit():
        facts["paid_ts"] = int(date.strip())
    if isinstance(payment.get("transfer_status"), bool):
        facts["transfer_ok"] = payment["transfer_status"]
    if payment.get("operation_number"):
        facts["operation_number"] = str(payment["operation_number"]).upper()
    bank = document.get("bank") or None
    if bank:
        facts["bank"] = str(bank)
    if document.get("platform"):
        facts["platform"] = str(document["platform"])
    return facts


def interpret(http_status: int, payload: Any) -> ReceiptCheckResult:
    """Ответ FraudEx → результат (чистая функция, для тестов)."""
    data = payload if isinstance(payload, dict) else {}
    if http_status != 200 or data.get("ok") is not True:
        reason = str(data.get("reason") or data.get("detail") or f"HTTP {http_status}")
        alert = next((text for key, text in _ALERT_REASONS.items() if key in reason.lower()), None)
        return ReceiptCheckResult(
            ok=False,
            provider="fraudex",
            message=f"FraudEx ⚠️ недоступен: {alert or reason[:120]}",
            raw={"provider": "fraudex", "http_status": http_status, "reason": reason[:300],
                 "alert": alert},
            verdict=REVIEW,
            error=True,
        )
    status = str(data.get("status") or "error").lower()
    result = data.get("result") or {}
    verdict_obj = result.get("verdict") or {}
    tags = [t for t in verdict_obj.get("tags") or [] if isinstance(t, dict)]
    labels = ", ".join(str(t.get("label") or t.get("code")) for t in tags[:4])
    verdict = STATUS_VERDICT.get(status, REVIEW)
    icon = STATUS_ICON.get(status, "⚠️")
    message = f"FraudEx {icon} {status}" + (f": {labels}" if labels else "")
    client = None
    if verdict == FAILED:
        codes = {str(t.get("code")) for t in tags}
        if status == "skam":
            client = "чек не прошёл проверку подлинности"
        elif codes & {"scan_pdf", "image_only_pdf"}:
            client = "файл похож на скан или картинку, а не на чек из приложения банка"
        else:
            client = "файл не похож на оригинальный чек из приложения банка"
    return ReceiptCheckResult(
        ok=verdict != FAILED,
        provider="fraudex",
        message=message,
        amount=normalize_facts(result).get("amount"),
        raw={
            "provider": "fraudex",
            "status": status,
            "check_id": data.get("check_id"),
            "charged_usdt": data.get("charged_usdt"),
            "summary": verdict_obj.get("summary"),
            "tags": [str(t.get("code")) for t in tags],
            "facts": normalize_facts(result),
        },
        verdict=verdict,
        client_message=client,
        # unknown / error — проверку не провели (бесплатно), это не «подделка»
        error=status == "error",
    )


class FraudexReceiptChecker:
    provider = "fraudex"

    def __init__(
        self,
        *,
        api_key: str,
        api_url: str = FRAUDEX_URL,
        timeout_sec: float = 30.0,
        on_alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.api_key = api_key
        self.api_url = api_url or FRAUDEX_URL
        self.timeout_sec = timeout_sec
        self.on_alert = on_alert
        self._alerted: dict[str, float] = {}

    async def _alert(self, text: str) -> None:
        now = time.monotonic()
        if now - self._alerted.get(text, -ALERT_REPEAT_SEC) < ALERT_REPEAT_SEC:
            return
        self._alerted[text] = now
        logger.warning("FraudEx: %s", text)
        if self.on_alert is not None:
            try:
                await self.on_alert(f"🧾 <b>Проверка чеков FraudEx</b>\n⚠️ {text}\n"
                                    "Пока чеки идут саппорту на ручную проверку.")
            except Exception:
                logger.exception("FraudEx alert failed")

    async def check(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        mime_type: str | None,
        expected_amount: float,
        user_id: str,
        order_public_id: str,
        order=None,
    ) -> ReceiptCheckResult:
        form = aiohttp.FormData()
        form.add_field(
            "file", file_bytes, filename=filename or "receipt.pdf", content_type="application/pdf"
        )
        timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    self.api_url, data=form, headers={"X-API-KEY": self.api_key}
                ) as resp:
                    try:
                        payload = await resp.json(content_type=None)
                    except Exception:
                        payload = {"reason": (await resp.text())[:200]}
                    result = interpret(resp.status, payload)
        except Exception as exc:
            logger.warning("FraudEx request failed for %s: %s", order_public_id, exc)
            result = ReceiptCheckResult(
                ok=False, provider=self.provider,
                message="FraudEx ⚠️ не ответил (сеть / таймаут)",
                raw={"provider": "fraudex", "reason": type(exc).__name__},
                verdict=REVIEW, error=True,
            )
        logger.info(
            "FraudEx %s: %s check_id=%s", order_public_id,
            result.raw.get("status") or result.raw.get("reason"), result.raw.get("check_id"),
        )
        if result.raw.get("alert"):
            await self._alert(result.raw["alert"])
        return result
