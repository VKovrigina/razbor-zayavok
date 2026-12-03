"""Сценарий «Партнеры - интеграторы» внутри main.py: подготовка (setup) и циклы. Каждый цикл
отмечается в сторож main.py (reporting/watchdog.py)."""
from __future__ import annotations

import asyncio
import logging

from config import settings
from partners import amo, flow, inbound
from partners import repository as repo
from reporting import watchdog

logger = logging.getLogger(__name__)

_KV_REVIEW_BASELINE_DONE = "review_baseline_done"
LOOP_NAMES = ("partners_amo", "partners_scheduler", "partners_email")


def setup() -> bool:
    """Вызывается из main.py после подключения Telegram. False — настройки партнёров не заполнены:
    main.py работает дальше без этого сценария (клиентский бот из-за партнёров не падает)."""
    try:
        settings.validate_partners()
    except RuntimeError:
        logger.exception("Сценарий «Партнеры - интеграторы» не запущен")
        return False
    repo.init_db()
    repo.unlock_all()
    inbound.register_telegram_handler()
    return True


async def amo_poll_once() -> None:
    new_leads = await asyncio.to_thread(amo.list_leads, settings.partners_stage_new_id)
    for lead in new_leads:
        watchdog.beat("partners_amo")
        if repo.lead_exists(lead["id"]):
            continue
        try:
            data = await asyncio.to_thread(amo.lead_to_data, lead)
            await flow.process_new_lead(data)
        except Exception:
            logger.exception("Партнёр %s: ошибка первого касания", lead["id"])

    on_review = await asyncio.to_thread(amo.list_leads, settings.partners_stage_on_review_id)
    if not repo.get_kv(_KV_REVIEW_BASELINE_DONE):
        # Первый запуск: тем, кто уже стоит на «На проверке», не пишем (решение при запуске).
        flow.mark_on_review_baseline([lead["id"] for lead in on_review])
        repo.set_kv(_KV_REVIEW_BASELINE_DONE, "1")
        return
    for lead in on_review:
        watchdog.beat("partners_amo")
        if repo.get_kv(f"review_notified:{lead['id']}"):
            continue
        try:
            data = await asyncio.to_thread(amo.lead_to_data, lead)
            await flow.notify_on_review(data)
        except Exception:
            logger.exception("Партнёр %s: не удалось написать о проверке задания", lead["id"])


async def _loop(name: str, interval: int, once) -> None:
    while True:
        try:
            await once()
        except Exception:
            logger.exception("Ошибка в цикле %s", name)
        watchdog.beat(name)
        await asyncio.sleep(interval)


async def _recover_once() -> None:
    """Исключение отсюда не должно дойти до gather в main.py — уронило бы и клиентский бот."""
    try:
        await flow.recover_interrupted_leads()
    except Exception:
        logger.exception("Партнёры: не удалось разобрать лиды, прерванные прошлым перезапуском")


def all_loops() -> list:
    """Разовое восстановление прерванных первых касаний + три цикла."""
    return [
        _recover_once(),
        _loop("partners_amo", settings.amocrm_poll_interval_seconds, amo_poll_once),
        _loop("partners_scheduler", settings.scheduler_tick_seconds, flow.scheduler_tick),
        _loop("partners_email", 60, inbound.email_poll_once),
    ]
