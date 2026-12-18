from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from amo import actions as amo_actions
from cases.amo_retry import amo_with_retries
from classify import client as classify_client
from classify import faq as faq_client
from config import settings
from core import checklist, templates, timeutils
from db import repository as repo
from db.models import Channel, Deal, INACTIVE_STATUSES, ReplyCategory, Status
from email_channel import sender as email_sender
from reporting import watchdog
from reporting import webhook as report_webhook
from telegram_channel import sender as telegram_sender

logger = logging.getLogger(__name__)

# Этапы CRM, на которых бот вправе слать напоминания об отсутствии ответа (см.
# process_scheduler_tick). Если сделку вручную перевели на любой другой этап — напоминания
# останавливаются (см. `_deal_in_reminder_eligible_stage`).
_REMINDER_ELIGIBLE_STAGE_IDS = {
    settings.amocrm_stage_negotiations_id,
    settings.amocrm_stage_silence_id,
    settings.amocrm_stage_clarification_id,
}

# Если сделка занята (напр. шедулер шлёт напоминание, ~15-90с) — не бросаем входящее сообщение
# сразу, а пробуем ещё несколько раз (см. handle_incoming_reply): P-009 в BACKLOG.md.
_LOCK_RETRY_INTERVAL_SECONDS = 15
_LOCK_RETRY_ATTEMPTS = 4  # ~60 секунд суммарного ожидания

# Шаги в handle_incoming_reply, которые обязаны либо зафиксироваться, либо явно разблокировать
# сделку (иначе она виснет заблокированной навсегда, см. P-008/P-038 в BACKLOG.md) — несколько
# попыток на случай мимолётной ошибки SQLite ("database is locked"): repo.escalate,
# log_event входящего, restart_reminder_cycle.
_DB_WRITE_RETRY_ATTEMPTS = 3
_DB_WRITE_RETRY_DELAY_SECONDS = 1

# Сколько раз подряд бот может сам ответить на встречный вопрос клиента (FAQ-ветка), прежде чем
# принудительно эскалировать на Варвару вместо очередного автоответа — защита от бесконечного
# цикла, если клиент постоянно задаёт вопросы из базы знаний (P-020 в BACKLOG.md).
_FAQ_CYCLE_CAP = 5


async def _send_via_channel(deal: Deal, text: str) -> None:
    if deal.channel == Channel.TELEGRAM:
        await telegram_sender.send_reply(deal.telegram_peer_id, text, deal.telegram_username)
    elif deal.channel == Channel.EMAIL:
        subject = f"Re: {settings.email_subject}"
        await asyncio.to_thread(email_sender.send_email_sync, deal.email_address, subject, text)
    else:
        raise RuntimeError(f"Сделка {deal.deal_id}: не задан канал отправки")


async def _send_first_contact(deal_id: int, deal: Deal, text: str) -> tuple[Channel, int | None] | None:
    """Отправляет `text` первым сообщением (Telegram, с fallback на email), логирует и
    возвращает (канал, telegram_peer_id), либо None (и заводит FAILED-задачу на Варвару), если
    ни один канал не сработал. Любая ошибка Telegram (не только известные FloodWait/приватность/
    неверный username) даёт шанс на email-резерв — сделка не должна теряться из-за незнакомого
    типа ошибки Telethon (P-011 в BACKLOG.md)."""
    channel: Channel | None = None
    peer_id: int | None = None

    if deal.telegram_username:
        try:
            peer_id = await telegram_sender.send_first_contact(deal.telegram_username, text)
            channel = Channel.TELEGRAM
        except Exception:
            # Не только TelegramSendError (FloodWait/PeerFlood/приватность/неверный username) —
            # любая другая ошибка Telethon (забаненный/деактивированный аккаунт, сетевой сбой и
            # т.п.) тоже должна давать шанс на email-резерв, а не терять сделку молча (P-011).
            logger.exception("Сделка %s: Telegram недоступен, пробуем email", deal_id)

    if channel is None and deal.email_address:
        try:
            await asyncio.to_thread(
                email_sender.send_email_sync, deal.email_address, settings.email_subject, text
            )
            channel = Channel.EMAIL
        except Exception:
            logger.exception("Сделка %s: отправка email тоже не удалась", deal_id)

    if channel is None:
        repo.mark_failed(deal_id, templates.TASK_TEXT_NO_CHANNEL)
        await asyncio.to_thread(
            amo_actions.create_manager_task, deal_id, templates.TASK_TEXT_NO_CHANNEL
        )
        return None

    repo.log_event(deal_id, "out", channel.value, text)
    return channel, peer_id


async def process_new_deal(deal_id: int) -> None:
    """Первый контакт по сделке, только что попавшей в 'Новый контакт'. Ни один из чеклистов не
    блокирует отправку — оба влияют только на текст того же основного сообщения
    (`core/templates.py: first_message`):
    - `checklist.assess` — если сервисов названо меньше двух или задача не описана (ни проблема,
      ни данные для обработки), перед абзацем согласия на оплату добавляется предупреждение;
    - `checklist.assess_topic` — если по тексту задачи распознана известная тема (ИИ-агент/бот,
      Tilda+iiko, Яндекс Метрика, бот в Максе) с недостающими деталями, эти вопросы заменяют
      закрывающий вопрос "Хотите что-то добавить?".

    Сразу после отправки сделка переводится на этап 'Первичные переговоры' — независимо от того,
    ответит клиент или нет (не дожидаемся ответа, в отличие от предыдущей версии сценария).

    Подготовка сообщения (чек-листы + шаблон, до попытки отправки) обёрнута в try/except: сбой
    здесь означает, что клиенту ТОЧНО ничего не ушло (в отличие от сбоя после отправки), поэтому
    безопасно сразу пометить сделку FAILED и завести задачу Варваре — иначе сделка осталась бы в
    `NEW` навсегда, никем не подхватываемая повторно (P-016 в BACKLOG.md, реализовался как P-036).

    Сразу после `set_awaiting_first_sent` на сделку ставится тег канала связи ('ТГ'/'Почта',
    `amo_actions.set_channel_tag`) — сам этот проект его не читает, это подготовка для соседнего
    проекта "Выдача кейсов к группу", которому нужен фактический канал при передаче контакта
    клиента партнёру. Канал дальше не меняется до конца жизни сделки, так что момент верный.

    Если `checklist.mentions_messaging_work(case_text)` находит в задаче работу с сообщениями
    (ИИ-агент, автообработка отзывов, пересылка между системами) — обычный закрывающий вопрос в
    первом сообщении заменяется на нейтральную фразу (`templates.MESSAGING_TARIFF_CLOSING_NOTE`),
    а сразу вторым ОТДЕЛЬНЫМ сообщением уходит предупреждение о тарифе на 'операции'
    (`templates.MESSAGING_TARIFF_WARNING`, со своим закрывающим вопросом). Сделка помечается
    флагом `messaging_tariff_flagged` и тегом 'Месседжинг' (`amo_actions.set_messaging_tariff_tag`)
    — флаг читает `handle_incoming_reply`, чтобы завести доп. задачу Варваре по ответу клиента
    (P-052 в BACKLOG.md). То же самое (без второго сообщения этой функции) может произойти позже,
    если клиент упомянет это только в переписке — см. `handle_incoming_reply`."""
    deal = repo.get_deal(deal_id)
    if deal is None:
        return

    try:
        missing = await asyncio.to_thread(checklist.assess, deal.stack_text, deal.case_text)
        topic_questions = await asyncio.to_thread(checklist.assess_topic, deal.stack_text, deal.case_text)
        messaging_flagged = await asyncio.to_thread(
            checklist.mentions_messaging_work, deal.case_text
        )
        text = templates.first_message(
            deal.contact_name,
            deal.stack_text,
            deal.case_text,
            missing,
            topic_questions,
            closing_question_override=(
                templates.MESSAGING_TARIFF_CLOSING_NOTE if messaging_flagged else None
            ),
        )
    except Exception:
        logger.exception("Сделка %s: не удалось подготовить первое сообщение", deal_id)
        repo.mark_failed(deal_id, templates.TASK_TEXT_PREP_FAILED)
        try:
            await asyncio.to_thread(
                amo_actions.create_manager_task, deal_id, templates.TASK_TEXT_PREP_FAILED
            )
        except Exception:
            logger.exception("Сделка %s: не удалось создать задачу на Варвару", deal_id)
        return

    if not await _still_in_new_contact(deal_id):
        return

    sent = await _send_first_contact(deal_id, deal, text)
    if sent is None:
        return

    channel, peer_id = sent
    await _finish_first_contact(deal_id, channel, peer_id, messaging_flagged)


async def _still_in_new_contact(deal_id: int) -> bool:
    """Перепроверка этапа прямо перед первым сообщением. Опрос amoCRM разбирает снимок списка
    сделок по очереди (антибан-пауза до 3 мин на сделку), и при медленной сети до сделки доходит
    через десятки минут — за это время Варвара могла её объединить, удалить или перевести дальше
    (2026-11-12, @nat_sharova: повторное первое сообщение после согласия клиентки и взятия кейса
    партнёром, этап «Взят партнёром» затёрт). Такую сделку бот больше не ведёт (`BLOCKED`), клиенту
    ничего не пишет. Если amoCRM не ответил — отправляем как раньше, чтобы заявки не застревали."""
    try:
        status_id = await asyncio.to_thread(amo_actions.get_lead_status_id, deal_id)
    except Exception:
        logger.warning(
            "Сделка %s: не удалось перепроверить этап перед первым сообщением — отправляем",
            deal_id, exc_info=True,
        )
        return True
    if status_id == settings.amocrm_stage_new_contact_id:
        return True
    logger.warning(
        "Сделка %s: уже не на этапе «Новый контакт» (этап %s; None — удалена/объединена) — "
        "первое сообщение не отправляем, бот сделку не ведёт",
        deal_id, status_id,
    )
    repo.escalate(deal_id, Status.BLOCKED)
    return False


async def _finish_first_contact(
    deal_id: int, channel: Channel, peer_id: int | None, messaging_flagged: bool
) -> None:
    """Всё, что идёт после отправки первого сообщения: этап, статус ожидания, тег канала,
    предупреждение о тарифе. Общая часть для process_new_deal и recover_new_deals — предупреждение
    не уходит повторно, если уже есть в журнале."""
    try:
        await asyncio.to_thread(amo_actions.move_to_negotiations, deal_id)
    except Exception:
        logger.exception("Сделка %s: не удалось перевести на этап 'Первичные переговоры'", deal_id)

    next_action_at = timeutils.next_reminder_at_iso()
    repo.set_awaiting_first_sent(deal_id, channel.value, peer_id, next_action_at)

    try:
        # С повторами: add_lead_tag идемпотентен, а без тега процесс кейсов не сможет передать
        # контакт партнёру (2026-11-19, сделка 40454929 — один таймаут amoCRM, тега нет).
        await amo_with_retries(amo_actions.set_channel_tag, deal_id, channel.value)
    except Exception:
        logger.exception("Сделка %s: не удалось поставить тег канала (%s)", deal_id, channel.value)

    if messaging_flagged:
        try:
            repo.set_messaging_tariff_flagged(deal_id, True)
        except Exception:
            logger.exception("Сделка %s: не удалось сохранить флаг тарифа на сообщения", deal_id)
        try:
            await asyncio.to_thread(amo_actions.set_messaging_tariff_tag, deal_id)
        except Exception:
            logger.exception("Сделка %s: не удалось поставить тег 'Месседжинг'", deal_id)
        try:
            if repo.has_outgoing_text(deal_id, templates.MESSAGING_TARIFF_WARNING):
                return
            fresh_deal = repo.get_deal(deal_id)  # канал/peer_id теперь сохранены
            await _send_via_channel(fresh_deal, templates.MESSAGING_TARIFF_WARNING)
            repo.log_event(
                deal_id, "out", fresh_deal.channel.value, templates.MESSAGING_TARIFF_WARNING
            )
        except Exception:
            logger.exception(
                "Сделка %s: не удалось отправить предупреждение о тарифе на сообщения", deal_id
            )


async def recover_new_deals(stuck: list[Deal] | None = None) -> None:
    """При старте main.py: сделки, оставшиеся в NEW, — процесс оборвался посреди первого контакта
    (до 3 мин антибан-паузы перед отправкой), а опрос amoCRM записанные сделки пропускает, так что
    без этого они висели бы вечно (39659939 — с 24.07).
    - Исходящих нет — клиенту ничего не ушло: обычный process_new_deal.
    - Исходящее есть — сообщение ушло, но статус не сохранён: повторно не шлём, доделываем шаги
      после отправки (_finish_first_contact). Для Telegram peer_id находим заново по username;
      не нашёлся — FAILED и задача Варваре.

    `stuck` — снимок NEW-сделок, сделанный ДО запуска опроса amoCRM (см. main.py): опрос сам
    создаёт свежие NEW-сделки и обрабатывает их, их здесь трогать нельзя — иначе двойное первое
    сообщение."""
    for deal in (repo.list_new_deals() if stuck is None else stuck):
        deal_id = deal.deal_id
        try:
            sent_channel = repo.get_first_outgoing_channel(deal_id)
            if sent_channel is None:
                logger.warning("Сделка %s: осталась в NEW без отправки — обрабатываю заново", deal_id)
                await process_new_deal(deal_id)
                continue

            logger.warning("Сделка %s: первое сообщение ушло, но статус не сохранён — доделываю шаги", deal_id)
            channel = Channel(sent_channel)
            peer_id = None
            if channel == Channel.TELEGRAM:
                try:
                    peer_id = await telegram_sender.resolve_peer_id(deal.telegram_username)
                except Exception:
                    logger.exception("Сделка %s: не удалось найти Telegram-id клиента", deal_id)
                    repo.mark_failed(deal_id, templates.TASK_TEXT_FIRST_CONTACT_UNCONFIRMED)
                    try:
                        await asyncio.to_thread(
                            amo_actions.create_manager_task, deal_id, templates.TASK_TEXT_FIRST_CONTACT_UNCONFIRMED
                        )
                    except Exception:
                        logger.exception("Сделка %s: не удалось создать задачу на Варвару", deal_id)
                    continue
            try:
                messaging_flagged = await asyncio.to_thread(checklist.mentions_messaging_work, deal.case_text)
            except Exception:
                logger.exception("Сделка %s: не удалось проверить работу с сообщениями", deal_id)
                messaging_flagged = False
            await _finish_first_contact(deal_id, channel, peer_id, messaging_flagged)
        except Exception:
            logger.exception("Сделка %s: не удалось восстановить сделку из NEW", deal_id)


def list_missing_tariff_warnings() -> list[Deal]:
    """Снимок для recover_missing_tariff_warnings — берётся в main.py ДО запуска опроса amoCRM."""
    return repo.list_deals_missing_tariff_warning(
        templates.MESSAGING_TARIFF_CLOSING_NOTE, templates.MESSAGING_TARIFF_WARNING
    )


async def recover_missing_tariff_warnings(snapshot: list[Deal] | None = None) -> None:
    """При старте main.py: первое сообщение обещало «отдельным сообщением пришлю информацию про
    тариф», но процесс оборвался до второго сообщения (2026-12-17, сделка 40589137 — перезапуск
    через 17 с после первого сообщения, клиент согласился, не зная про тариф). Досылаем, только
    пока клиент не ответил и сделка ждёт ответа на первое сообщение (AWAITING_REPLY_1).

    `snapshot` — сделки на момент старта (до опроса amoCRM): свежие сделки этого запуска ведёт
    _finish_first_contact, их здесь трогать нельзя — иначе двойное предупреждение."""
    for stale in (list_missing_tariff_warnings() if snapshot is None else snapshot):
        deal_id = stale.deal_id
        if not repo.try_lock(deal_id):
            continue
        try:
            # Перепроверка после лока: за это время мог прийти ответ клиента.
            still_missing = {d.deal_id for d in list_missing_tariff_warnings()}
            if deal_id not in still_missing:
                continue
            deal = repo.get_deal(deal_id)
            logger.warning("Сделка %s: досылаю обещанное сообщение о тарифе после перезапуска", deal_id)
            await _send_via_channel(deal, templates.MESSAGING_TARIFF_WARNING)
            repo.log_event(deal_id, "out", deal.channel.value, templates.MESSAGING_TARIFF_WARNING)
        except Exception:
            logger.exception("Сделка %s: не удалось дослать сообщение о тарифе", deal_id)
        finally:
            repo.unlock(deal_id)


def _deal_in_reminder_eligible_stage(deal_id: int) -> bool:
    status_id = amo_actions.get_lead_status_id(deal_id)
    return status_id in _REMINDER_ELIGIBLE_STAGE_IDS


def _deal_taken_by_partner(deal_id: int) -> bool:
    """Партнёр уже забрал сделку в работу (этап 'взят партнёром', см. проект "Выдача кейсов к
    группу") — дальше клиента ведёт партнёр в отдельном чате, бот полностью замолкает даже для
    вопросов, на которые знает ответ (P-056 в BACKLOG.md)."""
    status_id = amo_actions.get_lead_status_id(deal_id)
    return status_id == settings.amocrm_stage_taken_by_partner_id


async def _escalate_with_retries(deal_id: int, new_status: Status) -> bool:
    """`repo.escalate` — единственный шаг классификации ответа, который обязан зафиксироваться
    (см. P-008 в BACKLOG.md): вызывается ДО побочных эффектов (примечание/ответ клиенту/смена
    этапа/задача Варваре), поэтому если он так и не пройдёт после нескольких попыток — ничего
    из побочных эффектов ещё не произошло и можно безопасно отменить обработку без риска дублей."""
    for attempt in range(1, _DB_WRITE_RETRY_ATTEMPTS + 1):
        try:
            repo.escalate(deal_id, new_status)
            return True
        except Exception:
            logger.exception(
                "Сделка %s: попытка %s/%s зафиксировать эскалацию (%s) не удалась",
                deal_id,
                attempt,
                _DB_WRITE_RETRY_ATTEMPTS,
                new_status,
            )
            if attempt < _DB_WRITE_RETRY_ATTEMPTS:
                await asyncio.sleep(_DB_WRITE_RETRY_DELAY_SECONDS)
    return False


async def _log_event_with_retries(deal_id: int, direction: str, channel: str | None, text: str) -> bool:
    """Как и `repo.escalate` — обязан либо зафиксироваться, либо дать вызывающей стороне явно
    разблокировать сделку, а не оставить её занятой навсегда (P-038 в BACKLOG.md)."""
    for attempt in range(1, _DB_WRITE_RETRY_ATTEMPTS + 1):
        try:
            repo.log_event(deal_id, direction, channel, text)
            return True
        except Exception:
            logger.exception(
                "Сделка %s: попытка %s/%s записать событие (%s) не удалась",
                deal_id,
                attempt,
                _DB_WRITE_RETRY_ATTEMPTS,
                direction,
            )
            if attempt < _DB_WRITE_RETRY_ATTEMPTS:
                await asyncio.sleep(_DB_WRITE_RETRY_DELAY_SECONDS)
    return False


async def _restart_reminder_cycle_with_retries(deal_id: int, next_action_at: str) -> int | None:
    """Как и `repo.escalate` — обязан либо зафиксироваться, либо дать вызывающей стороне явно
    разблокировать сделку (P-038 в BACKLOG.md). Возвращает `faq_cycle_count` либо `None` при
    исчерпании попыток."""
    for attempt in range(1, _DB_WRITE_RETRY_ATTEMPTS + 1):
        try:
            return repo.restart_reminder_cycle(deal_id, next_action_at)
        except Exception:
            logger.exception(
                "Сделка %s: попытка %s/%s зафиксировать restart_reminder_cycle не удалась",
                deal_id,
                attempt,
                _DB_WRITE_RETRY_ATTEMPTS,
            )
            if attempt < _DB_WRITE_RETRY_ATTEMPTS:
                await asyncio.sleep(_DB_WRITE_RETRY_DELAY_SECONDS)
    return None


async def _increment_faq_cycle_count_with_retries(deal_id: int) -> int | None:
    """Инкремент `faq_cycle_count` БЕЗ снятия лока (см. `repo.increment_faq_cycle_count`) —
    нужно узнать новое значение ДО решения, продолжать ли цикл или эскалировать, не отпуская
    лок раньше времени (P-039 в BACKLOG.md)."""
    for attempt in range(1, _DB_WRITE_RETRY_ATTEMPTS + 1):
        try:
            return repo.increment_faq_cycle_count(deal_id)
        except Exception:
            logger.exception(
                "Сделка %s: попытка %s/%s зафиксировать инкремент FAQ-цикла не удалась",
                deal_id,
                attempt,
                _DB_WRITE_RETRY_ATTEMPTS,
            )
            if attempt < _DB_WRITE_RETRY_ATTEMPTS:
                await asyncio.sleep(_DB_WRITE_RETRY_DELAY_SECONDS)
    return None


async def _resume_awaiting_reply_with_retries(deal_id: int, next_action_at: str) -> bool:
    """Снимает лок и планирует следующее ожидание (см. `repo.resume_awaiting_reply`) — вызывать
    ТОЛЬКО когда уже решено, что цикл продолжается (cap не достигнут), иначе лок снимается раньше
    времени и конкурентный `handle_incoming_reply` может стартовать дублирующий цикл, пока
    эскалация ещё не подтверждена (P-039 в BACKLOG.md)."""
    for attempt in range(1, _DB_WRITE_RETRY_ATTEMPTS + 1):
        try:
            repo.resume_awaiting_reply(deal_id, next_action_at)
            return True
        except Exception:
            logger.exception(
                "Сделка %s: попытка %s/%s зафиксировать продолжение FAQ-цикла не удалась",
                deal_id,
                attempt,
                _DB_WRITE_RETRY_ATTEMPTS,
            )
            if attempt < _DB_WRITE_RETRY_ATTEMPTS:
                await asyncio.sleep(_DB_WRITE_RETRY_DELAY_SECONDS)
    return False


async def process_scheduler_tick() -> None:
    """Вызывается периодически: рассылает напоминание №1 / закрывающее сообщение тем, у кого
    подошло время, согласно `next_action_at`. Та же цепочка обслуживает и ожидание ответа на
    первое сообщение (этап 'Первичные переговоры'), и ожидание ответа на уточняющий вопрос бота
    на этапе 'Уточнение ТЗ' (см. handle_incoming_reply: restart_reminder_cycle) — оба случая
    неотличимы для шедулера, статус в локальной БД один и тот же."""
    now = timeutils.to_iso(timeutils.utcnow())
    for stale in repo.list_due_rows(now):
        watchdog.beat("scheduler")
        deal_id = stale.deal_id
        if not repo.try_lock(deal_id):
            continue
        try:
            # Перечитываем сделку заново после лока: за время между выборкой due-строк и локом
            # мог прийти ответ клиента (handle_incoming_reply уже мог изменить статус и снять
            # next_action_at) — не шлём напоминание, если это произошло.
            deal = repo.get_deal(deal_id)
            if deal is None:
                repo.unlock(deal_id)
                continue
            if deal.status not in (Status.AWAITING_REPLY_1, Status.AWAITING_REPLY_2):
                repo.unlock(deal_id)
                continue
            if deal.next_action_at is None or deal.next_action_at > now:
                repo.unlock(deal_id)
                continue

            if not await asyncio.to_thread(_deal_in_reminder_eligible_stage, deal_id):
                repo.stop_reminders(deal_id)
                continue

            if deal.status == Status.AWAITING_REPLY_1:
                await _send_via_channel(deal, templates.REMINDER_1)
                repo.log_event(deal_id, "out", deal.channel.value, templates.REMINDER_1)
                try:
                    await asyncio.to_thread(amo_actions.move_to_silence, deal_id)
                except Exception:
                    logger.exception("Сделка %s: не удалось перевести на этап 'Молчание'", deal_id)
                repo.advance_to_reminder2(deal_id, timeutils.next_reminder_at_iso())
            else:  # AWAITING_REPLY_2
                await _send_via_channel(deal, templates.CLOSING_NO_REPLY)
                repo.log_event(deal_id, "out", deal.channel.value, templates.CLOSING_NO_REPLY)
                # Сообщение уже ушло — сбой amoCRM не должен откатывать сделку в ожидание, иначе
                # через час клиент получит закрытие повторно (2026-11-26, сделка 40445463).
                try:
                    await amo_with_retries(amo_actions.move_to_blocked, deal_id)
                except Exception:
                    logger.exception("Сделка %s: не удалось перевести на этап 'Блок'", deal_id)
                repo.close_no_reply(deal_id)
        except Exception:
            logger.exception("Сделка %s: ошибка при обработке due-строки шедулера", deal_id)
            retry_at = timeutils.to_iso(timeutils.utcnow() + timedelta(hours=1))
            repo.reschedule(deal_id, retry_at)


async def _answer_faq_after_positive(deal_id: int, deal: Deal, text: str) -> None:
    """Клиент уже согласился (сделка в `ESCALATED_POSITIVE`, ТЗ собрано и передано), но продолжает
    писать вопросы. Бот по-прежнему может ответить по базе знаний — но БЕЗ закрывающего вопроса
    про передачу кейса на оценку (кейс уже передан) и БЕЗ новой задачи Варваре (человек уже в
    курсе, задача `TASK_TEXT_FINALIZE_SPEC` уже стоит). Если вопрос не нашёлся в базе — бот молчит
    (та же логика, что для ambiguous без совпадения в `handle_incoming_reply`, P-055) — отвечает
    только на вопросы, которые реально знает через FAQ. Продуктовое решение, см. Логика ИИ агента.md.

    Лок берётся однократно, без ретраев (в отличие от основного пути) — это необязательная
    любезность поверх уже завершённого сценария, не стоит того, чтобы держать клиента в очереди
    на повторные попытки; если сделка занята — просто пропускаем этот вопрос."""
    if not repo.try_lock(deal_id):
        return

    try:
        repo.log_event(deal_id, "in", deal.channel.value if deal.channel else None, text)

        faq_id = None
        try:
            faq_id = await asyncio.to_thread(faq_client.match_faq_sync, text, deal.case_text)
        except Exception:
            logger.exception(
                "Сделка %s: подбор ответа из базы знаний (после согласия клиента) не удался",
                deal_id,
            )

        if faq_id:
            reply_text = faq_client.get_answer(faq_id)
            try:
                await _send_via_channel(deal, reply_text)
                repo.log_event(deal_id, "out", deal.channel.value, reply_text)
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось отправить ответ клиенту после согласия", deal_id
                )
    finally:
        repo.unlock(deal_id)


async def handle_incoming_reply(deal_id: int, text: str, channel: Channel) -> None:
    """Входящее сообщение от клиента (Telegram или email). Любой ответ переводит сделку на этап
    'Уточнение ТЗ' и классифицируется на positive/negative/ambiguous.

    Positive/negative, а также ambiguous без совпадения в базе знаний — сразу переводятся на этап
    'Ручная проверка' и на Варвару ставится задача (после этого бот больше не реагирует на
    сообщения по этой сделке, см. INACTIVE_STATUSES). Ambiguous без совпадения в базе — бот
    клиенту НЕ отвечает вовсе (реагирует только на вопросы, которые реально знает через FAQ,
    P-055 в BACKLOG.md); эскалация и задача Варваре при этом происходят как обычно. Если ответ
    positive — перед переводом в
    сделку добавляется примечание с собранным ТЗ И записывается то же самое в custom-поле
    «Полное ТЗ» (см. `core/templates.py: spec_note`, `amo_actions.set_full_spec_field`) — поле
    читает соседний проект "Выдача кейсов к группу" при публикации кейса партнёрам. Ответ клиента
    добавляется строкой "Дополнение: ..." только если `checklist.describes_addition_to_case`
    решит, что это содержательное уточнение, а не голое согласие ("да"/"жду"/"хорошо").

    Перед эскалацией positive-ответа ТЗ (стек + текст задачи, с учётом возможного "Дополнение: ...")
    повторно проверяется тем же `checklist.assess`, что и в первом сообщении (core/templates.py:
    first_message). Если пробелы остались и бот ещё ни разу не переспрашивал по этой сделке
    (`deal.clarification_asked`) — вместо эскалации клиенту уходит уточняющий вопрос
    (`templates.clarify_missing_data_question`), сделка возвращается в ожидание ответа (без
    эскалации, без задачи Варваре). Не более одного раза за сделку — если клиент снова ответит
    "да" без деталей, кейс эскалируется и публикуется как есть, чтобы не зависнуть навсегда.

    `repo.escalate` (см. `_escalate_with_retries`) вызывается ДО этих побочных эффектов, не после
    — если зафиксировать эскалацию так и не удастся, ничего из побочных эффектов ещё не произошло,
    и сделку можно безопасно разблокировать без риска дублей при следующей попытке (P-008 в
    BACKLOG.md).

    Ambiguous С совпадением в базе знаний — бот отвечает сам (ответ + закрывающий вопрос про
    передачу кейса на оценку, `templates.faq_answer_with_followup`) и остаётся ждать реакции
    клиента (`repo.resume_awaiting_reply`, та же цепочка напоминаний, что после первого
    сообщения). На КАЖДЫЙ такой автоответ ставится задача Варваре (человек в курсе, что бот
    ответил сам) — но полной эскалации (перевод на 'Ручная проверка') пока нет: следующий ответ
    клиента снова проходит через эту функцию (содержательный ответ → positive/negative → обычная
    эскалация ниже; ещё один вопрос из базы знаний → снова эта ветка). После `_FAQ_CYCLE_CAP`
    подряд отвеченных вопросов по одной сделке — принудительная полная эскалация вместо
    очередного автоответа (P-020 в BACKLOG.md). Счётчик (`repo.increment_faq_cycle_count`)
    инкрементируется и проверяется на cap ДО снятия лока со сделки — лок снимается либо через
    `resume_awaiting_reply` (цикл продолжается), либо через эскалацию ниже (cap достигнут); между
    этими двумя решениями сделка остаётся залоченной, иначе конкурентный вызов этой функции по
    той же сделке мог бы стартовать дублирующий цикл, пока эскалация ещё не подтверждена (P-039
    в BACKLOG.md). Если отправить автоответ не удалось — это
    равносильно "ответа в базе нет": обычная эскалация БЕЗ ответа клиенту (`reply_text=None`),
    `restart_reminder_cycle` не вызывается (P-019 в BACKLOG.md).

    Если сделка занята (напр. шедулер шлёт напоминание) — не бросаем сообщение сразу, а пробуем
    получить блокировку ещё `_LOCK_RETRY_ATTEMPTS` раз с паузой `_LOCK_RETRY_INTERVAL_SECONDS`
    (~60 секунд суммарно); если так и не удалось — логируем предупреждение с текстом сообщения
    и выходим (P-009 в BACKLOG.md).

    `ESCALATED_POSITIVE` — исключение среди `INACTIVE_STATUSES`: клиент уже согласился, ТЗ собрано
    и передано, но он может продолжать задавать вопросы. Такие сообщения не доходят до классификации
    и полного цикла выше — см. `_answer_faq_after_positive` (без закрывающего вопроса про оценку
    кейса — он уже передан, и без новой задачи Варваре — человек уже в курсе). Исключение из
    исключения (добавлено 2026-07-29, P-056): если сделка уже на этапе 'взят партнёром'
    (`_deal_taken_by_partner`, реальный статус в amoCRM, не локальный) — партнёр уже ведёт клиента
    сам, и бот полностью замолкает — ни автоответа по базе знаний, ни задачи, вообще никакой
    реакции на входящее сообщение.

    Если сделка ещё НЕ помечена флагом `messaging_tariff_flagged` (см. `process_new_deal`), а
    текущее входящее сообщение упоминает работу с сообщениями (`checklist.mentions_messaging_work`)
    — это "позднее упоминание" (P-052 в BACKLOG.md): бот шлёт то же предупреждение о тарифе
    (`templates.MESSAGING_TARIFF_WARNING`) отдельным сообщением, ставит флаг+тег 'Месседжинг' и
    перезапускает цикл ожидания (`restart_reminder_cycle`, как в FAQ-ветке) — ТЕКУЩЕЕ сообщение НЕ
    классифицируется как positive/negative/ambiguous, бот ждёт отдельный ответ именно на вопрос про
    тариф. Флаг гарантирует, что это срабатывает не более одного раза за сделку.

    Если сделка ПОМЕЧЕНА флагом (при создании или после позднего упоминания) — при классификации
    ответа как positive/negative заводится ДОПОЛНИТЕЛЬНАЯ задача Варваре (`templates.
    TASK_TEXT_MESSAGING_POSITIVE`/`TASK_TEXT_MESSAGING_NEGATIVE`) в дополнение к обычной задаче.
    При negative-ответе клиенту при этом уходит не обычный `REPLY_NEGATIVE`, а более мягкий
    `templates.REPLY_MESSAGING_NEGATIVE` ("Поняла вас, спасибо за ответ...") — это отказ конкретно
    от условий тарифа на сообщения, а не общий негатив по заявке. Остальная эскалация (примечание/
    этап/обычная задача) не меняется."""
    deal = repo.get_deal(deal_id)
    if deal is None:
        return
    if deal.status in INACTIVE_STATUSES:
        if deal.status == Status.ESCALATED_POSITIVE:
            taken_by_partner = await asyncio.to_thread(_deal_taken_by_partner, deal_id)
            if not taken_by_partner:
                await _answer_faq_after_positive(deal_id, deal, text)
        return  # уже эскалировано/заблокировано/провалено — полный цикл бота дальше не идёт

    if not repo.try_lock(deal_id):
        for _ in range(_LOCK_RETRY_ATTEMPTS):
            await asyncio.sleep(_LOCK_RETRY_INTERVAL_SECONDS)
            if repo.try_lock(deal_id):
                break
        else:
            logger.warning(
                "Сделка %s: не удалось получить блокировку за ~%s сек — входящее сообщение "
                "потеряно: %r",
                deal_id,
                _LOCK_RETRY_ATTEMPTS * _LOCK_RETRY_INTERVAL_SECONDS,
                text[:200],
            )
            return

    try:
        await _handle_locked_reply(deal_id, deal, text, channel)
    except Exception:
        # Страховка (пункт 5 аудита 2026-10-28): любая непредвиденная ошибка после взятия блокировки
        # раньше бросала сделку заблокированной, а ответ клиента — необработанным, без алерта.
        logger.exception("Сделка %s: не удалось обработать ответ клиента", deal_id)
        repo.unlock(deal_id)
        try:
            await asyncio.to_thread(
                report_webhook.send_error_notification,
                marker=str(deal_id),
                message=f"Не удалось обработать ответ клиента — разберите вручную: {text[:200]}",
            )
        except Exception:
            logger.exception("Сделка %s: не удалось отправить алерт о необработанном ответе", deal_id)


async def _handle_locked_reply(deal_id: int, deal: Deal, text: str, channel: Channel) -> None:
    """Обработка ответа клиента после взятия блокировки (см. handle_incoming_reply)."""
    if not await _log_event_with_retries(deal_id, "in", channel.value, text):
        logger.warning(
            "Сделка %s: не удалось зафиксировать входящее сообщение — сделка разблокирована для "
            "повторной попытки: %r",
            deal_id,
            text[:200],
        )
        repo.unlock(deal_id)
        return

    try:
        await asyncio.to_thread(amo_actions.move_to_clarification, deal_id)
    except Exception:
        logger.exception("Сделка %s: не удалось перевести на этап 'Уточнение ТЗ'", deal_id)

    if not deal.messaging_tariff_flagged:
        try:
            messaging_flagged_now = await asyncio.to_thread(
                checklist.mentions_messaging_work, text
            )
        except Exception:
            logger.exception(
                "Сделка %s: не удалось проверить упоминание работы с сообщениями", deal_id
            )
            messaging_flagged_now = False

        if messaging_flagged_now:
            try:
                repo.set_messaging_tariff_flagged(deal_id, True)
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось сохранить флаг тарифа на сообщения", deal_id
                )
            try:
                await asyncio.to_thread(amo_actions.set_messaging_tariff_tag, deal_id)
            except Exception:
                logger.exception("Сделка %s: не удалось поставить тег 'Месседжинг'", deal_id)
            try:
                await _send_via_channel(deal, templates.MESSAGING_TARIFF_WARNING)
                repo.log_event(
                    deal_id, "out", deal.channel.value, templates.MESSAGING_TARIFF_WARNING
                )
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось отправить предупреждение о тарифе на сообщения",
                    deal_id,
                )

            cycle_count = await _restart_reminder_cycle_with_retries(
                deal_id, timeutils.next_reminder_at_iso()
            )
            if cycle_count is None:
                logger.warning(
                    "Сделка %s: не удалось зафиксировать restart_reminder_cycle после позднего "
                    "предупреждения о тарифе — сделка разблокирована для повторной попытки",
                    deal_id,
                )
            repo.unlock(deal_id)
            return

    try:
        last_bot_message = repo.get_last_outgoing_text(deal_id)
        category = await asyncio.to_thread(
            classify_client.classify_sync, text, deal.case_text, last_bot_message
        )
    except Exception:
        logger.exception("Сделка %s: классификация ответа не удалась, считаем ambiguous", deal_id)
        category = ReplyCategory.AMBIGUOUS

    if category == ReplyCategory.POSITIVE:
        # Вызовы Claude — в фоновом потоке (иначе до ~3 мин стоит весь бот) и с безопасным
        # результатом при сбое (решено 2026-10-28): клиент уже согласился, держать его нельзя.
        try:
            is_addition = await asyncio.to_thread(checklist.describes_addition_to_case, text)
        except Exception:
            logger.exception("Сделка %s: Claude не ответил, есть ли дополнение — дописываю ответ", deal_id)
            is_addition = True  # лишнее «да» в ТЗ лучше, чем потерянные детали задачи
        if is_addition:
            case_with_addition = f"{deal.case_text or ''}\n\nДополнение: {text}".strip()
        else:
            case_with_addition = deal.case_text or ""

        try:
            missing = await asyncio.to_thread(checklist.assess, deal.stack_text, case_with_addition)
        except Exception:
            logger.exception("Сделка %s: Claude не ответил, полное ли ТЗ — передаю как есть", deal_id)
            missing = []
        if missing and not deal.clarification_asked:
            # Клиент согласился, но ТЗ всё ещё неполное (тот же checklist, что в первом
            # сообщении) — переспрашиваем один раз перед передачей партнёрам, вместо немедленной
            # эскалации с дырами в задаче. Не более одного раза за сделку (clarification_asked),
            # чтобы не зациклиться, если клиент так и не даст деталей — тогда эскалируем как есть.
            try:
                repo.set_clarification_asked(deal_id, True)
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось сохранить флаг запроса уточнения", deal_id
                )
            question_text = templates.clarify_missing_data_question(missing)
            try:
                await _send_via_channel(deal, question_text)
                repo.log_event(deal_id, "out", deal.channel.value, question_text)
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось отправить уточняющий вопрос по недостающим данным",
                    deal_id,
                )
            if not await _resume_awaiting_reply_with_retries(
                deal_id, timeutils.next_reminder_at_iso()
            ):
                logger.warning(
                    "Сделка %s: не удалось зафиксировать продолжение ожидания после запроса "
                    "уточнения — сделка разблокирована для повторной попытки",
                    deal_id,
                )
                repo.unlock(deal_id)
            return

        reply_text = templates.REPLY_POSITIVE
        task_text = templates.TASK_TEXT_FINALIZE_SPEC
        new_status = Status.ESCALATED_POSITIVE
    elif category == ReplyCategory.NEGATIVE:
        reply_text = (
            templates.REPLY_MESSAGING_NEGATIVE
            if deal.messaging_tariff_flagged
            else templates.REPLY_NEGATIVE
        )
        task_text = templates.TASK_TEXT_NEGATIVE_CLIENT
        new_status = Status.ESCALATED_NEGATIVE
    elif category == ReplyCategory.NOT_RELEVANT:
        reply_text = templates.REPLY_NOT_RELEVANT
        task_text = templates.TASK_TEXT_NOT_RELEVANT
        new_status = Status.CLOSED_NOT_RELEVANT
    else:
        faq_id = None
        try:
            faq_id = await asyncio.to_thread(faq_client.match_faq_sync, text, deal.case_text)
        except Exception:
            logger.exception("Сделка %s: подбор ответа из базы знаний не удался", deal_id)

        faq_answer_sent = False
        faq_answer = None
        if faq_id:
            faq_answer = faq_client.get_answer(faq_id)
            combined_text = templates.faq_answer_with_followup(faq_answer)
            try:
                await _send_via_channel(deal, combined_text)
                faq_answer_sent = True
            except Exception:
                logger.exception("Сделка %s: не удалось отправить ответ из базы знаний", deal_id)

            if faq_answer_sent:
                # Запись в лог — отдельно от факта доставки (P-040 в BACKLOG.md): сообщение уже
                # реально ушло клиенту, сбой log_event не должен превращать это в "ответа не было"
                # (неверный текст задачи Варваре, повторная попытка ответить тем же вопросом).
                try:
                    repo.log_event(deal_id, "out", deal.channel.value, combined_text)
                except Exception:
                    logger.exception(
                        "Сделка %s: ответ из базы знаний отправлен, но не залогирован", deal_id
                    )

        if faq_answer_sent:
            # Задача Варваре на КАЖДЫЙ автоответ — человек в курсе, что бот ответил сам (продуктовое
            # решение, см. Логика ИИ агента.md).
            try:
                await asyncio.to_thread(
                    amo_actions.create_manager_task, deal_id,
                    templates.task_text_faq_answered(text, faq_answer),
                )
            except Exception:
                logger.exception(
                    "Сделка %s: не удалось создать задачу Варваре по авто-ответу FAQ", deal_id
                )

            # P-039 в BACKLOG.md: инкремент счётчика и снятие лока разделены — лок остаётся, пока
            # не решено, продолжаем цикл или эскалируем. Раньше одна restart_reminder_cycle сразу
            # снимала лок ДО проверки cap — окно между этим и последующей эскалацией позволяло
            # конкурентному handle_incoming_reply стартовать дублирующий цикл на той же сделке.
            cycle_count = await _increment_faq_cycle_count_with_retries(deal_id)
            if cycle_count is None:
                logger.warning(
                    "Сделка %s: не удалось зафиксировать инкремент FAQ-цикла — сделка "
                    "разблокирована для повторной попытки",
                    deal_id,
                )
                repo.unlock(deal_id)
                return

            if cycle_count < _FAQ_CYCLE_CAP:
                # Цикл продолжается — только теперь снимаем лок и планируем ожидание.
                if not await _resume_awaiting_reply_with_retries(
                    deal_id, timeutils.next_reminder_at_iso()
                ):
                    logger.warning(
                        "Сделка %s: не удалось зафиксировать продолжение FAQ-цикла — сделка "
                        "разблокирована для повторной попытки",
                        deal_id,
                    )
                    repo.unlock(deal_id)
                return

            # Предел повторов исчерпан (P-020) — принудительно эскалируем. Клиенту уже отправлен
            # ответ+закрывающий вопрос выше, повторно ничего не шлём (reply_text=None). Сделка
            # остаётся залоченной вплоть до эскалации ниже (repo.escalate сам снимает лок при
            # успехе, явный unlock — при провале, см. P-039 в BACKLOG.md).
            reply_text = None
            task_text = templates.TASK_TEXT_FAQ_LIMIT_REACHED
            new_status = Status.ESCALATED_AMBIGUOUS
        else:
            # Ответа в базе знаний нет, либо отправка не удалась (P-019: в обоих случаях клиент
            # ничего содержательного не получил — restart_reminder_cycle не вызываем). Бот молчит
            # клиенту (reply_text=None) — отвечает только на вопросы, которые реально знает;
            # эскалация и задача Варваре при этом всё равно происходят (P-055 в BACKLOG.md).
            reply_text = None
            task_text = templates.TASK_TEXT_CLARIFICATION
            new_status = Status.ESCALATED_AMBIGUOUS

    if not await _escalate_with_retries(deal_id, new_status):
        logger.warning(
            "Сделка %s: эскалация (%s) не зафиксирована после %s попыток — сообщение клиента "
            "не обработано, сделка разблокирована для повторной попытки",
            deal_id,
            new_status,
            _DB_WRITE_RETRY_ATTEMPTS,
        )
        repo.unlock(deal_id)
        return

    if category == ReplyCategory.POSITIVE:
        note_text = templates.spec_note(deal.stack_text, case_with_addition)
        try:
            await asyncio.to_thread(amo_actions.add_note, deal_id, note_text)
        except Exception:
            logger.exception("Сделка %s: не удалось добавить примечание с ТЗ", deal_id)
        try:
            field_text = templates.full_spec_field_text(deal.stack_text, case_with_addition)
            # С повторами: без поля бот кейсов не опубликует кейс (2026-12-17, сделка 40589137 —
            # один таймаут amoCRM, поле пустое, кейс висел до ручного заполнения).
            await amo_with_retries(amo_actions.set_full_spec_field, deal_id, field_text)
        except Exception:
            logger.exception("Сделка %s: не удалось записать текст ТЗ в поле 'Полное ТЗ'", deal_id)

    if reply_text is not None:
        # None в двух случаях: (1) предел повторов FAQ-цикла исчерпан — клиенту уже отправлен
        # ответ+закрывающий вопрос выше, повторно слать нечего; (2) вопрос неопределённый и без
        # совпадения в базе знаний — бот молчит клиенту, эскалация и задача Варваре уходят как
        # обычно (P-055 в BACKLOG.md).
        try:
            await _send_via_channel(deal, reply_text)
            repo.log_event(deal_id, "out", deal.channel.value, reply_text)
        except Exception:
            logger.exception("Сделка %s: не удалось отправить ответ клиенту (%s)", deal_id, category)

    if category == ReplyCategory.NOT_RELEVANT:
        # Заявка неактуальна — закрываем, как при закрытии без ответа (этап «Блок»), а не
        # «Ручная проверка»: подключаться к диалогу человеку не нужно (решено 2026-10-28).
        try:
            await asyncio.to_thread(amo_actions.move_to_blocked, deal_id)
        except Exception:
            logger.exception("Сделка %s: не удалось перевести на этап 'Блок'", deal_id)
    else:
        try:
            await asyncio.to_thread(amo_actions.move_to_manual_review, deal_id)
        except Exception:
            logger.exception("Сделка %s: не удалось перевести на этап 'Ручная проверка'", deal_id)

    try:
        await asyncio.to_thread(amo_actions.create_manager_task, deal_id, task_text)
    except Exception:
        logger.exception("Сделка %s: не удалось создать задачу на Варвару", deal_id)

    if deal.messaging_tariff_flagged and category in (
        ReplyCategory.POSITIVE,
        ReplyCategory.NEGATIVE,
    ):
        extra_task_text = (
            templates.TASK_TEXT_MESSAGING_POSITIVE
            if category == ReplyCategory.POSITIVE
            else templates.TASK_TEXT_MESSAGING_NEGATIVE
        )
        try:
            await asyncio.to_thread(amo_actions.create_manager_task, deal_id, extra_task_text)
        except Exception:
            logger.exception(
                "Сделка %s: не удалось создать доп. задачу по тарифу на сообщения", deal_id
            )
