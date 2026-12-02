"""
Команда: кто админ, кто саппорт.

Источники ролей:
  • .env — OWNER_IDS (главный админ), ADMIN_IDS, SUPPORT_IDS; меняются только на сервере;
  • бот — главный админ добавляет/убирает админов и саппортов командой /team
    (таблица team_members; при старте бот загружает её сюда, в TEAM).

Settings.is_admin / is_support смотрят и в .env, и в TEAM — роли из бота
работают сразу, без перезапуска.
"""

from __future__ import annotations

from dataclasses import dataclass

ADMIN = "admin"
SUPPORT = "support"
ROLE_TITLES = {ADMIN: "админ", SUPPORT: "саппорт"}


@dataclass
class Member:
    tg_id: int
    role: str
    name: str = ""


class Team:
    """Сотрудники, добавленные через бота (в памяти; источник — БД)."""

    def __init__(self) -> None:
        self._members: dict[int, Member] = {}

    def load(self, members: list[Member]) -> None:
        self._members = {m.tg_id: m for m in members}

    def set(self, member: Member) -> None:
        self._members[member.tg_id] = member

    def remove(self, tg_id: int) -> Member | None:
        return self._members.pop(tg_id, None)

    def clear(self) -> None:
        self._members.clear()

    def get(self, tg_id: int) -> Member | None:
        return self._members.get(tg_id)

    def ids(self, role: str) -> frozenset[int]:
        return frozenset(m.tg_id for m in self._members.values() if m.role == role)

    def members(self) -> list[Member]:
        return sorted(self._members.values(), key=lambda m: (m.role != ADMIN, m.name or str(m.tg_id)))


TEAM = Team()
