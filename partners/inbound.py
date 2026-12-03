"""Входящие от партнёров: Telegram (Telegram-клиент main.py — свой обработчик рядом с клиентским,
каждый отвечает только своим) и почта (тот же ящик, что у клиентского опроса — тот оставляет
письма незнакомых ему отправителей непрочитанными, см. email_channel/poller.py)."""
from __future__ import annotations

import asyncio
import logging

from telethon import events

from config import settings
from email_channel import poller as mailbox
from partners import flow
from partners import repository as repo
from partners.models import Channel
from partners.telegram import get_client
from reporting import watchdog

logger = logging.getLogger(__name__)

_AGGREGATION_WINDOW_SECONDS = 6  # как у клиентского сценария: несколько сообщений подряд — один ответ
_pending: dict[int, list[str]] = {}
# uid писем, уже разобранных партнёрским опросом в этом запуске. Свой список, не общий с клиентским
# опросом: тот запоминает письма партнёров как «чужие», и с общим списком мы бы их не увидели.
_processed_uids: set[bytes] = set()


def register_telegram_handler() -> None:
    get_client().add_event_handler(
        _on_message, events.NewMessage(incoming=True, func=lambda e: e.is_private)
    )


async def _on_message(event) -> None:
    sender = await event.get_sender()
    if sender is None or getattr(sender, "bot", False):
        return
    lead = repo.get_lead_by_peer(sender.id)
    if lead is None:
        return  # не партнёр этого сценария (клиентов ведёт main.py)
    first = sender.id not in _pending
    _pending.setdefault(sender.id, []).append(event.raw_text or "")
    if not first:
        return
    await asyncio.sleep(_AGGREGATION_WINDOW_SECONDS)
    text = "\n".join(m for m in _pending.pop(sender.id, []) if m)
    try:
        await flow.handle_reply(lead.lead_id, text, Channel.TELEGRAM)
    except Exception:
        logger.exception("Партнёр %s: ошибка обработки сообщения в Telegram", lead.lead_id)


async def email_poll_once() -> None:
    if not settings.email_imap_host:
        return
    items = await asyncio.to_thread(mailbox._fetch_unseen_sync, _processed_uids)
    for uid, raw in items:
        watchdog.beat("partners_email")
        try:
            parsed = mailbox._parse_message(raw)
        except Exception:
            logger.exception("Не удалось прочитать письмо %s", uid)
            parsed = None
        lead = repo.get_lead_by_email(parsed[0]) if parsed else None
        _processed_uids.add(uid)  # повторно в этом запуске не скачиваем
        if lead is None:
            continue  # не партнёр — письмо остаётся непрочитанным для клиентского опроса/Варвары
        try:
            handled = await flow.handle_reply(lead.lead_id, parsed[1], Channel.EMAIL)
        except Exception:
            logger.exception("Партнёр %s: ошибка обработки письма", lead.lead_id)
            handled = False
        if not handled:
            continue  # бот партнёра уже не ведёт — письмо остаётся новым для Варвары
        try:
            await asyncio.to_thread(mailbox._mark_seen_sync, uid)
        except Exception:
            logger.exception("Не удалось пометить письмо партнёра %s прочитанным", uid)
