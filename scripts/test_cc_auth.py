#!/usr/bin/env python3
"""
Проверка токена CryptoCards без печати секрета.

  python scripts/test_cc_auth.py

Берёт токен так же, как бот: сначала присланный через /cctoken
(data/cryptocards.json), потом CRYPTOCARDS_TOKEN / CRYPTOCARDS_UKEY из .env.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / os.getenv("ENV_FILE", ".env"), encoding="utf-8-sig")

from exchange.config import load_settings  # noqa: E402
from exchange.rates.cryptocards import (  # noqa: E402
    CcFetchError,
    CcStore,
    default_cc_store_path,
    fetch_cryptocards_rate,
    mask_secret,
    normalize_secret,
)


async def main() -> int:
    settings = load_settings()
    store = CcStore(ROOT / default_cc_store_path(settings.database_path))
    if store.token:
        token, ukey, source = store.token, store.ukey, f"/cctoken ({store.path})"
    else:
        token = normalize_secret(settings.cryptocards_token, prefix="token")
        ukey = normalize_secret(settings.cryptocards_ukey, prefix="ukey")
        source = ".env"

    print("URL:        ", settings.cryptocards_api_url)
    print("Поле курса: ", settings.cryptocards_rate_field)
    print("Токен из:   ", source)
    print("token:      ", mask_secret(token))
    print("ukey:       ", mask_secret(ukey))
    if store.last_rate is not None:
        print(f"Последний хороший курс: {store.last_rate:.4f} ({store.last_rate_at})")

    try:
        rate = await fetch_cryptocards_rate(
            api_url=settings.cryptocards_api_url,
            token=token,
            ukey=ukey,
            cookie=settings.cryptocards_cookie,
            rate_field=settings.cryptocards_rate_field,
            timeout_sec=settings.rate_timeout_sec,
        )
    except CcFetchError as exc:
        print(f"\nFAIL [{exc.kind}]: {exc}")
        if exc.kind in ("auth", "config"):
            print(
                "\nНужен новый токен: Dolphin → кабинет cryptocards.ws → F12 → "
                "Application → Local Storage → token и ukey.\n"
                "Проще всего прислать боту: /cctoken ТОКЕН UKEY"
            )
        return 1
    print(f"\nOK  курс CryptoCards = {rate:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
