import asyncio
import dataclasses

import pytest

from config import settings as base_settings
from partners import inbound, loops
from partners.models import Channel

S = base_settings


@pytest.fixture()
def prepo(tmp_path, monkeypatch):
    test_settings = dataclasses.replace(base_settings, db_partners_path=str(tmp_path / "p.db"))
    monkeypatch.setattr("partners.repository.settings", test_settings)
    from partners import repository

    repository.init_db()
    return repository


def _raw(from_addr, body):
    return (f"From: {from_addr}\r\nSubject: Re\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n").encode() \
        + body.encode()


@pytest.fixture()
def mailbox(monkeypatch, prepo):
    monkeypatch.setattr(inbound, "settings", type("S", (), {"email_imap_host": "imap.example.com"})())
    monkeypatch.setattr(inbound.mailbox, "_processed_uids", set())
    monkeypatch.setattr(inbound, "_processed_uids", set())
    env = {"seen": [], "handled": []}
    monkeypatch.setattr(inbound.mailbox, "_mark_seen_sync", lambda uid: env["seen"].append(uid))

    async def handle(lead_id, text, channel):
        env["handled"].append((lead_id, text, channel))
        return True

    monkeypatch.setattr(inbound.flow, "handle_reply", handle)
    prepo.create_lead(1, 70, "Иван", None, "partner@firm.ru")
    return env


def test_partner_email_handled_and_marked_seen(monkeypatch, mailbox):
    monkeypatch.setattr(inbound.mailbox, "_fetch_unseen_sync",
                        lambda skip=None: [(b"1", _raw("Partner@Firm.ru", "Да, отправляйте"))])
    asyncio.run(inbound.email_poll_once())
    assert mailbox["handled"] == [(1, "Да, отправляйте", Channel.EMAIL)]
    assert mailbox["seen"] == [b"1"]


def test_foreign_email_left_unseen(monkeypatch, mailbox):
    monkeypatch.setattr(inbound.mailbox, "_fetch_unseen_sync",
                        lambda skip=None: [(b"2", _raw("client@example.com", "Да"))])
    asyncio.run(inbound.email_poll_once())
    assert mailbox["handled"] == [] and mailbox["seen"] == []


# --- опрос amoCRM ---------------------------------------------------------------------------

@pytest.fixture()
def amo_env(monkeypatch, prepo):
    env = {"new": [], "review": [], "processed": [], "notified": []}
    stages = {S.partners_stage_new_id: "new", S.partners_stage_on_review_id: "review"}
    monkeypatch.setattr(loops.amo, "list_leads", lambda stage: [{"id": i} for i in env[stages[stage]]])
    monkeypatch.setattr(loops.amo, "lead_to_data", lambda lead: {"lead_id": lead["id"]})

    async def process(data):
        env["processed"].append(data["lead_id"])
        prepo.create_lead(data["lead_id"], None, None, None, None)

    async def notify(data):
        env["notified"].append(data["lead_id"])
        prepo.set_kv(f"review_notified:{data['lead_id']}", "1")

    monkeypatch.setattr(loops.flow, "process_new_lead", process)
    monkeypatch.setattr(loops.flow, "notify_on_review", notify)
    return env


def test_new_leads_processed_once(amo_env):
    amo_env["new"] = [10, 11]
    asyncio.run(loops.amo_poll_once())
    asyncio.run(loops.amo_poll_once())
    assert amo_env["processed"] == [10, 11]


def test_on_review_baseline_on_first_run_then_only_new(amo_env):
    amo_env["review"] = [20]
    asyncio.run(loops.amo_poll_once())   # первый запуск: 20 уже стояла — не пишем
    amo_env["review"] = [20, 21]
    asyncio.run(loops.amo_poll_once())
    asyncio.run(loops.amo_poll_once())
    assert amo_env["notified"] == [21]


def test_email_after_handover_left_unseen_for_varvara(monkeypatch, mailbox):
    async def not_handled(lead_id, text, channel):
        return False

    monkeypatch.setattr(inbound.flow, "handle_reply", not_handled)
    monkeypatch.setattr(inbound.mailbox, "_fetch_unseen_sync",
                        lambda skip=None: [(b"3", _raw("partner@firm.ru", "Когда доступ?"))])
    asyncio.run(inbound.email_poll_once())
    assert mailbox["seen"] == []


def test_partner_email_seen_by_client_poller_still_handled(monkeypatch, mailbox):
    """Оба опроса почты в одном main.py: клиентский запомнил письмо как чужое — партнёрский всё
    равно его разбирает (свой список uid), а повторно в этом запуске не скачивает."""
    inbound.mailbox._processed_uids.add(b"5")
    calls = []

    def fetch(skip=None):
        calls.append(skip)
        return [(b"5", _raw("partner@firm.ru", "Да"))] if b"5" not in skip else []

    monkeypatch.setattr(inbound.mailbox, "_fetch_unseen_sync", fetch)
    asyncio.run(inbound.email_poll_once())
    asyncio.run(inbound.email_poll_once())
    assert mailbox["handled"] == [(1, "Да", Channel.EMAIL)]
    assert calls[0] is inbound._processed_uids


# --- запуск внутри main.py --------------------------------------------------------------------

def test_partners_use_main_telegram_client(monkeypatch):
    from partners import telegram as tg
    from telegram_channel import client as main_client

    sentinel = object()
    monkeypatch.setattr(main_client, "_client", sentinel)
    assert tg.get_client() is sentinel


def test_setup_skips_partners_when_config_incomplete(monkeypatch, prepo):
    bad = dataclasses.replace(base_settings, amocrm_varvara_user_id=0)
    monkeypatch.setattr(loops, "settings", bad)
    registered = []
    monkeypatch.setattr(loops.inbound, "register_telegram_handler", lambda: registered.append(1))
    assert loops.setup() is False
    assert registered == []


def test_setup_registers_handler(monkeypatch, prepo):
    registered = []
    monkeypatch.setattr(loops.inbound, "register_telegram_handler", lambda: registered.append(1))
    assert loops.setup() is True
    assert registered == [1]


def test_recover_error_does_not_crash_main(monkeypatch):
    """Все задачи main.py — в одном gather: исключение из разового восстановления партнёров уронило бы
    и клиентский бот."""
    async def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(loops.flow, "recover_interrupted_leads", broken)
    coros = loops.all_loops()
    for c in coros[1:]:
        c.close()
    asyncio.run(coros[0])  # не бросает
