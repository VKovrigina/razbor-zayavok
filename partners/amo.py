"""amoCRM для сценария «Партнеры - интеграторы»: воронка 10805174, ник Telegram — в поле
контакта (а не сделки, как у клиентов), почта — стандартное поле EMAIL контакта."""
from __future__ import annotations

import time

from amo.actions import clean_username, get_field_value
from amo.client import amo_client
from config import settings


def list_leads(stage_id: int) -> list[dict]:
    return amo_client.get_leads_in_stage(settings.partners_pipeline_id, stage_id)


def lead_to_data(lead: dict) -> dict:
    contacts = (lead.get("_embedded") or {}).get("contacts") or []
    contact_id = contacts[0]["id"] if contacts else None
    name = telegram = email = None
    if contact_id:
        contact = amo_client.get_contact(contact_id)
        name = contact.get("name")
        telegram = get_field_value(contact, field_id=settings.partners_field_id_telegram)
        email = get_field_value(contact, field_code="EMAIL")
    return {
        "lead_id": lead["id"],
        "contact_id": contact_id,
        "name": name,
        "telegram_username": clean_username(telegram),
        "email": (email or "").strip().lower() or None,
    }


def move_lead(lead_id: int, stage_id: int) -> None:
    amo_client.update_lead_status(lead_id, stage_id)


def get_lead_status(lead_id: int) -> int | None:
    return amo_client.get_lead(lead_id).get("status_id")


def create_task(lead_id: int, text: str) -> None:
    amo_client.create_task(lead_id, settings.amocrm_varvara_user_id, text, int(time.time()) + 3600)


def add_contact_email(contact_id: int, email: str) -> None:
    """Добавляет почту к контакту, НЕ стирая уже записанные: PATCH custom_fields_values заменяет
    все значения поля целиком, поэтому сначала читаем текущие."""
    contact = amo_client.get_contact(contact_id)
    current = []
    for field in contact.get("custom_fields_values") or []:
        if field.get("field_code") == "EMAIL":
            current = [v.get("value") for v in field.get("values") or [] if v.get("value")]
    if email.lower() in (v.lower() for v in current):
        return
    values = [{"value": v, "enum_code": "WORK"} for v in current] + [{"value": email, "enum_code": "WORK"}]
    amo_client.patch(
        f"/api/v4/contacts/{contact_id}",
        {"custom_fields_values": [{"field_code": "EMAIL", "values": values}]},
    )
