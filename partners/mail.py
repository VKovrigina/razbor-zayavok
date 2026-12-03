"""Почта сценария «Партнеры - интеграторы» — тот же ящик, что у клиентского сценария."""
from __future__ import annotations

from pathlib import Path

from email_channel.sender import send_email_sync


def send(to: str, subject: str, body: str, attachment: Path | None = None) -> None:
    send_email_sync(to, subject, body, attachment)
