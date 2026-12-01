"""
Своя автопроверка PDF-чека (RECEIPT_PROVIDER=local).

Бот читает текст PDF (pypdf) и сверяет его с заявкой:
  • сумма — в чеке есть ровно сумма заявки;
  • получатель — телефон / карта из выданных реквизитов (маски ** учитываются);
  • время — платёж не раньше выдачи реквизитов (старый чек) и не «из будущего»;
  • статус — «Успешно / Выполнен / Исполнен», а не «Отклонён / В обработке»;
  • файл — не пересохранён в редакторе (iLovePDF, Photoshop, Word…), не дописан.
Повтор чека (тот же файл или тот же номер операции в другой заявке) проверяет
OrderService по таблице receipt_prints — здесь только извлекаются номера операций.

Итог: passed (всё сошлось) / review (что-то не прочитали — саппорт смотрит сам) /
failed (несоответствие — «чек не прошёл», саппорт всё равно может подтвердить).
Чтение «универсальное» (Сбер, Т-Банк, Альфа, ВТБ, Озон, Яндекс и др.): ищем
по смыслу, а не по шаблону одного банка.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from exchange.receipt.base import FAILED, PASSED, REVIEW, ReceiptCheckResult

logger = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")

# Защита от «тяжёлых» / испорченных PDF: чек банка весит меньше 1 МБ.
# Разбор идёт в отдельном потоке с таймаутом — бот не подвисает для остальных.
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
PDF_PARSE_TIMEOUT_SEC = 20

# ───────────────────────── чтение PDF ─────────────────────────

_SPACES = re.compile(r"[    ​\t ]+")


def normalize_text(text: str) -> str:
    text = _SPACES.sub(" ", text or "")
    text = text.replace("ё", "е").replace("Ё", "Е")
    text = text.replace("−", "-").replace("–", "-").replace("—", "-")
    text = text.replace("•", "*").replace("●", "*").replace("·", " ").replace("×", "*")
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


@dataclass
class PdfInfo:
    ok: bool  # файл открылся как PDF
    text: str = ""
    producer: str = ""
    creator: str = ""
    created: datetime | None = None
    modified: datetime | None = None
    eof_count: int = 0
    pages: int = 0
    error: str = ""


def _pdf_date(value: Any) -> datetime | None:
    """D:20261201121503+03'00' → datetime."""
    if not value:
        return None
    m = re.match(r"D?:?(\d{4})(\d{2})(\d{2})(\d{2})?(\d{2})?(\d{2})?", str(value))
    if not m:
        return None
    try:
        parts = [int(x) if x else 0 for x in m.groups()]
        return datetime(*parts)  # type: ignore[arg-type]
    except ValueError:
        return None


def read_pdf(data: bytes) -> PdfInfo:
    if not data.lstrip()[:5].startswith(b"%PDF"):
        return PdfInfo(ok=False, error="файл не является PDF")
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        texts = []
        for page in reader.pages[:5]:  # чек — 1–2 страницы
            try:
                texts.append(page.extract_text() or "")
            except Exception:
                logger.exception("pdf page text failed")
        meta = reader.metadata or {}
        return PdfInfo(
            ok=True,
            text=normalize_text("\n".join(texts)),
            producer=str(meta.get("/Producer") or ""),
            creator=str(meta.get("/Creator") or ""),
            created=_pdf_date(meta.get("/CreationDate")),
            modified=_pdf_date(meta.get("/ModDate")),
            eof_count=data.count(b"%%EOF"),
            pages=len(reader.pages),
        )
    except Exception as exc:
        logger.info("PDF не читается: %s", exc)
        return PdfInfo(ok=False, error="PDF повреждён или зашифрован")


# ───────────────────────── извлечение фактов ─────────────────────────

_NUM = r"\d{1,3}(?:[ .]\d{3})+(?:,\d{1,2})?|\d{1,3}(?: \d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_CURRENCY = r"(?:₽|руб\.?|rub|р\.|rur)"
_AMOUNT_WITH_CURRENCY = re.compile(rf"({_NUM})\s?{_CURRENCY}", re.IGNORECASE)
_AMOUNT_LABELS = re.compile(
    r"(сумма|итого|списано|к оплате|сумма перевода|сумма операции|сумма платежа|amount)",
    re.IGNORECASE,
)


def _to_float(raw: str) -> float | None:
    s = raw.strip().replace(" ", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif s.count(".") == 1 and len(s.split(".")[1]) == 3:
        s = s.replace(".", "")  # 35.000 — разделитель тысяч
    try:
        return float(s)
    except ValueError:
        return None


def find_amounts(text: str) -> list[float]:
    """Денежные суммы: число с ₽/руб, или число в строке «Сумма / Итого …»."""
    found: list[float] = []
    for m in _AMOUNT_WITH_CURRENCY.finditer(text):
        value = _to_float(m.group(1))
        if value is not None:
            found.append(value)
    for line in text.splitlines():
        if _AMOUNT_LABELS.search(line):
            for m in re.finditer(_NUM, line):
                value = _to_float(m.group(0))
                if value is not None and value >= 1:
                    found.append(value)
    return found


_PHONE = re.compile(
    r"(?<![\d*])(?:\+7|8|7)[\s\-(]*([\d*]{3})[\s\-)]*([\d*]{3})[\s\-]*([\d*]{2})[\s\-]*([\d*]{2})(?![\d*])"
)
_CARD = re.compile(r"(?<![\d*])((?:[\d*]{4}[ \-]?){3}[\d*]{4}|\*{2,4}\s?\d{4})(?![\d*])")


def find_phones(text: str) -> list[str]:
    """Телефоны как 10 символов после +7 (цифры и * для скрытых)."""
    return ["".join(m.groups()) for m in _PHONE.finditer(text)]


def find_cards(text: str) -> list[str]:
    """Карты: цифры и * (маска), без пробелов."""
    return [re.sub(r"[ \-]", "", m.group(1)) for m in _CARD.finditer(text)]


_MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}
_DATE_NUM = re.compile(r"(?<!\d)(\d{2})[./](\d{2})[./](\d{4})(?:[^\d\n]{1,8}(\d{1,2}):(\d{2})(?::(\d{2}))?)?")
_DATE_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?")
_DATE_WORD = re.compile(
    r"(?<!\d)(\d{1,2})\s+(январ\w*|феврал\w*|март\w*|апрел\w*|ма[яй]\w*|июн\w*|июл\w*|"
    r"август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)\s+(\d{4})"
    r"(?:[^\d\n]{1,8}(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
    re.IGNORECASE,
)
_TIME = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\d:])")


def _month(word: str) -> int:
    w = word.lower()
    for prefix, num in _MONTHS.items():
        if w.startswith(prefix) and (prefix != "ма" or w[:3] in {"мая", "май"}):
            return num
    return 0


def find_datetime(text: str) -> tuple[datetime | None, bool]:
    """
    Дата операции (по Москве) и есть ли в ней время.
    Берём первую дату со временем; если такой нет — первую дату (+ отдельное время рядом).
    """
    candidates: list[tuple[int, datetime, bool]] = []

    def add(pos: int, y: int, mo: int, d: int, h: str | None, mi: str | None, s: str | None):
        try:
            dt = datetime(y, mo, d, int(h or 0), int(mi or 0), int(s or 0))
        except ValueError:
            return
        candidates.append((pos, dt, h is not None))

    for m in _DATE_NUM.finditer(text):
        add(m.start(), int(m.group(3)), int(m.group(2)), int(m.group(1)), *m.group(4, 5, 6))
    for m in _DATE_ISO.finditer(text):
        add(m.start(), int(m.group(1)), int(m.group(2)), int(m.group(3)), *m.group(4, 5, 6))
    for m in _DATE_WORD.finditer(text):
        mo = _month(m.group(2))
        if mo:
            add(m.start(), int(m.group(3)), mo, int(m.group(1)), *m.group(4, 5, 6))
    if not candidates:
        return None, False
    candidates.sort(key=lambda c: c[0])
    with_time = [c for c in candidates if c[2]]
    if with_time:
        return with_time[0][1].replace(tzinfo=MSK), True
    pos, dt, _ = candidates[0]
    # Время отдельной строкой рядом с датой (Т-Банк: «01.12.2026» и «12:21:03» раздельно)
    window = text[max(0, pos - 80): pos + 120]
    t = _TIME.search(window)
    if t:
        dt = dt.replace(hour=int(t.group(1)), minute=int(t.group(2)), second=int(t.group(3) or 0))
        return dt.replace(tzinfo=MSK), True
    return dt.replace(tzinfo=MSK), False


_BAD_STATUS = re.compile(
    r"(отклонен|отменен|не выполнен|не исполнен|не проведен|отказ[ао]?(?:\s|$)|возврат средств)",
    re.IGNORECASE,
)
_PROCESSING_STATUS = re.compile(
    r"(в обработке|обрабатывается|ожидает (?:подтверждения|исполнения|зачисления))",
    re.IGNORECASE,
)
_GOOD_STATUS = re.compile(
    r"(успешно|исполнен|выполнен|проведен|перевод отправлен|деньги отправлены|"
    r"зачислен|доставлен|completed|success)",
    re.IGNORECASE,
)
_STATUS_LABEL = re.compile(r"статус[^\n]{0,3}:?\s*([^\n]{0,40})", re.IGNORECASE)


def find_status(text: str) -> str | None:
    """'ok' | 'bad' | 'processing' | None (не нашли)."""
    labelled = [m.group(1) for m in _STATUS_LABEL.finditer(text)]
    for value in labelled:
        if _BAD_STATUS.search(value):
            return "bad"
        if _PROCESSING_STATUS.search(value):
            return "processing"
        if _GOOD_STATUS.search(value):
            return "ok"
    # Без подписи «Статус»: успех важнее — в сносках бывает «операция может быть отменена»
    if _GOOD_STATUS.search(text):
        return "ok"
    if _BAD_STATUS.search(text):
        return "bad"
    if _PROCESSING_STATUS.search(text):
        return "processing"
    return None


_SBP_ID = re.compile(r"(?<![A-Z0-9])([AB]\d{4}[0-9A-Z]{20,32})(?![A-Z0-9])")
_OP_LABEL = re.compile(
    r"(?:номер операции|номер документа|идентификатор операции|id операции|"
    r"номер транзакции|номер квитанции|код операции|№ операции|номер платежа|"
    r"номер перевода|уникальный номер)[^\n:№]{0,20}[:№\s]*([A-Z0-9][A-Z0-9\-]{5,40})",
    re.IGNORECASE,
)


def find_operation_ids(text: str) -> list[str]:
    ids = {m.group(1).upper() for m in _SBP_ID.finditer(text)}
    ids |= {m.group(1).upper().strip("-") for m in _OP_LABEL.finditer(text)}
    return sorted(i for i in ids if sum(ch.isdigit() for ch in i) >= 5)


_BANKS = [
    ("Сбер", r"сбербанк|сбер банк|sberbank|сбер\b"),
    ("Т-Банк", r"т-банк|тинькофф|tinkoff|t-bank|tbank"),
    ("Альфа", r"альфа-банк|альфа банк|alfa-bank|alfabank"),
    ("ВТБ", r"\bвтб\b|vtb"),
    ("Озон", r"озон банк|ozon bank|ozon банк"),
    ("Яндекс", r"яндекс банк|yandex bank"),
    ("Райффайзен", r"райффайзен|raiffeisen"),
    ("Газпромбанк", r"газпромбанк|gazprombank"),
    ("ПСБ", r"промсвязьбанк|\bпсб\b"),
    ("МТС Банк", r"мтс банк|mts bank"),
    ("Совкомбанк", r"совкомбанк"),
    ("Почта Банк", r"почта банк"),
    ("Россельхозбанк", r"россельхозбанк"),
]


def find_bank(text: str) -> str | None:
    low = text.lower()
    for name, pattern in _BANKS:
        if re.search(pattern, low):
            return name
    return None


# Программы, в которых PDF правят / собирают вручную — у банков таких не бывает
_EDITORS = [
    "ilovepdf", "smallpdf", "sejda", "pdfescape", "pdf-xchange", "pdfxchange",
    "phantompdf", "foxit pdf editor", "photoshop", "illustrator", "canva",
    "microsoft word", "microsoft® word", "libreoffice", "openoffice", "nitro",
    "pdfelement", "wondershare", "abbyy", "pdf24", "pdffiller", "docfly", "inkscape",
    "gimp", "acrobat pro", "adobe acrobat", "online2pdf", "pdfcandy", "pdf candy",
    "sodapdf", "soda pdf", "pdf editor", "pdfgear", "lightpdf", "hipdf", "xodo",
    "pdfsimpli", "affinity", "coreldraw", "pixelmator", "paint",
]
# Печать страницы в PDF (браузер / «Печать» на телефоне) — не файл банка
_PRINTERS = [
    "skia/pdf", "chromium", "google chrome", "quartz pdfcontext", "microsoft: print to pdf",
    "microsoft print to pdf", "cairo", "wkhtmltopdf", "mozilla", "firefox", "safari",
]


@dataclass
class ReceiptFacts:
    bank: str | None = None
    amounts: list[float] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    cards: list[str] = field(default_factory=list)
    paid_at: datetime | None = None
    has_time: bool = False
    status: str | None = None
    operation_ids: list[str] = field(default_factory=list)


def extract_facts(text: str) -> ReceiptFacts:
    paid_at, has_time = find_datetime(text)
    return ReceiptFacts(
        bank=find_bank(text),
        amounts=find_amounts(text),
        phones=find_phones(text),
        cards=find_cards(text),
        paid_at=paid_at,
        has_time=has_time,
        status=find_status(text),
        operation_ids=find_operation_ids(text),
    )


# ───────────────────────── сверка ─────────────────────────


@dataclass
class Check:
    key: str
    verdict: str  # passed | review | failed
    note: str  # для сотрудников
    client: str = ""  # для клиента, если failed


def _fmt_rub(value: float) -> str:
    s = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return s[:-3] if s.endswith(",00") else s


def _mask_match(candidate: str, target: str, *, min_visible: int) -> bool:
    """Совпадение с учётом маски *: все видимые цифры совпадают (выравнивание по концу)."""
    if len(candidate) != len(target):
        return False
    visible = [(c, t) for c, t in zip(candidate, target) if c != "*"]
    return len(visible) >= min_visible and all(c == t for c, t in visible)


def requisite_kind(detail: str | None) -> tuple[str | None, str]:
    """('phone', 10 цифр) | ('card', 16–19 цифр) | (None, '')."""
    digits = re.sub(r"\D", "", detail or "")
    if len(digits) == 11 and digits[0] in "78":
        return "phone", digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "phone", digits
    if 16 <= len(digits) <= 19:
        return "card", digits
    return None, digits


def check_amount(facts: ReceiptFacts, expected: float) -> Check:
    if any(abs(a - expected) < 0.01 for a in facts.amounts):
        return Check("amount", PASSED, f"сумма ✅ {_fmt_rub(expected)}")
    if not facts.amounts:
        return Check("amount", REVIEW, "сумма ⚠️ не нашли в чеке")
    shown = ", ".join(_fmt_rub(a) for a in sorted(set(facts.amounts))[:3])
    return Check(
        "amount", FAILED, f"сумма ❌ в чеке {shown}, в заявке {_fmt_rub(expected)}",
        client="сумма в чеке не совпадает с суммой заявки",
    )


def check_recipient(facts: ReceiptFacts, detail: str | None) -> Check:
    kind, digits = requisite_kind(detail)
    if kind == "phone":
        if any(_mask_match(p, digits, min_visible=4) for p in facts.phones):
            return Check("recipient", PASSED, f"получатель ✅ …{digits[-4:]}")
        # Перевод на карту по номеру телефона: телефона в чеке может не быть
        if not facts.phones:
            return Check("recipient", REVIEW, "получатель ⚠️ телефона в чеке нет")
        return Check(
            "recipient", FAILED, f"получатель ❌ телефон в чеке не …{digits[-4:]}",
            client="получатель в чеке не совпадает с реквизитами заявки",
        )
    if kind == "card":
        target = digits
        for card in facts.cards:
            tail = card[-4:]
            if "*" in tail or tail != target[-4:]:
                continue
            head = card[:6].replace("*", "")
            if head and not target.startswith(head):
                continue
            return Check("recipient", PASSED, f"получатель ✅ карта …{target[-4:]}")
        if not facts.cards:
            return Check("recipient", REVIEW, "получатель ⚠️ карты в чеке нет")
        # Карт в чеке может быть две (отправителя и получателя) — нашей нет ни одной
        return Check(
            "recipient", FAILED, f"получатель ❌ карты …{target[-4:]} в чеке нет",
            client="получатель в чеке не совпадает с реквизитами заявки",
        )
    return Check("recipient", REVIEW, "получатель ⚠️ реквизиты не телефон и не карта")


def check_time(
    facts: ReceiptFacts, requisites_at: datetime | None, now: datetime
) -> Check:
    if facts.paid_at is None:
        return Check("time", REVIEW, "время ⚠️ не нашли дату")
    shown = facts.paid_at.strftime("%d.%m %H:%M") if facts.has_time else facts.paid_at.strftime("%d.%m")
    if requisites_at is None:
        return Check("time", PASSED, f"время ✅ {shown}")
    issued = requisites_at.astimezone(MSK)
    now_msk = now.astimezone(MSK)
    if not facts.has_time:
        if facts.paid_at.date() < issued.date() - timedelta(days=1):
            return Check(
                "time", FAILED, f"время ❌ чек от {shown}, реквизиты {issued:%d.%m}",
                client="чек оформлен раньше, чем были выданы реквизиты",
            )
        return Check("time", PASSED, f"время ✅ {shown} (без часов)")
    early = issued - facts.paid_at
    if early > timedelta(hours=2):
        return Check(
            "time", FAILED, f"время ❌ чек {shown}, реквизиты выданы {issued:%d.%m %H:%M}",
            client="чек оформлен раньше, чем были выданы реквизиты",
        )
    if early > timedelta(minutes=5):
        return Check(
            "time", REVIEW,
            f"время ⚠️ чек {shown} — раньше реквизитов ({issued:%H:%M}); другой часовой пояс?",
        )
    if facts.paid_at - now_msk > timedelta(minutes=15):
        return Check("time", REVIEW, f"время ⚠️ {shown} — позже текущего; часовой пояс?")
    return Check("time", PASSED, f"время ✅ {shown}")


def check_status(facts: ReceiptFacts) -> Check:
    if facts.status == "ok":
        return Check("status", PASSED, "статус ✅")
    if facts.status == "bad":
        return Check(
            "status", FAILED, "статус ❌ отклонён / не выполнен",
            client="в чеке нет отметки об успешном переводе",
        )
    if facts.status == "processing":
        return Check("status", REVIEW, "статус ⚠️ платёж ещё в обработке")
    return Check("status", REVIEW, "статус ⚠️ не нашли")


def check_file(info: PdfInfo) -> Check:
    tools = f"{info.producer} {info.creator}".lower()
    for editor in _EDITORS:
        if editor in tools:
            return Check(
                "file", FAILED, f"файл ❌ пересохранён в «{(info.producer or info.creator)[:40]}»",
                client="файл чека был изменён после скачивания из банка",
            )
    for printer in _PRINTERS:
        if printer in tools:
            return Check(
                "file", REVIEW,
                f"файл ⚠️ распечатан в PDF («{(info.producer or info.creator)[:40]}»), а не скачан из банка",
            )
    if info.created and info.modified and abs(info.modified - info.created) > timedelta(minutes=2):
        return Check("file", REVIEW, "файл ⚠️ изменялся после создания")
    if info.eof_count > 1:
        return Check("file", REVIEW, "файл ⚠️ дописывался после создания")
    return Check("file", PASSED, "файл ✅")


def evaluate(
    info: PdfInfo,
    *,
    expected_amount: float,
    requisites_detail: str | None,
    requisites_at: datetime | None,
    now: datetime,
    external_facts: dict[str, Any] | None = None,
) -> tuple[str, list[Check], ReceiptFacts]:
    if not info.ok:
        return FAILED, [Check(
            "file", FAILED, f"файл ❌ {info.error}",
            client="файл не открывается как PDF",
        )], ReceiptFacts()
    facts = merge_facts(extract_facts(info.text), external_facts)
    checks = [check_file(info)]
    if len(info.text) < 30 and not external_facts:
        checks.append(Check("text", REVIEW, "текст ⚠️ в PDF нет текста — похоже на скан или картинку"))
    else:
        checks += [
            check_amount(facts, expected_amount),
            check_recipient(facts, requisites_detail),
            check_time(facts, requisites_at, now),
            check_status(facts),
        ]
    verdicts = {c.verdict for c in checks}
    verdict = FAILED if FAILED in verdicts else REVIEW if REVIEW in verdicts else PASSED
    return verdict, checks, facts


def merge_facts(local: ReceiptFacts, ext: dict[str, Any] | None) -> ReceiptFacts:
    """
    Данные, распознанные FraudEx (шаблоны банков), важнее нашего разбора текста:
    там получатель — именно получатель, а дата — точная (Unix-время, без часовых поясов).
    """
    if not ext:
        return local
    from dataclasses import replace
    from datetime import timezone

    facts = replace(local)
    if ext.get("amount") is not None:
        facts.amounts = [float(ext["amount"])]
    if ext.get("phone"):
        facts.phones = [ext["phone"]]
    if ext.get("card"):
        facts.cards = [ext["card"]]
    if ext.get("paid_ts"):
        facts.paid_at = datetime.fromtimestamp(int(ext["paid_ts"]), tz=timezone.utc).astimezone(MSK)
        facts.has_time = True
    if ext.get("transfer_ok") is True:
        facts.status = "ok"
    elif ext.get("transfer_ok") is False:
        facts.status = "processing"
    if ext.get("operation_number") and ext["operation_number"] not in facts.operation_ids:
        facts.operation_ids = [*facts.operation_ids, ext["operation_number"]]
    if ext.get("bank"):
        facts.bank = ext["bank"]
    return facts


def summary(verdict: str, checks: list[Check], facts: ReceiptFacts) -> str:
    """Одна строка для карточки сотрудника."""
    parts = [facts.bank] if facts.bank else []
    order = {FAILED: 0, REVIEW: 1, PASSED: 2}
    parts += [c.note for c in sorted(checks, key=lambda c: order[c.verdict])]
    return " · ".join(parts)


class LocalReceiptChecker:
    """Своя проверка PDF; если задан внешний сервис — спрашиваем и его."""

    provider = "local"
    checks_duplicates = True  # OrderService сверяет повторы по receipt_prints

    def __init__(self, external=None) -> None:
        self.external = external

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
        now: datetime | None = None,
    ) -> ReceiptCheckResult:
        from exchange.models import utcnow

        if len(file_bytes) > MAX_RECEIPT_BYTES:
            return _manual_review(
                f"файл ⚠️ слишком большой ({len(file_bytes) // 1024 // 1024} МБ) — "
                "проверьте вручную"
            )
        try:
            info = await asyncio.wait_for(
                asyncio.to_thread(read_pdf, file_bytes), timeout=PDF_PARSE_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            logger.warning("PDF %s не разобран за %s с", order_public_id, PDF_PARSE_TIMEOUT_SEC)
            return _manual_review("файл ⚠️ не удалось прочитать — проверьте вручную")
        ext = None
        if self.external is not None and info.ok:
            ext = await self.external.check(
                file_bytes=file_bytes, filename=filename, mime_type=mime_type,
                expected_amount=expected_amount, user_id=user_id,
                order_public_id=order_public_id, order=order,
            )
        ext_facts = (ext.raw.get("facts") or None) if ext is not None and not ext.error else None
        verdict, checks, facts = evaluate(
            info,
            expected_amount=expected_amount,
            requisites_detail=getattr(order, "requisites_detail", None),
            requisites_at=getattr(order, "requisites_at", None),
            now=now or utcnow(),
            external_facts=ext_facts,
        )
        raw: dict[str, Any] = {
            "provider": self.provider,
            "checks": [{"key": c.key, "verdict": c.verdict, "note": c.note} for c in checks],
            "bank": facts.bank,
            "operation_ids": facts.operation_ids,
            "producer": info.producer[:80],
            "creator": info.creator[:80],
        }
        if ext is not None:
            raw["external"] = {k: v for k, v in ext.raw.items() if k != "facts"}
            raw["external"]["message"] = ext.message[:300]
            checks.append(external_check(ext))
            verdicts = {c.verdict for c in checks}
            verdict = FAILED if FAILED in verdicts else REVIEW if REVIEW in verdicts else PASSED
        raw["verdict"] = verdict
        failed = [c for c in checks if c.verdict == FAILED and c.client]
        return ReceiptCheckResult(
            ok=verdict != FAILED,
            provider=self.provider,
            message=summary(verdict, [c for c in checks if c.note], facts),
            amount=next((a for a in facts.amounts if abs(a - expected_amount) < 0.01), None),
            raw=raw,
            verdict=verdict,
            client_message="; ".join(dict.fromkeys(c.client for c in failed)) or None,
        )


def _manual_review(note: str) -> ReceiptCheckResult:
    """Файл не разобрали (слишком большой / сложный) — к саппорту, без вердикта."""
    return ReceiptCheckResult(
        ok=True, provider=LocalReceiptChecker.provider, message=note,
        raw={"provider": LocalReceiptChecker.provider, "verdict": REVIEW, "operation_ids": []},
        verdict=REVIEW,
    )


def external_check(ext: ReceiptCheckResult) -> Check:
    """Вердикт внешнего сервиса как пункт проверки. Сервис недоступен → ручная проверка."""
    if ext.provider == "fraudex":
        return Check(
            "external", REVIEW if ext.error else ext.status, ext.message,
            client=ext.client_message or "",
        )
    if ext.error:
        return Check("external", REVIEW, "сервис ⚠️ недоступен")
    if not ext.ok:
        return Check("external", FAILED, f"сервис ❌ {ext.message[:80]}",
                     client="чек не прошёл проверку подлинности")
    return Check("external", PASSED, "сервис ✅")


def receipt_fingerprint(file_bytes: bytes) -> str:
    import hashlib

    return hashlib.sha256(file_bytes).hexdigest()

