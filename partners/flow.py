"""Сценарий «Партнеры - интеграторы» (tasks/partners-integrators.md, «Логика ИИ агента.md», раздел
про партнёров). Принцип тот же, что у клиентского сценария: сообщение клиенту — главное; сбой
amoCRM после отправки не должен приводить к повторной отправке, поэтому шаги amoCRM — с
повторами и в собственных try/except, а статус в своей БД фиксируется сразу после отправки."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta

from cases.amo_retry import amo_with_retries
from config import settings
from core import timeutils
from partners import amo, mail
from partners import repository as repo
from partners import telegram as tg
from partners import templates as t
from partners.classify import classify_reply
from partners.models import AWAITING, Channel, Lead, ReplyKind, Status
from reporting import watchdog

logger = logging.getLogger(__name__)

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_KV_REVIEW_PREFIX = "review_notified:"

# Один лид — одна операция за раз (ответ партнёра / напоминание). Процесс один, поэтому достаточно
# asyncio.Lock: ответ ЖДЁТ, пока шедулер закончит (в т.ч. медленные повторы amoCRM), а не теряется.
_locks: dict = {}


def _lock_for(lead_id: int) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), lead_id)
    if key not in _locks:
        _locks[key] = asyncio.Lock()
    return _locks[key]


def extract_email(text: str) -> str | None:
    """Первый адрес в тексте, кроме нашего собственного (в неотрезанной цитате письма)."""
    own = (settings.email_from_address or "").lower()
    for match in _EMAIL_RE.finditer(text or ""):
        email = match.group(0).rstrip(".").lower()
        if email != own:
            return email
    return None


async def _amo_step(what: str, lead_id: int, func, *args) -> None:
    try:
        await amo_with_retries(func, *args)
    except Exception:
        logger.exception("Партнёр %s: не удалось %s", lead_id, what)


async def _send(lead: Lead, text: str) -> None:
    if lead.channel == Channel.TELEGRAM:
        await tg.send_text(lead.telegram_peer_id or lead.telegram_username, text)
    else:
        await asyncio.to_thread(mail.send, lead.email, settings.partners_email_subject, text)
    repo.log_event(lead.lead_id, "out", lead.channel.value, text)


# --- первое касание -----------------------------------------------------------------------------

async def _first_contact_telegram(lead_id: int, username: str, email: str | None) -> tuple[int | None, str]:
    """(peer_id, исход): "sent" — ушло хотя бы приветствие; "not_sent" — точно ничего не ушло (можно
    на почту); "uncertain" — сбой во время отправки приветствия, оно могло дойти. Если что-то ушло,
    а дальше сбой — на почту не переключаемся (приветствие пришло бы дважды), задача Варваре."""
    peer_id = None
    try:
        peer_id = await tg.send_text(username, t.GREETING, first_contact=True)
        repo.log_event(lead_id, "out", Channel.TELEGRAM.value, t.GREETING)
        await tg.send_file(peer_id, t.PRESENTATION_TELEGRAM)
        repo.log_event(lead_id, "out", Channel.TELEGRAM.value, f"[файл] {t.PRESENTATION_TELEGRAM.name}")
        steps = t.steps_message(email)
        await tg.send_text(peer_id, steps)
        repo.log_event(lead_id, "out", Channel.TELEGRAM.value, steps)
    except tg.TelegramSendError as exc:
        if peer_id is None:
            if isinstance(exc, tg.TelegramMaybeSentError):
                logger.error("Партнёр %s: приветствие в Telegram могло уйти (%s)", lead_id, exc)
                return None, "uncertain"
            logger.warning("Партнёр %s: Telegram недоступен (%s)", lead_id, exc)
            return None, "not_sent"
        logger.error("Партнёр %s: первое касание в Telegram ушло не полностью (%s)", lead_id, exc)
        await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id,
                        f"Бот написал партнёру в Telegram не всё (сбой: {exc}) — проверьте переписку")
    return peer_id, "sent"


async def process_new_lead(data: dict) -> None:
    lead_id = data["lead_id"]
    if not repo.create_lead(lead_id, data.get("contact_id"), data.get("name"),
                            data.get("telegram_username"), data.get("email")):
        return
    email = data.get("email")
    channel = peer_id = None
    problems = []

    if data.get("telegram_username"):
        peer_id, outcome = await _first_contact_telegram(lead_id, data["telegram_username"], email)
        if outcome == "sent":
            channel = Channel.TELEGRAM
        elif outcome == "uncertain":
            await _fail(lead_id, "сбой во время отправки приветствия в Telegram — оно могло дойти, "
                                 "проверьте переписку")
            return
        else:
            problems.append("Telegram недоступен")
    else:
        problems.append("нет Telegram")

    if channel is None and email:
        body = t.email_first_message(email)
        try:
            await asyncio.to_thread(mail.send, email, settings.partners_email_subject, body,
                                    t.PRESENTATION_EMAIL)
            repo.log_event(lead_id, "out", Channel.EMAIL.value, body)
            channel = Channel.EMAIL
        except Exception as exc:
            logger.exception("Партнёр %s: письмо не отправлено", lead_id)
            problems.append(f"письмо не отправлено: {exc!r}")
    elif channel is None:
        problems.append("нет почты")
    reason = ", ".join(problems)

    if channel is None:
        await _fail(lead_id, reason)
        return

    repo.set_first_sent(lead_id, channel, peer_id, timeutils.next_reminder_at_iso())
    await _amo_step("перевести на «Написано в тг»", lead_id, amo.move_lead, lead_id,
                    settings.partners_stage_written_id)


async def _fail(lead_id: int, reason: str) -> None:
    repo.set_status(lead_id, Status.FAILED)
    repo.log_event(lead_id, "system", None, f"FAILED: {reason}")
    await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id, t.task_first_contact_failed(reason))


async def recover_interrupted_leads() -> None:
    """При старте: лиды в NEW — первое касание прервал перезапуск/падение. Что успело уйти,
    неизвестно, поэтому не повторяем, а отдаём Варваре."""
    for lead in repo.list_by_status(Status.NEW):
        await _fail(lead.lead_id, "первое касание прервано перезапуском бота — проверьте переписку")


# --- ответ партнёра -----------------------------------------------------------------------------

async def handle_reply(lead_id: int, text: str, channel: Channel) -> bool:
    """True — ответ разобран ботом; False — бот партнёра уже не ведёт (ответ только записан, письмо
    должно остаться непрочитанным для Варвары)."""
    lead = repo.get_lead(lead_id)
    if lead is None:
        return False
    repo.log_event(lead_id, "in", channel.value, text)
    if lead.status not in AWAITING:
        return False  # после передачи Варваре (или до первого касания) бот партнёру не отвечает
    async with _lock_for(lead_id):
        lead = repo.get_lead(lead_id)
        if lead.status not in AWAITING:
            return False
        try:
            kind = await asyncio.to_thread(classify_reply, text, repo.last_outgoing_text(lead_id))
        except Exception:
            logger.exception("Партнёр %s: Claude не разобрал ответ — передаю Варваре", lead_id)
            kind = ReplyKind.OTHER

        email_in_reply = extract_email(text)
        email = email_in_reply or lead.email
        if kind == ReplyKind.AGREE and not email:
            kind = ReplyKind.OTHER

        if kind == ReplyKind.AGREE:
            repo.set_status(lead_id, Status.AGREED)
            if email_in_reply and email_in_reply != (lead.email or "").lower():
                repo.set_email(lead_id, email_in_reply)
                if lead.contact_id:
                    await _amo_step("записать почту в контакт", lead_id, amo.add_contact_email,
                                    lead.contact_id, email_in_reply)
            await _safe_send(lead, t.AGREED_REPLY)
            await _amo_step("перевести на «Аттестация»", lead_id, amo.move_lead, lead_id,
                            settings.partners_stage_attestation_id)
            await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id, t.task_give_access(email))
        elif kind == ReplyKind.REFUSE:
            repo.set_status(lead_id, Status.REFUSED)
            await _safe_send(lead, t.REFUSED_REPLY)
            await _amo_step("перевести в «Блок»", lead_id, amo.move_lead, lead_id,
                            settings.partners_stage_blocked_id)
        else:
            repo.set_status(lead_id, Status.MANUAL)
            await _amo_step("перевести на «Проверить Агента»", lead_id, amo.move_lead, lead_id,
                            settings.partners_stage_check_agent_id)
            await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id, t.task_check_reply(text))
        return True


async def _safe_send(lead: Lead, text: str) -> None:
    try:
        await _send(lead, text)
    except Exception:
        logger.exception("Партнёр %s: не удалось отправить ответ", lead.lead_id)
        await _amo_step("поставить задачу", lead.lead_id, amo.create_task, lead.lead_id,
                        f"Бот не смог отправить партнёру сообщение — отправьте вручную:\n{text}")


# --- напоминания --------------------------------------------------------------------------------

def _reminder_stages() -> set:
    # «Первичный контакт» — если перевод на «Написано в тг» после первого касания не прошёл.
    return {settings.partners_stage_new_id, settings.partners_stage_written_id,
            settings.partners_stage_second_touch_id}


async def _lead_stage(lead_id: int) -> int | None:
    return await amo_with_retries(amo.get_lead_status, lead_id)


async def scheduler_tick() -> None:
    now = timeutils.to_iso(timeutils.utcnow())
    for due in repo.list_due(now):
        watchdog.beat("partners_scheduler")
        lead_id = due.lead_id
        lock = _lock_for(lead_id)
        if lock.locked():
            continue  # сейчас разбирается ответ партнёра
        async with lock:
            await _process_due(lead_id, now)


async def _process_due(lead_id: int, now: str) -> None:
    lead = repo.get_lead(lead_id)
    if lead.status not in AWAITING or not lead.next_action_at or lead.next_action_at > now:
        return
    try:
        stage = await _lead_stage(lead_id)
        if stage not in _reminder_stages():
            # Сделку перевели вручную (Варвара ведёт сама) — бот больше не напоминает.
            repo.set_status(lead_id, Status.STOPPED)
            return
        if lead.status == Status.AWAITING_1:
            await _send(lead, t.REMINDER)
            repo.advance_to_reminder2(lead_id, timeutils.next_reminder_at_iso())
            await _amo_step("перевести на «второе касание»", lead_id, amo.move_lead, lead_id,
                            settings.partners_stage_second_touch_id)
        else:
            await _send(lead, t.CLOSING_NO_REPLY)
            repo.set_status(lead_id, Status.CLOSED_NO_REPLY)
            await _amo_step("перевести в «Блок»", lead_id, amo.move_lead, lead_id,
                            settings.partners_stage_blocked_id)
    except tg.TelegramMaybeSentError:
        # Неизвестно, дошло ли: не повторяем, а отдаём Варваре (двойное напоминание хуже).
        logger.exception("Партнёр %s: напоминание могло не дойти — передаю Варваре", lead_id)
        repo.set_status(lead_id, Status.MANUAL)
        await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id,
                        "Бот не уверен, что напоминание партнёру дошло (сбой Telegram) — проверьте переписку")
    except Exception:
        # Сообщение точно не ушло (или не проверили этап) — повторим позже.
        logger.exception("Партнёр %s: напоминание не отправлено, повтор через час", lead_id)
        repo.reschedule(lead_id, timeutils.to_iso(timeutils.utcnow() + timedelta(hours=1)))


# --- «На проверке» ------------------------------------------------------------------------------

async def notify_on_review(data: dict) -> None:
    """Один раз на сделку: партнёр отправил задание на проверку. Пишем туда же, где шла переписка
    (лид из нашей БД), иначе — в Telegram из amoCRM, иначе на почту."""
    lead_id = data["lead_id"]
    key = f"{_KV_REVIEW_PREFIX}{lead_id}"
    if repo.get_kv(key):
        return
    known = repo.get_lead(lead_id)
    email = (known.email if known else None) or data.get("email")
    if known and known.channel == Channel.EMAIL:
        target = None  # переписка шла почтой — туда и пишем
    else:
        target = (known.telegram_peer_id if known else None) or data.get("telegram_username")
    channel = None
    if target:
        try:
            await tg.send_text(target, t.ON_REVIEW_MESSAGE)
            channel = Channel.TELEGRAM
        except tg.TelegramMaybeSentError:
            channel = Channel.TELEGRAM  # могло дойти — второй раз (почтой) не пишем
        except tg.TelegramSendError:
            logger.warning("Партнёр %s: «На проверке» — Telegram недоступен", lead_id)
    if channel is None and email:
        await asyncio.to_thread(mail.send, email, settings.partners_email_subject, t.ON_REVIEW_MESSAGE)
        channel = Channel.EMAIL
    if channel is None:
        repo.set_kv(key, "no_contact")
        await _amo_step("поставить задачу", lead_id, amo.create_task, lead_id,
                        "Сделка на «На проверке», но написать партнёру некуда (нет Telegram и почты)")
        return
    repo.set_kv(key, "1")
    if known:
        repo.log_event(lead_id, "out", channel.value, t.ON_REVIEW_MESSAGE)


def mark_on_review_baseline(lead_ids: list[int]) -> None:
    """Сделки, уже стоящие на «На проверке» к первому запуску, — считаем уведомлёнными."""
    for lead_id in lead_ids:
        repo.set_kv(f"{_KV_REVIEW_PREFIX}{lead_id}", "baseline")
