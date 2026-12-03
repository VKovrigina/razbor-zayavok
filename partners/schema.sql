CREATE TABLE IF NOT EXISTS leads (
    lead_id           INTEGER PRIMARY KEY,
    contact_id        INTEGER,
    name              TEXT,
    telegram_username TEXT,
    telegram_peer_id  INTEGER,
    email             TEXT,
    channel           TEXT,
    status            TEXT NOT NULL,
    next_action_at    TEXT,
    in_progress       INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_leads_peer ON leads(telegram_peer_id);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS idx_leads_due ON leads(status, next_action_at);

CREATE TABLE IF NOT EXISTS events_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id   INTEGER NOT NULL,
    ts        TEXT NOT NULL,
    direction TEXT NOT NULL,
    channel   TEXT,
    text      TEXT
);

CREATE INDEX IF NOT EXISTS idx_partner_events_lead ON events_log(lead_id);

CREATE TABLE IF NOT EXISTS kv_store (
    key   TEXT PRIMARY KEY,
    value TEXT
);
