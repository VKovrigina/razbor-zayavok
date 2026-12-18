import asyncio

from amo import poller
from datetime import datetime, timedelta, timezone

from db.models import Status


def _age_deal(repo, deal_id, hours):
    ts = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with repo._connect() as conn:
        conn.execute("UPDATE deals SET created_at = ? WHERE deal_id = ?", (ts, deal_id))


def test_report_auth_error_once_sends_and_sets_flag(monkeypatch):
    kv = {}
    monkeypatch.setattr(poller.repo, "get_kv", lambda key: kv.get(key))
    monkeypatch.setattr(poller.repo, "set_kv", lambda key, value: kv.__setitem__(key, value))
    sent = []
    monkeypatch.setattr(
        poller.report_webhook, "send_error_notification", lambda marker, message: sent.append((marker, message))
    )

    poller._report_auth_error_once()

    assert kv[poller._KV_AUTH_ERROR_REPORTED] == "1"
    assert len(sent) == 1
    assert sent[0][0] == "AMOCRM ТОКЕН ИСТЁК"


def test_report_auth_error_once_does_not_duplicate(monkeypatch):
    kv = {poller._KV_AUTH_ERROR_REPORTED: "1"}
    monkeypatch.setattr(poller.repo, "get_kv", lambda key: kv.get(key))
    monkeypatch.setattr(poller.repo, "set_kv", lambda key, value: kv.__setitem__(key, value))
    sent = []
    monkeypatch.setattr(
        poller.report_webhook, "send_error_notification", lambda marker, message: sent.append(1)
    )

    poller._report_auth_error_once()

    assert sent == []  # уже отправлено раньше — повторно не шлём


def test_clear_auth_error_flag_resets_when_set(monkeypatch):
    kv = {poller._KV_AUTH_ERROR_REPORTED: "1"}
    monkeypatch.setattr(poller.repo, "get_kv", lambda key: kv.get(key))
    monkeypatch.setattr(poller.repo, "set_kv", lambda key, value: kv.__setitem__(key, value))

    poller._clear_auth_error_flag()

    assert kv[poller._KV_AUTH_ERROR_REPORTED] == "0"


def test_clear_auth_error_flag_noop_when_not_set(monkeypatch):
    kv = {}
    monkeypatch.setattr(poller.repo, "get_kv", lambda key: kv.get(key))
    calls = []
    monkeypatch.setattr(poller.repo, "set_kv", lambda key, value: calls.append((key, value)))

    poller._clear_auth_error_flag()

    assert calls == []


def test_poll_once_alerts_webhook_when_both_block_steps_fail(repo, monkeypatch):
    """P-041: если и move_to_blocked, и create_manager_task падают при блокировке старой сделки
    (замена новой) — в CRM не остаётся вообще никакого следа. Единственный оставшийся сигнал —
    вебхук."""
    repo.create_deal_new(100, 900, "Иван", "ivan_test", None, "amoCRM", "Старый кейс")
    _age_deal(repo, 100, hours=48)  # старше окна объединения — работает замена новой

    monkeypatch.setattr(
        poller.amo_client, "get_leads_in_stage", lambda pipeline_id, status_id: [{"id": 200}]
    )
    monkeypatch.setattr(
        poller,
        "extract_lead_data",
        lambda lead: {
            "contact_id": 900,
            "contact_name": "Иван",
            "telegram_username": "ivan_test",
            "email_address": None,
            "stack_text": "amoCRM",
            "case_text": "Новый кейс",
        },
    )

    def failing(*args, **kwargs):
        raise RuntimeError("amoCRM API down")

    monkeypatch.setattr(poller, "move_to_blocked", failing)
    monkeypatch.setattr(poller, "create_manager_task", failing)

    async def fake_process_new_deal(deal_id):
        return None

    monkeypatch.setattr(poller.state_machine, "process_new_deal", fake_process_new_deal)

    sent = []
    monkeypatch.setattr(
        poller.report_webhook,
        "send_error_notification",
        lambda marker, message: sent.append((marker, message)),
    )

    asyncio.run(poller.poll_once())

    old_deal = repo.get_deal(100)
    assert old_deal.status == Status.BLOCKED  # локально всё равно заблокирована
    assert len(sent) == 1
    assert sent[0][0] == "100"
    assert "200" in sent[0][1]


def test_poll_once_does_not_alert_when_at_least_one_block_step_succeeds(repo, monkeypatch):
    repo.create_deal_new(101, 900, "Иван", "ivan_test", None, "amoCRM", "Старый кейс")
    _age_deal(repo, 101, hours=48)

    monkeypatch.setattr(
        poller.amo_client, "get_leads_in_stage", lambda pipeline_id, status_id: [{"id": 201}]
    )
    monkeypatch.setattr(
        poller,
        "extract_lead_data",
        lambda lead: {
            "contact_id": 900,
            "contact_name": "Иван",
            "telegram_username": "ivan_test",
            "email_address": None,
            "stack_text": "amoCRM",
            "case_text": "Новый кейс",
        },
    )

    monkeypatch.setattr(poller, "move_to_blocked", lambda deal_id: None)  # успешно

    def failing_task(*args, **kwargs):
        raise RuntimeError("amoCRM API down")

    monkeypatch.setattr(poller, "create_manager_task", failing_task)

    async def fake_process_new_deal(deal_id):
        return None

    monkeypatch.setattr(poller.state_machine, "process_new_deal", fake_process_new_deal)

    sent = []
    monkeypatch.setattr(
        poller.report_webhook,
        "send_error_notification",
        lambda marker, message: sent.append((marker, message)),
    )

    asyncio.run(poller.poll_once())

    assert sent == []  # хотя бы один шаг прошёл — след в CRM остался, алерт не нужен


# --- Повторная заявка в течение 24 часов: объединяем со старой, клиенту не пишем (2026-12-03) ---

def _setup_duplicate(repo, monkeypatch, old_status=Status.AWAITING_REPLY_1, old_age_hours=2,
                     new_case="Новый кейс", fail_amo=False):
    repo.create_deal_new(300, 900, "Саймон", "marcus3214", None, "Битрикс", "Старый кейс")
    if old_status in (Status.AWAITING_REPLY_1, Status.AWAITING_REPLY_2, Status.CLOSED_NO_REPLY):
        repo.set_awaiting_first_sent(300, "telegram", 555, "2026-12-04T11:00:00+00:00")
    if old_status == Status.CLOSED_NO_REPLY:
        repo.close_no_reply(300)
    _age_deal(repo, 300, hours=old_age_hours)

    monkeypatch.setattr(
        poller.amo_client, "get_leads_in_stage", lambda pipeline_id, status_id: [{"id": 301}]
    )
    monkeypatch.setattr(poller, "extract_lead_data", lambda lead: {
        "contact_id": 900, "contact_name": "Саймон", "telegram_username": "marcus3214",
        "email_address": None, "stack_text": "Битрикс, GPT", "case_text": new_case,
    })
    calls = {"blocked": [], "notes": [], "tasks": [], "processed": []}

    def maybe_fail():
        if fail_amo:
            raise RuntimeError("amoCRM API down")

    def fake_block(deal_id):
        maybe_fail()
        calls["blocked"].append(deal_id)

    def fake_note(deal_id, text):
        maybe_fail()
        calls["notes"].append((deal_id, text))

    monkeypatch.setattr(poller, "move_to_blocked", fake_block)
    monkeypatch.setattr(poller, "add_note", fake_note)
    monkeypatch.setattr(poller, "create_manager_task", lambda deal_id, text: calls["tasks"].append(deal_id))

    async def fake_process_new_deal(deal_id):
        calls["processed"].append(deal_id)

    monkeypatch.setattr(poller.state_machine, "process_new_deal", fake_process_new_deal)
    monkeypatch.setattr(poller.report_webhook, "send_error_notification", lambda marker, message: None)
    return calls


def test_duplicate_within_24h_merged_into_old_without_new_message(repo, monkeypatch):
    calls = _setup_duplicate(repo, monkeypatch)
    old_next_action = repo.get_deal(300).next_action_at

    asyncio.run(poller.poll_once())

    assert calls["processed"] == []  # клиенту повторно не пишем
    old = repo.get_deal(300)
    assert old.status == Status.AWAITING_REPLY_1  # старая сделка продолжается как была
    assert old.next_action_at == old_next_action
    assert "Новый кейс" in old.case_text and "Старый кейс" in old.case_text
    new = repo.get_deal(301)
    assert new.status == Status.BLOCKED
    assert calls["blocked"] == [301]  # в «Блок» уходит новая, не старая
    noted = dict(calls["notes"])
    assert "Новый кейс" in noted[300] and "301" in noted[300]
    assert "300" in noted[301]


def test_duplicate_with_same_description_does_not_change_case_text(repo, monkeypatch):
    _setup_duplicate(repo, monkeypatch, new_case="Старый кейс")

    asyncio.run(poller.poll_once())

    assert repo.get_deal(300).case_text == "Старый кейс"
    assert repo.get_deal(301).status == Status.BLOCKED


def test_duplicate_after_24h_replaces_old_as_before(repo, monkeypatch):
    calls = _setup_duplicate(repo, monkeypatch, old_age_hours=25)

    asyncio.run(poller.poll_once())

    assert calls["processed"] == [301]
    assert repo.get_deal(300).status == Status.BLOCKED
    assert calls["blocked"] == [300]


def test_new_request_after_closed_deal_replaces_old_as_before(repo, monkeypatch):
    """Старая сделка уже закрыта (бот её не ведёт) — объединять не с чем, работаем с новой."""
    calls = _setup_duplicate(repo, monkeypatch, old_status=Status.CLOSED_NO_REPLY)

    asyncio.run(poller.poll_once())

    assert calls["processed"] == [301]


def test_duplicate_merge_survives_amo_failures(repo, monkeypatch):
    calls = _setup_duplicate(repo, monkeypatch, fail_amo=True)

    asyncio.run(poller.poll_once())

    assert calls["processed"] == []
    assert repo.get_deal(301).status == Status.BLOCKED
    assert repo.get_deal(300).status == Status.AWAITING_REPLY_1


# --- Сделка пришла с тегом партнёра: клиенту не пишем, задача Варваре + «Ручная проверка» (2026-12-14) ---

def _setup_partner_tag(repo, monkeypatch, tags, fail_amo=False):
    lead = {"id": 401, "_embedded": {"tags": [{"id": i, "name": n} for i, n in enumerate(tags)]}}
    monkeypatch.setattr(poller.amo_client, "get_leads_in_stage", lambda pipeline_id, status_id: [lead])
    monkeypatch.setattr(poller, "extract_lead_data", lambda lead: {
        "contact_id": 900, "contact_name": "Саймон", "telegram_username": "marcus3214",
        "email_address": None, "stack_text": "Битрикс", "case_text": "Кейс",
    })
    calls = {"manual": [], "tasks": [], "blocked": [], "processed": []}

    def maybe_fail():
        if fail_amo:
            raise RuntimeError("amoCRM API down")

    def fake_manual(deal_id):
        maybe_fail()
        calls["manual"].append(deal_id)

    def fake_task(deal_id, text):
        maybe_fail()
        calls["tasks"].append((deal_id, text))

    async def fake_process_new_deal(deal_id):
        calls["processed"].append(deal_id)

    monkeypatch.setattr(poller, "move_to_manual_review", fake_manual)
    monkeypatch.setattr(poller, "create_manager_task", fake_task)
    monkeypatch.setattr(poller, "move_to_blocked", lambda deal_id: calls["blocked"].append(deal_id))
    monkeypatch.setattr(poller, "add_note", lambda deal_id, text: None)
    monkeypatch.setattr(poller.state_machine, "process_new_deal", fake_process_new_deal)
    monkeypatch.setattr(poller.report_webhook, "send_error_notification", lambda marker, message: None)
    monkeypatch.setattr(poller.asyncio, "sleep", _no_sleep)
    return calls


async def _no_sleep(*args, **kwargs):
    return None


def test_partner_tag_lead_goes_to_manual_review_with_task_and_no_message(repo, monkeypatch):
    calls = _setup_partner_tag(repo, monkeypatch, ["Интегратор Плюс"])

    asyncio.run(poller.poll_once())

    assert calls["processed"] == []  # клиенту не пишем
    assert calls["manual"] == [401]
    assert calls["tasks"] == [(401, "Партнёр: Интегратор Плюс. Повесить сделку на партнёра.")]
    assert repo.get_deal(401).status == Status.BLOCKED  # бот сделку больше не ведёт


def test_partner_tag_lead_with_several_tags_lists_all(repo, monkeypatch):
    calls = _setup_partner_tag(repo, monkeypatch, ["Альфа", "Бета"])

    asyncio.run(poller.poll_once())

    assert calls["tasks"] == [(401, "Партнёр: Альфа, Бета. Повесить сделку на партнёра.")]


def test_lead_without_tags_processed_as_before(repo, monkeypatch):
    calls = _setup_partner_tag(repo, monkeypatch, [])

    asyncio.run(poller.poll_once())

    assert calls["processed"] == [401]
    assert calls["manual"] == [] and calls["tasks"] == []


def test_partner_tag_lead_does_not_touch_clients_other_deal(repo, monkeypatch):
    """У клиента уже идёт диалог в другой сделке — сделка с тегом партнёра её не блокирует и не
    объединяется с ней: её разбирает Варвара."""
    repo.create_deal_new(300, 900, "Саймон", "marcus3214", None, "Битрикс", "Старый кейс")
    repo.set_awaiting_first_sent(300, "telegram", 555, "2026-12-04T11:00:00+00:00")
    calls = _setup_partner_tag(repo, monkeypatch, ["Альфа"])

    asyncio.run(poller.poll_once())

    assert repo.get_deal(300).status == Status.AWAITING_REPLY_1
    assert calls["blocked"] == []
    assert repo.get_deal(401).status == Status.BLOCKED


def test_partner_tag_lead_survives_amo_failures(repo, monkeypatch):
    calls = _setup_partner_tag(repo, monkeypatch, ["Альфа"], fail_amo=True)

    asyncio.run(poller.poll_once())  # не падает

    assert calls["processed"] == []
    assert repo.get_deal(401).status == Status.BLOCKED
