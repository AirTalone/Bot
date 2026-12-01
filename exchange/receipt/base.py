from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from exchange.models import Order

# Итог проверки чека:
#   passed — всё сошлось;
#   review — критичных проблем нет, но что-то не удалось прочитать/подтвердить
#            (заявка идёт к саппорту с пометкой «проверьте вручную»);
#   failed — найдено несоответствие (сумма, получатель, старый/чужой чек, правка PDF)
#            → заявка «чек не прошёл», саппорт всё равно может подтвердить вручную.
PASSED = "passed"
REVIEW = "review"
FAILED = "failed"


@dataclass
class ReceiptCheckResult:
    ok: bool
    provider: str
    message: str  # для сотрудников (подробно)
    amount: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    verdict: str | None = None  # passed | review | failed (None → по ok)
    client_message: str | None = None  # причина для клиента, если чек не прошёл
    error: bool = False  # сервис проверки недоступен / ошибка запроса

    @property
    def status(self) -> str:
        if self.verdict:
            return self.verdict
        return PASSED if self.ok else FAILED


class ReceiptChecker(Protocol):
    async def check(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        mime_type: str | None,
        expected_amount: float,
        user_id: str,
        order_public_id: str,
        order: "Order | None" = None,
    ) -> ReceiptCheckResult: ...
