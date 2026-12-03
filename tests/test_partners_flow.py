"""Сценарий «Партнеры - интеграторы» (tasks/partners-integrators.md). Внешние вызовы — заглушки."""
import asyncio
import dataclasses

import pytest

from config import settings as base_settings
from partners import flow
from partners.models import Channel, ReplyKind, Status
from partners import templates as t

S = base_settings


@pytest.fixture()
def prepo(tmp_path, monkeypatch):
    test_settings = dataclasses.replace(base_settings, db_partners_path=str(tmp_path / "p.db"))
    monkeypatch.setattr("partners.repository.settings", test_settings)
    from partners import repository

    repository.init_db()
    return repository


class Fake:
    """Записывает все внешние действия сценария."""

    def __init__(self, monkeypatch, tg_fails=False, stage=None, classify=ReplyKind.AGREE,
                 amo_fails=False):
        self.tg = []        # (target, text или Path)
        self.mail = []      # (to, subject, body, attachment)
        self.moves = []     # (lead_id, stage_id)
        self.tasks = []     # (lead_id, text)
        self.emails_added = []  # (contact_id, email)
        self.stage = stage
        self.kind = classify

        async def send_text(target, text, first_contact=False):
            if tg_fails:
                raise flow.tg.TelegramSendError("privacy")
            self.tg.append((target, text))
            return 555

        async def send_file(target, path):
            if tg_fails:
                raise flow.tg.TelegramSendError("privacy")
            self.tg.append((target, path))
            return 555

        def send_mail(to, subject, body, attachment=None):
            self.mail.append((to, subject, body, attachment))

        def maybe_fail():
            if amo_fails:
                raise RuntimeError("amo timeout")

        def move(lead_id, stage_id):
            maybe_fail()
            self.moves.append((lead_id, stage_id))

        def task(lead_id, text):
            maybe_fail()
            self.tasks.append((lead_id, text))

        def add_email(contact_id, email):
            maybe_fail()
            self.emails_added.append((contact_id, email))

        monkeypatch.setattr(flow.tg, "send_text", send_text)
        monkeypatch.setattr(flow.tg, "send_file", send_file)
        monkeypatch.setattr(flow.mail, "send", send_mail)
        monkeypatch.setattr(flow.amo, "move_lead", move)
        monkeypatch.setattr(flow.amo, "create_task", task)
        monkeypatch.setattr(flow.amo, "add_contact_email", add_email)
        monkeypatch.setattr(flow.amo, "get_lead_status", lambda lead_id: self.stage)
        monkeypatch.setattr(flow, "classify_reply", lambda text, last: self.kind)


def _new(prepo, fake, lead_id=1, tg="partner_nick", email="p@mail.ru"):
    asyncio.run(flow.process_new_lead({
        "lead_id": lead_id, "contact_id": 70, "name": "Иван", "telegram_username": tg, "email": email,
    }))


def _awaiting(prepo, fake, channel=Channel.TELEGRAM, email="p@mail.ru", status=Status.AWAITING_1):
    prepo.create_lead(1, 70, "Иван", "partner_nick", email)
    prepo.set_first_sent(1, channel, 555 if channel == Channel.TELEGRAM else None, "2026-01-01T00:00:00+00:00")
    prepo.log_event(1, "out", channel.value, t.steps_message(email))
    if status == Status.AWAITING_2:
        prepo.advance_to_reminder2(1, "2026-01-01T00:00:00+00:00")
    elif status not in (Status.AWAITING_1,):
        prepo.set_status(1, status)


# --- первое касание -------------------------------------------------------------------------

def test_new_lead_telegram_gets_greeting_file_and_steps(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _new(prepo, fake)
    assert fake.tg == [
        ("partner_nick", t.GREETING),
        (555, t.PRESENTATION_TELEGRAM),
        (555, t.steps_message("p@mail.ru")),
    ]
    assert fake.mail == []
    assert fake.moves == [(1, S.partners_stage_written_id)]
    lead = prepo.get_lead(1)
    assert lead.status == Status.AWAITING_1 and lead.channel == Channel.TELEGRAM
    assert lead.telegram_peer_id == 555 and lead.next_action_at


def test_new_lead_without_email_is_asked_for_email(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _new(prepo, fake, email=None)
    assert fake.tg[-1] == (555, t.steps_message(None))
    assert "подскажите, на какую" in t.steps_message(None)


def test_new_lead_without_telegram_gets_one_email_with_attachment(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _new(prepo, fake, tg=None)
    assert fake.tg == []
    assert fake.mail == [("p@mail.ru", S.partners_email_subject, t.email_first_message("p@mail.ru"),
                          t.PRESENTATION_EMAIL)]
    assert fake.moves == [(1, S.partners_stage_written_id)]
    assert prepo.get_lead(1).channel == Channel.EMAIL


def test_telegram_failure_falls_back_to_email(prepo, monkeypatch):
    fake = Fake(monkeypatch, tg_fails=True)
    _new(prepo, fake)
    assert len(fake.mail) == 1
    assert prepo.get_lead(1).channel == Channel.EMAIL


def test_no_channel_marks_failed_and_creates_task(prepo, monkeypatch):
    fake = Fake(monkeypatch, tg_fails=True)
    _new(prepo, fake, email=None)
    assert prepo.get_lead(1).status == Status.FAILED
    assert len(fake.tasks) == 1 and fake.moves == []


def test_existing_lead_is_not_contacted_twice(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _new(prepo, fake)
    _new(prepo, fake)
    assert len(fake.tg) == 3


def test_amo_failure_after_send_keeps_lead_awaiting(prepo, monkeypatch):
    fake = Fake(monkeypatch, amo_fails=True)
    _new(prepo, fake)
    assert prepo.get_lead(1).status == Status.AWAITING_1


# --- ответ партнёра -------------------------------------------------------------------------

def _reply(text, channel=Channel.TELEGRAM):
    asyncio.run(flow.handle_reply(1, text, channel))


def test_agree_with_crm_email(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake)
    _reply("да, отправляйте")
    assert fake.tg == [(555, t.AGREED_REPLY)]
    assert fake.moves == [(1, S.partners_stage_attestation_id)]
    assert fake.tasks == [(1, t.task_give_access("p@mail.ru"))]
    assert prepo.get_lead(1).status == Status.AGREED


def test_agree_with_new_email_in_reply_uses_it(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake)
    _reply("Да, лучше на work@firm.ru")
    assert fake.emails_added == [(70, "work@firm.ru")]
    assert fake.tasks == [(1, t.task_give_access("work@firm.ru"))]
    assert prepo.get_lead(1).email == "work@firm.ru"


def test_agree_without_any_email_goes_to_manual(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, email=None)
    _reply("да")
    assert fake.tg == []
    assert fake.moves == [(1, S.partners_stage_check_agent_id)]
    assert prepo.get_lead(1).status == Status.MANUAL


def test_email_alone_after_question_counts_as_agree(prepo, monkeypatch):
    """Бот спросил «на какую почту?», партнёр прислал только адрес — классификатор вернёт
    согласие; проверяем, что адрес подхватывается."""
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, email=None)
    _reply("ivan@mail.ru")
    assert fake.tasks == [(1, t.task_give_access("ivan@mail.ru"))]


def test_refuse_closes_politely(prepo, monkeypatch):
    fake = Fake(monkeypatch, classify=ReplyKind.REFUSE)
    _awaiting(prepo, fake)
    _reply("нет, спасибо")
    assert fake.tg == [(555, t.REFUSED_REPLY)]
    assert fake.moves == [(1, S.partners_stage_blocked_id)]
    assert prepo.get_lead(1).status == Status.REFUSED


def test_other_goes_to_varvara_silently(prepo, monkeypatch):
    fake = Fake(monkeypatch, classify=ReplyKind.OTHER)
    _awaiting(prepo, fake)
    _reply("а сколько стоит обучение?")
    assert fake.tg == []
    assert fake.moves == [(1, S.partners_stage_check_agent_id)]
    assert len(fake.tasks) == 1 and "сколько стоит" in fake.tasks[0][1]
    assert prepo.get_lead(1).status == Status.MANUAL


def test_reply_by_email_answered_by_email(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, channel=Channel.EMAIL)
    _reply("да", channel=Channel.EMAIL)
    assert fake.tg == []
    assert fake.mail[0][0] == "p@mail.ru" and fake.mail[0][2] == t.AGREED_REPLY


@pytest.mark.parametrize("status", [Status.AGREED, Status.MANUAL, Status.REFUSED, Status.STOPPED])
def test_bot_is_silent_after_handover(prepo, monkeypatch, status):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, status=status)
    _reply("а когда доступ?")
    assert fake.tg == [] and fake.moves == [] and fake.tasks == []


# --- напоминания ----------------------------------------------------------------------------

def _tick():
    asyncio.run(flow.scheduler_tick())


def test_reminder_next_day(prepo, monkeypatch):
    fake = Fake(monkeypatch, stage=S.partners_stage_written_id)
    _awaiting(prepo, fake)
    _tick()
    assert fake.tg == [(555, t.REMINDER)]
    assert fake.moves == [(1, S.partners_stage_second_touch_id)]
    assert prepo.get_lead(1).status == Status.AWAITING_2


def test_closing_after_second_touch(prepo, monkeypatch):
    fake = Fake(monkeypatch, stage=S.partners_stage_second_touch_id)
    _awaiting(prepo, fake, status=Status.AWAITING_2)
    _tick()
    _tick()
    assert fake.tg == [(555, t.CLOSING_NO_REPLY)]
    assert fake.moves == [(1, S.partners_stage_blocked_id)]
    assert prepo.get_lead(1).status == Status.CLOSED_NO_REPLY


def test_closing_survives_amo_failure_without_resend(prepo, monkeypatch):
    fake = Fake(monkeypatch, stage=S.partners_stage_second_touch_id, amo_fails=True)
    _awaiting(prepo, fake, status=Status.AWAITING_2)
    _tick()
    _tick()
    assert fake.tg == [(555, t.CLOSING_NO_REPLY)]
    assert prepo.get_lead(1).status == Status.CLOSED_NO_REPLY


def test_lead_moved_manually_stops_reminders(prepo, monkeypatch):
    fake = Fake(monkeypatch, stage=S.partners_stage_attestation_id)
    _awaiting(prepo, fake)
    _tick()
    assert fake.tg == []
    assert prepo.get_lead(1).status == Status.STOPPED


def test_reminder_by_email(prepo, monkeypatch):
    fake = Fake(monkeypatch, stage=S.partners_stage_written_id)
    _awaiting(prepo, fake, channel=Channel.EMAIL)
    _tick()
    assert fake.mail == [("p@mail.ru", S.partners_email_subject, t.REMINDER, None)]


# --- «На проверке» --------------------------------------------------------------------------

def test_on_review_message_sent_once(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    lead = {"lead_id": 9, "contact_id": 70, "name": "Иван", "telegram_username": "partner_nick",
            "email": "p@mail.ru"}
    asyncio.run(flow.notify_on_review(lead))
    asyncio.run(flow.notify_on_review(lead))
    assert fake.tg == [("partner_nick", t.ON_REVIEW_MESSAGE)]


def test_on_review_by_email_when_no_telegram(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    lead = {"lead_id": 9, "contact_id": 70, "name": "Иван", "telegram_username": None,
            "email": "p@mail.ru"}
    asyncio.run(flow.notify_on_review(lead))
    assert fake.mail == [("p@mail.ru", S.partners_email_subject, t.ON_REVIEW_MESSAGE, None)]


# --- разбор адреса --------------------------------------------------------------------------

@pytest.mark.parametrize("text,expected", [
    ("да, на ivan.petrov@mail.ru пожалуйста", "ivan.petrov@mail.ru"),
    ("Отправляйте: Work@Firm.RU.", "work@firm.ru"),
    ("да", None),
])
def test_extract_email(text, expected):
    assert flow.extract_email(text) == expected


# --- по итогам ревью 2026-12-03 -------------------------------------------------------------

def test_reply_waits_for_scheduler_and_is_not_lost(prepo, monkeypatch):
    """Ответ пришёл, пока шедулер держит лид (медленный amoCRM) — ответ ждёт, а не теряется."""
    fake = Fake(monkeypatch, stage=S.partners_stage_written_id)
    _awaiting(prepo, fake)
    release = {}

    async def slow_status(lead_id):
        await release["event"].wait()
        return S.partners_stage_written_id

    async def scenario():
        release["event"] = asyncio.Event()
        monkeypatch.setattr(flow, "_lead_stage", slow_status)
        tick = asyncio.create_task(flow.scheduler_tick())
        await asyncio.sleep(0.05)
        reply = asyncio.create_task(flow.handle_reply(1, "да", Channel.TELEGRAM))
        await asyncio.sleep(0.05)
        release["event"].set()
        await asyncio.gather(tick, reply)

    asyncio.run(scenario())
    assert fake.tg == [(555, t.REMINDER), (555, t.AGREED_REPLY)]
    assert prepo.get_lead(1).status == Status.AGREED


def test_unexpected_telegram_error_marks_failed_with_task(prepo, monkeypatch):
    """Неизвестная ошибка Telegram посреди первого касания (могло уйти) — не на почту, а Варваре."""
    fake = Fake(monkeypatch)

    async def broken(target, text, first_contact=False):
        raise flow.tg.TelegramMaybeSentError("Cannot send requests while disconnected")

    monkeypatch.setattr(flow.tg, "send_text", broken)
    _new(prepo, fake)
    assert fake.mail == []
    assert prepo.get_lead(1).status == Status.FAILED
    assert len(fake.tasks) == 1


def test_recover_interrupted_new_leads(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    prepo.create_lead(1, 70, "Иван", "partner_nick", "p@mail.ru")  # процесс упал до отправки
    asyncio.run(flow.recover_interrupted_leads())
    assert prepo.get_lead(1).status == Status.FAILED
    assert len(fake.tasks) == 1


def test_reminder_sent_even_if_stage_move_failed_earlier(prepo, monkeypatch):
    """Перевод на «Написано в тг» не прошёл — сделка всё ещё на «Первичном контакте»."""
    fake = Fake(monkeypatch, stage=S.partners_stage_new_id)
    _awaiting(prepo, fake)
    _tick()
    assert fake.tg == [(555, t.REMINDER)]


def test_handle_reply_reports_whether_handled(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, status=Status.AGREED)
    assert asyncio.run(flow.handle_reply(1, "а когда доступ?", Channel.EMAIL)) is False
    prepo.set_first_sent(1, Channel.EMAIL, None, "2026-01-01T00:00:00+00:00")
    assert asyncio.run(flow.handle_reply(1, "да", Channel.EMAIL)) is True


def test_extract_email_ignores_own_address(monkeypatch):
    monkeypatch.setattr(flow, "settings", dataclasses.replace(S, email_from_address="v.kovrigina@albato.ru"))
    assert flow.extract_email("да\n> v.kovrigina@albato.ru писал:") is None


def test_on_review_without_contacts_creates_task_once(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    lead = {"lead_id": 9, "contact_id": None, "name": None, "telegram_username": None, "email": None}
    asyncio.run(flow.notify_on_review(lead))
    asyncio.run(flow.notify_on_review(lead))
    assert len(fake.tasks) == 1 and fake.tg == [] and fake.mail == []


def test_on_review_uses_email_if_conversation_was_by_email(prepo, monkeypatch):
    fake = Fake(monkeypatch)
    _awaiting(prepo, fake, channel=Channel.EMAIL, status=Status.AGREED)
    asyncio.run(flow.notify_on_review({"lead_id": 1, "telegram_username": "partner_nick", "email": "p@mail.ru"}))
    assert fake.tg == [] and fake.mail[0][2] == t.ON_REVIEW_MESSAGE
