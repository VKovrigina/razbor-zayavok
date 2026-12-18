from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import requests

from amo.actions import (
    add_note,
    create_manager_task,
    extract_lead_data,
    move_to_blocked,
    move_to_manual_review,
)
from amo.client import amo_client
from config import settings
from core import state_machine, templates
from cases.amo_retry import amo_with_retries
from db import repository as repo
from db.models import Deal, Status
from reporting import watchdog
from reporting import webhook as report_webhook

logger = logging.getLogger(__name__)

_KV_AUTH_ERROR_REPORTED = "amocrm_auth_error_reported"

# Повторная заявка клиента, пока бот ещё ведёт старую (ждёт ответа), в течение этого окна —
# дубль: старая сделка остаётся рабочей, клиенту повторно не пишем (решено 2026-12-03,
# @marcus3214 получил 3 приветствия за час). Позже окна или если старая уже закрыта — новая
# заявка заменяет старую, как раньше.
_DUPLICATE_MERGE_WINDOW = timedelta(hours=24)
_MERGEABLE_STATUSES = {Status.NEW, Status.AWAITING_REPLY_1, Status.AWAITING_REPLY_2}


def _is_recent_duplicate(old: Deal) -> bool:
    if old.status not in _MERGEABLE_STATUSES:
        return False
    created = datetime.fromisoformat(old.created_at)
    return datetime.now(timezone.utc) - created < _DUPLICATE_MERGE_WINDOW


async def _merge_duplicate(old: Deal, deal_id: int, data: dict) -> None:
    """Новая сделка — дубль старой: локально блокируем новую, описание задачи дописываем в старую
    (попадёт в ТЗ для партнёров), в amoCRM — новая в «Блок» и примечания в обе. Шаги amoCRM
    best-effort: клиенту в любом случае ничего не отправляется."""
    logger.warning(
        "Сделка %s: повторная заявка клиента в течение 24 ч — дубль сделки %s, клиенту не пишем",
        deal_id, old.deal_id,
    )
    repo.block_duplicate(deal_id, old.deal_id)
    new_case = (data["case_text"] or "").strip()
    if new_case and new_case != (old.case_text or "").strip():
        repo.append_case_text(old.deal_id, f"Из повторной заявки: {new_case}")
    steps = (
        (move_to_blocked, (deal_id,), "перевести дубль на этап 'Блок'"),
        (add_note, (deal_id, templates.duplicate_note_for_new(old.deal_id)), "примечание в дубль"),
        (
            add_note,
            (old.deal_id, templates.duplicate_note_for_kept(
                deal_id, data["stack_text"], data["case_text"])),
            "примечание в рабочую сделку",
        ),
    )
    for func, args, what in steps:
        try:
            await amo_with_retries(func, *args)
        except Exception:
            logger.exception("Сделка %s: не удалось %s (дубль сделки %s)", deal_id, what, old.deal_id)


def _lead_tags(lead: dict) -> list[str]:
    tags = (lead.get("_embedded") or {}).get("tags") or []
    return [t["name"] for t in tags if t.get("name")]


async def _handle_partner_tagged(deal_id: int, tags: list[str]) -> None:
    """Сделка пришла сразу с тегом — это название партнёра, на которого её потом повесят (решено
    2026-12-14). Клиенту не пишем; задача Варваре и этап «Ручная проверка». Сделку с тегом не
    сверяем с другими сделками клиента (дубль/замена) — её целиком разбирает Варвара. Шаги
    amoCRM best-effort: клиенту в любом случае ничего не отправляется."""
    logger.info("Сделка %s: пришла с тегом партнёра %s — клиенту не пишем", deal_id, tags)
    repo.block_partner_tagged(deal_id, tags)
    steps = (
        (create_manager_task, (deal_id, templates.task_text_partner_tag(tags)), "поставить задачу Варваре"),
        (move_to_manual_review, (deal_id,), "перевести на этап 'Ручная проверка'"),
    )
    for func, args, what in steps:
        try:
            await amo_with_retries(func, *args)
        except Exception:
            logger.exception("Сделка %s (тег партнёра): не удалось %s", deal_id, what)


async def poll_once() -> None:
    leads = await asyncio.to_thread(
        amo_client.get_leads_in_stage,
        settings.amocrm_pipeline_id,
        settings.amocrm_stage_new_contact_id,
    )
    for lead in leads:
        watchdog.beat("amo_poll")
        deal_id = lead["id"]
        if repo.deal_exists(deal_id):
            continue

        try:
            data = await asyncio.to_thread(extract_lead_data, lead)
        except Exception:
            logger.exception("Не удалось прочитать поля сделки %s", deal_id)
            continue

        partner_tags = _lead_tags(lead)
        if partner_tags:
            repo.create_deal_new(
                deal_id,
                data["contact_id"],
                data["contact_name"],
                data["telegram_username"],
                data["email_address"],
                data["stack_text"],
                data["case_text"],
            )
            await _handle_partner_tagged(deal_id, partner_tags)
            continue

        conflict = repo.find_conflicting_active_deal(
            data["telegram_username"], data["email_address"], exclude_deal_id=deal_id
        )

        if conflict and _is_recent_duplicate(conflict):
            repo.create_deal_new(
                deal_id,
                data["contact_id"],
                data["contact_name"],
                data["telegram_username"],
                data["email_address"],
                data["stack_text"],
                data["case_text"],
            )
            await _merge_duplicate(conflict, deal_id, data)
            continue

        repo.create_deal_new(
            deal_id,
            data["contact_id"],
            data["contact_name"],
            data["telegram_username"],
            data["email_address"],
            data["stack_text"],
            data["case_text"],
        )

        if conflict:
            logger.warning(
                "Сделка %s: клиент уже вёл диалог в сделке %s — блокируем старую, работаем с новой",
                deal_id,
                conflict.deal_id,
            )
            move_ok = False
            try:
                await asyncio.to_thread(move_to_blocked, conflict.deal_id)
                move_ok = True
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось перевести на этап 'Блок' (замена сделкой %s)",
                    conflict.deal_id,
                    deal_id,
                )
            repo.block_superseded(conflict.deal_id, deal_id)
            task_ok = False
            try:
                await asyncio.to_thread(
                    create_manager_task, conflict.deal_id, templates.task_text_superseded(deal_id)
                )
                task_ok = True
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось создать задачу на Варвару (замена сделкой %s)",
                    conflict.deal_id,
                    deal_id,
                )

            if not move_ok and not task_ok:
                # Ни смены этапа, ни задачи — в CRM не осталось вообще никакого следа, что
                # заявка потерялась (P-041 в BACKLOG.md). Единственный оставшийся способ узнать
                # об этом — вебхук.
                try:
                    report_webhook.send_error_notification(
                        str(conflict.deal_id),
                        f"Сделка заменена новой ({deal_id}), но не удалось ни перевести на этап "
                        "'Блок', ни поставить задачу Варваре — в amoCRM нет никакого следа",
                    )
                except Exception:
                    logger.exception(
                        "Сделка %s: не удалось отправить алерт о полном сбое блокировки "
                        "(замена %s)",
                        conflict.deal_id,
                        deal_id,
                    )

        await state_machine.process_new_deal(deal_id)


def _report_auth_error_once() -> None:
    """amoCRM API вернул 401 — токен истёк или отозван (P-015 в BACKLOG.md). Раньше это молча
    оседало в логе на каждый тик поллинга; теперь шлём один алерт в вебхук (не при каждой
    попытке) и сбрасываем флаг, как только поллинг снова станет успешным."""
    if repo.get_kv(_KV_AUTH_ERROR_REPORTED) == "1":
        return
    repo.set_kv(_KV_AUTH_ERROR_REPORTED, "1")
    try:
        report_webhook.send_error_notification(
            "AMOCRM ТОКЕН ИСТЁК",
            "amoCRM API вернул 401 — токен истёк или отозван, новые заявки не подхватываются",
        )
    except Exception:
        logger.exception("Не удалось отправить уведомление об ошибке amoCRM-токена в вебхук")


def _clear_auth_error_flag() -> None:
    if repo.get_kv(_KV_AUTH_ERROR_REPORTED) == "1":
        repo.set_kv(_KV_AUTH_ERROR_REPORTED, "0")


async def poll_loop() -> None:
    while True:
        try:
            await poll_once()
            await asyncio.to_thread(_clear_auth_error_flag)
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 401:
                await asyncio.to_thread(_report_auth_error_once)
            logger.exception("Ошибка в цикле поллинга amoCRM (HTTP %s)", status)
        except Exception:
            logger.exception("Ошибка в цикле поллинга amoCRM")
        watchdog.beat("amo_poll")
        await asyncio.sleep(settings.amocrm_poll_interval_seconds)
