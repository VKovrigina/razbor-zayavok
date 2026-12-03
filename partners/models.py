from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Status(str, Enum):
    NEW = "NEW"                        # взят в работу, первое сообщение ещё не ушло
    AWAITING_1 = "AWAITING_1"          # первое сообщение ушло, ждём ответа
    AWAITING_2 = "AWAITING_2"          # ушло напоминание, ждём ответа
    AGREED = "AGREED"                  # согласился — «Аттестация», дальше ведёт Варвара
    REFUSED = "REFUSED"                # отказался — «Блок»
    MANUAL = "MANUAL"                  # вопрос/непонятно — «Проверить Агента»
    CLOSED_NO_REPLY = "CLOSED_NO_REPLY"  # не ответил на напоминание — «Блок»
    STOPPED = "STOPPED"                # сделку вручную перевели на другой этап — бот не ведёт
    FAILED = "FAILED"                  # не удалось написать ни в Telegram, ни на почту


AWAITING = {Status.AWAITING_1, Status.AWAITING_2}


class Channel(str, Enum):
    TELEGRAM = "telegram"
    EMAIL = "email"


class ReplyKind(str, Enum):
    AGREE = "agree"
    REFUSE = "refuse"
    OTHER = "other"


@dataclass
class Lead:
    lead_id: int
    contact_id: int | None
    name: str | None
    telegram_username: str | None
    telegram_peer_id: int | None
    email: str | None
    channel: Channel | None
    status: Status
    next_action_at: str | None
    in_progress: bool
    created_at: str
    updated_at: str
