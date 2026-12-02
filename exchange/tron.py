"""
Проверка адреса USDT в сети TRC-20 (Tron) без интернета.

Адрес Tron — Base58Check: 34 символа, начинается с T; внутри 21 байт адреса
(первый 0x41) + 4 байта контрольной суммы = первые 4 байта sha256(sha256(адрес)).
Опечатка в любом символе ломает контрольную сумму — такой адрес не примем.
Что проверить нельзя: что адрес принадлежит клиенту (чужой, но настоящий адрес
пройдёт) — поэтому клиенту показываем адрес и просим сверить.
"""

from __future__ import annotations

import hashlib
import re
from html import escape

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {ch: i for i, ch in enumerate(B58_ALPHABET)}


def _b58decode(text: str) -> bytes:
    num = 0
    for ch in text:
        num = num * 58 + _B58_INDEX[ch]
    raw = num.to_bytes((num.bit_length() + 7) // 8, "big") if num else b""
    leading = len(text) - len(text.lstrip("1"))
    return b"\x00" * leading + raw


def normalize_address(raw: str | None) -> str:
    """Убрать пробелы/переносы и префикс tron: (так иногда копируют из кошелька)."""
    text = re.sub(r"\s+", "", raw or "")
    if text.lower().startswith("tron:"):
        text = text[5:]
    return text.split("?")[0]


def trc20_address_error(address: str) -> str | None:
    """Что не так с адресом (текст для пользователя) или None, если адрес верный."""
    if not address:
        return "Адрес пустой."
    if address.lower().startswith("0x"):
        return (
            "Это адрес сети ERC-20 / BEP-20 (начинается с 0x). "
            "Нужен адрес USDT в сети <b>TRC-20 (Tron)</b> — он начинается с буквы T."
        )
    if address[0] != "T":
        return (
            "Адрес TRC-20 начинается с буквы <b>T</b>. "
            "Проверьте, что в кошельке выбрана сеть TRC-20 (Tron)."
        )
    bad = sorted({ch for ch in address if ch not in _B58_INDEX})
    if bad:
        shown = escape(" ".join(bad[:5]))
        return (
            f"В адресе есть недопустимые символы: <code>{shown}</code>. "
            "В адресах Tron не бывает 0, O, I и l — скопируйте адрес из кошелька."
        )
    if len(address) != 34:
        return (
            f"Длина адреса — {len(address)}, а должна быть 34 символа: "
            "похоже, адрес скопирован не полностью."
        )
    data = _b58decode(address)
    if len(data) != 25 or data[0] != 0x41:
        return "Это не адрес сети Tron. Скопируйте адрес USDT TRC-20 из кошелька."
    checksum = hashlib.sha256(hashlib.sha256(data[:21]).digest()).digest()[:4]
    if checksum != data[21:]:
        return (
            "В адресе ошибка — скорее всего, опечатка (не сходится контрольная сумма). "
            "Скопируйте адрес из кошелька, а не набирайте вручную."
        )
    return None


def check_trc20_address(raw: str | None) -> tuple[str, str | None]:
    """(нормализованный адрес, ошибка или None)."""
    address = normalize_address(raw)
    return address, trc20_address_error(address)


# ───────────── хеш транзакции (TxID) ─────────────

_TXID = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{64})(?![0-9a-fA-F])")
TRONSCAN_TX = "https://tronscan.org/#/transaction/"


def extract_txid(text: str | None) -> str | None:
    """Хеш транзакции (64 hex) из текста: сам хеш или ссылка Tronscan / другого обозревателя."""
    m = _TXID.search(text or "")
    return m.group(1).lower() if m else None


def tx_url(txid: str) -> str:
    return TRONSCAN_TX + txid


def txid_link(txid: str | None, label: str | None = None) -> str:
    """HTML-ссылка на перевод в Tronscan; не хеш — просто текст."""
    if not txid:
        return ""
    clean = extract_txid(txid)
    if clean is None:
        return escape(txid)
    text = label or f"{clean[:6]}…{clean[-6:]}"
    return f'<a href="{tx_url(clean)}">{escape(text)}</a>'
