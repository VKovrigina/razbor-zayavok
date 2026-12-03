"""Своя БД сценария «Партнеры - интеграторы» (data/app_partners.db) — работает внутри main.py, но в
чужие БД (app.db, app_cases.db) не пишет: сценарии остаются развязанными по данным."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from config import settings
from partners.models import Channel, Lead, Status

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _connect():
    Path(settings.db_partners_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_partners_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _row_to_lead(row: sqlite3.Row | None) -> Lead | None:
    if row is None:
        return None
    return Lead(
        lead_id=row["lead_id"],
        contact_id=row["contact_id"],
        name=row["name"],
        telegram_username=row["telegram_username"],
        telegram_peer_id=row["telegram_peer_id"],
        email=row["email"],
        channel=Channel(row["channel"]) if row["channel"] else None,
        status=Status(row["status"]),
        next_action_at=row["next_action_at"],
        in_progress=bool(row["in_progress"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def create_lead(
    lead_id: int, contact_id: int | None, name: str | None,
    telegram_username: str | None, email: str | None,
) -> bool:
    """False — лид уже есть (повторный проход опроса), второй раз не создаём."""
    ts = now_iso()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO leads(lead_id, contact_id, name, telegram_username, email, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (lead_id, contact_id, name, telegram_username, email, Status.NEW.value, ts, ts),
        )
        return cur.rowcount == 1


def lead_exists(lead_id: int) -> bool:
    with _connect() as conn:
        return conn.execute("SELECT 1 FROM leads WHERE lead_id = ?", (lead_id,)).fetchone() is not None


def get_lead(lead_id: int) -> Lead | None:
    with _connect() as conn:
        return _row_to_lead(conn.execute("SELECT * FROM leads WHERE lead_id = ?", (lead_id,)).fetchone())


def get_lead_by_peer(peer_id: int) -> Lead | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM leads WHERE telegram_peer_id = ? ORDER BY created_at DESC LIMIT 1", (peer_id,)
        ).fetchone()
        return _row_to_lead(row)


def get_lead_by_email(email: str) -> Lead | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM leads WHERE lower(email) = lower(?) ORDER BY created_at DESC LIMIT 1", (email,)
        ).fetchone()
        return _row_to_lead(row)


def set_first_sent(lead_id: int, channel: Channel, peer_id: int | None, next_action_at: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE leads SET channel = ?, telegram_peer_id = ?, status = ?, next_action_at = ?, "
            "updated_at = ? WHERE lead_id = ?",
            (channel.value, peer_id, Status.AWAITING_1.value, next_action_at, now_iso(), lead_id),
        )


def advance_to_reminder2(lead_id: int, next_action_at: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE leads SET status = ?, next_action_at = ?, updated_at = ? WHERE lead_id = ?",
            (Status.AWAITING_2.value, next_action_at, now_iso(), lead_id),
        )


def set_status(lead_id: int, status: Status) -> None:
    """Финальные статусы: дальше бот лиду ничего не шлёт сам (next_action_at сбрасывается)."""
    with _connect() as conn:
        conn.execute(
            "UPDATE leads SET status = ?, next_action_at = NULL, updated_at = ? WHERE lead_id = ?",
            (status.value, now_iso(), lead_id),
        )


def reschedule(lead_id: int, next_action_at: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE leads SET next_action_at = ?, updated_at = ? WHERE lead_id = ?",
            (next_action_at, now_iso(), lead_id),
        )


def set_email(lead_id: int, email: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE leads SET email = ?, updated_at = ? WHERE lead_id = ?", (email, now_iso(), lead_id)
        )


def list_due(now_iso_value: str) -> list[Lead]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM leads WHERE status IN (?, ?) AND next_action_at IS NOT NULL "
            "AND next_action_at <= ? ORDER BY next_action_at",
            (Status.AWAITING_1.value, Status.AWAITING_2.value, now_iso_value),
        ).fetchall()
        return [_row_to_lead(r) for r in rows]


def list_by_status(status: Status) -> list[Lead]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM leads WHERE status = ?", (status.value,)).fetchall()
        return [_row_to_lead(r) for r in rows]


def try_lock(lead_id: int) -> bool:
    """Один лид — одна операция за раз: ответ клиента и напоминание не должны пересечься."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE leads SET in_progress = 1 WHERE lead_id = ? AND in_progress = 0", (lead_id,)
        )
        return cur.rowcount == 1


def unlock(lead_id: int) -> None:
    with _connect() as conn:
        conn.execute("UPDATE leads SET in_progress = 0 WHERE lead_id = ?", (lead_id,))


def unlock_all() -> None:
    """При старте: блокировки, оставшиеся от упавшего процесса, иначе лиды зависнут навсегда."""
    with _connect() as conn:
        conn.execute("UPDATE leads SET in_progress = 0")


def log_event(lead_id: int, direction: str, channel: str | None, text: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO events_log(lead_id, ts, direction, channel, text) VALUES (?, ?, ?, ?, ?)",
            (lead_id, now_iso(), direction, channel, text),
        )


def last_outgoing_text(lead_id: int) -> str | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT text FROM events_log WHERE lead_id = ? AND direction = 'out' ORDER BY id DESC LIMIT 1",
            (lead_id,),
        ).fetchone()
        return row[0] if row else None


def get_kv(key: str) -> str | None:
    with _connect() as conn:
        row = conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None


def set_kv(key: str, value: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO kv_store(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
