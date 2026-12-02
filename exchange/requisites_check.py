"""
Проверка номера, который оператор вводит при выдаче реквизитов.

Телефон (СБП): ровно 11 цифр, российский мобильный +7 9XX…
  Можно вводить с пробелами, скобками, дефисами, через 8 или без +7.
  Сохраняем в одном виде: +7 910 593-58-31.
Карта: 16–19 цифр и сходится контрольная цифра (алгоритм Луна —
  ловит опечатку в одной цифре и перестановку соседних).
  Сохраняем группами по 4: 2200 1234 5678 9012.

Ошибка → ValueError с текстом для оператора.
"""

from __future__ import annotations

PHONE_EXAMPLE = "+7 900 123-45-67"


def _digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())


def _plural_digits(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} цифра"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} цифры"
    return f"{n} цифр"


def normalize_phone(text: str) -> str:
    digits = _digits(text)
    if len(digits) == 10 and digits.startswith("9"):
        digits = "7" + digits  # ввели без +7
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]  # 8 900… → +7 900…

    if len(digits) != 11:
        n = len(digits)
        diff = abs(n - 11)
        if n > 11:
            hint = "лишняя цифра" if diff == 1 else "лишние цифры"
        else:
            hint = "не хватает одной цифры" if diff == 1 else "не хватает цифр"
        raise ValueError(
            f"❌ В номере {_plural_digits(n)} — {hint}.\n"
            f"Нужно +7 и ещё 10 цифр, например: {PHONE_EXAMPLE}"
        )
    if not digits.startswith("79"):
        raise ValueError(
            "❌ Номер должен начинаться с +7 9…\n"
            f"Например: {PHONE_EXAMPLE}"
        )
    d = digits
    return f"+7 {d[1:4]} {d[4:7]}-{d[7:9]}-{d[9:11]}"


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def normalize_card(text: str) -> str:
    digits = _digits(text)
    if not 16 <= len(digits) <= 19:
        raise ValueError(
            f"❌ В номере карты {_plural_digits(len(digits))}, "
            "а нужно 16 (иногда 18–19).\n"
            "Например: 2200 1234 5678 9012"
        )
    if not _luhn_ok(digits):
        raise ValueError(
            "❌ Номер карты с ошибкой — не сходится контрольная цифра.\n"
            "Проверьте цифры и пришлите номер ещё раз."
        )
    return " ".join(digits[i : i + 4] for i in range(0, len(digits), 4))


def looks_like_card(text: str) -> bool:
    return 16 <= len(_digits(text)) <= 19


def looks_like_phone(text: str) -> bool:
    return 10 <= len(_digits(text)) <= 12
