"""Разбор ответа партнёра через Claude: согласие / отказ / другое. Без ключа Anthropic — «другое»
(ответ уходит Варваре): разбор по ключевым словам намеренно не делаем."""
from __future__ import annotations

import logging

import anthropic

from config import settings
from partners.models import ReplyKind

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """Ты помогаешь куратору партнёрской программы Альбато разобрать ответ кандидата в
партнёры-интеграторы. Кандидату прислали условия программы и спросили, отправить ли ему доступ к
обучению на почту («Отправляю?»), либо спросили, на какую почту отправить доступ, либо напомнили:
«актуально ли для вас партнёрство? Могу отправить доступ к обучению». Тебе передаётся последнее
сообщение бота и ответ кандидата.

Категории:
- "agree" — кандидат согласен получить доступ к обучению: «да», «отправляйте», «давайте», «ок»,
  «актуально», или просто присылает адрес почты в ответ на вопрос «на какую почту?», или
  соглашается и указывает другую почту.
- "refuse" — кандидат отказывается от партнёрства или обучения: «нет, спасибо», «не актуально»,
  «передумал», «не интересно».
- "other" — всё остальное: вопрос (о стоимости, сроках, условиях), просьба созвониться, неясная
  реплика, согласие с оговорками или условиями, любое сомнение.

Если сомневаешься — выбирай "other": ответ посмотрит человек.
Всегда вызывай инструмент classify_partner_reply ровно один раз."""

_TOOL = {
    "name": "classify_partner_reply",
    "description": "Классифицировать ответ кандидата в партнёры.",
    "input_schema": {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": ["agree", "refuse", "other"]}},
        "required": ["kind"],
    },
}

_client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=60.0)


def classify_reply(text: str, last_bot_message: str | None) -> ReplyKind:
    if not settings.anthropic_api_key:
        logger.warning("ANTHROPIC_API_KEY не задан — ответ партнёра передаётся Варваре без разбора")
        return ReplyKind.OTHER
    response = _client.messages.create(
        model=settings.anthropic_model,
        max_tokens=100,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        tools=[_TOOL],
        tool_choice={"type": "tool", "name": "classify_partner_reply"},
        messages=[{
            "role": "user",
            "content": f"Последнее сообщение бота:\n{last_bot_message or '—'}\n\nОтвет кандидата:\n{text}",
        }],
    )
    for block in response.content:
        if block.type == "tool_use" and block.name == "classify_partner_reply":
            return ReplyKind(block.input["kind"])
    raise RuntimeError("Claude не вернул классификацию ответа партнёра")
