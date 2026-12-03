"""Отправка в Telegram для сценария «Партнеры - интеграторы». Клиент — тот же, что у main.py
(telegram_channel/client.py, сессия data/telegram.session): сценарий работает внутри main.py, вторая
сессия того же аккаунта не нужна. Таймауты и обработка FloodWait — как в telegram_channel/sender.py,
но со своим состоянием (cooldown и дневной счётчик в app_partners.db).
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PeerFloodError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserPrivacyRestrictedError,
)

from partners import repository as repo
from telegram_channel import client as telegram_client

logger = logging.getLogger(__name__)

_CALL_TIMEOUT_SECONDS = 30
_FILE_TIMEOUT_SECONDS = 120  # презентация — несколько сотен КБ, при плохой сети дольше текста
_DAILY_CAP = 100  # предохранитель: партнёрских лидов единицы в день
_KV_COOLDOWN = "telegram_cooldown_until"


class TelegramSendError(Exception):
    """Написать в Telegram не получилось — вызывающий код переходит на почту или к Варваре."""


class TelegramMaybeSentError(TelegramSendError):
    """Сбой во время самой отправки (таймаут, обрыв соединения): сообщение МОГЛО дойти — нельзя ни
    повторять, ни переходить на почту (клиент получил бы приветствие дважды)."""


def get_client() -> TelegramClient:
    return telegram_client.get_client()


def _day_key() -> str:
    return "sent:" + datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _check_allowed() -> None:
    until = repo.get_kv(_KV_COOLDOWN)
    if until and datetime.now(timezone.utc) < datetime.fromisoformat(until):
        raise TelegramSendError(f"Telegram просил подождать до {until}")
    if int(repo.get_kv(_day_key()) or 0) >= _DAILY_CAP:
        raise TelegramSendError("Дневной лимит отправок исчерпан")


def _count_send() -> None:
    repo.set_kv(_day_key(), str(int(repo.get_kv(_day_key()) or 0) + 1))


def _set_cooldown(seconds: int) -> None:
    repo.set_kv(_KV_COOLDOWN, (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat())


async def _deliver(target, send_coro_factory, timeout: float) -> int:
    _check_allowed()
    client = get_client()
    try:
        entity = await asyncio.wait_for(client.get_entity(target), timeout=_CALL_TIMEOUT_SECONDS)
    except (ValueError, UsernameNotOccupiedError, UsernameInvalidError) as e:
        raise TelegramSendError(f"Получатель {target!r} не найден: {e}") from e
    except asyncio.TimeoutError as e:
        raise TelegramSendError("get_entity завис — соединение не отвечает") from e
    except Exception as e:  # обрыв соединения и пр. — до отправки не дошло
        raise TelegramSendError(f"Telegram недоступен: {e!r}") from e
    try:
        await asyncio.wait_for(send_coro_factory(client, entity), timeout=timeout)
    except asyncio.TimeoutError as e:
        raise TelegramMaybeSentError("Отправка зависла — неизвестно, дошло ли сообщение") from e
    except FloodWaitError as e:
        _count_send()
        _set_cooldown(e.seconds)
        raise TelegramSendError(f"FloodWait {e.seconds}s") from e
    except PeerFloodError as e:
        _count_send()
        _set_cooldown(24 * 3600)
        raise TelegramSendError("PeerFlood") from e
    except UserPrivacyRestrictedError as e:
        raise TelegramSendError("UserPrivacyRestricted") from e
    except Exception as e:
        raise TelegramMaybeSentError(f"Сбой во время отправки: {e!r}") from e
    _count_send()
    try:
        client.session.save()  # access_hash нового собеседника — сразу на диск (см. sender.py)
    except Exception:
        logger.exception("Не удалось сохранить кэш партнёрской Telegram-сессии")
    return entity.id


async def send_text(target, text: str, first_contact: bool = False) -> int:
    """target — username или числовой peer_id. Возвращает peer_id. Перед первым сообщением новому
    человеку — пауза 30–180 с, как у клиентского сценария (антибан)."""
    await asyncio.sleep(random.uniform(30, 180) if first_contact else random.uniform(2, 6))
    return await _deliver(target, lambda c, e: c.send_message(e, text), _CALL_TIMEOUT_SECONDS)


async def send_file(target, path: Path) -> int:
    await asyncio.sleep(random.uniform(2, 6))
    return await _deliver(target, lambda c, e: c.send_file(e, str(path)), _FILE_TIMEOUT_SECONDS)
