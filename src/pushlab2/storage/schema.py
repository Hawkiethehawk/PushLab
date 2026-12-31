"""PushLab v2 SQLite WAL 9 表规范化 Schema 定义（Layer 1）。"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1

EXPECTED_TABLES: tuple[str, ...] = (
    "reference_pools",
    "reference_apps",
    "reference_snapshots",
    "inspiration_signals",
    "creative_batches",
    "creative_intents",
    "dispatch_ledger",
    "delivery_assets",
    "audit_logs",
)

WRITE_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL;",
    "PRAGMA synchronous=NORMAL;",
    "PRAGMA busy_timeout=30000;",
    "PRAGMA foreign_keys=ON;",
)

READ_PRAGMAS: tuple[str, ...] = (
    "PRAGMA busy_timeout=30000;",
    "PRAGMA foreign_keys=ON;",
)

SCHEMA_DDL: str = """
CREATE TABLE IF NOT EXISTS reference_pools (
    pool_id         TEXT PRIMARY KEY,
    category_id     TEXT NOT NULL,
    region_code     TEXT NOT NULL,
    language_code   TEXT NOT NULL,
    display_name    TEXT NOT NULL DEFAULT '',
    source_kind     TEXT NOT NULL DEFAULT 'manual',
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reference_pools_cat_reg
    ON reference_pools (category_id, region_code, language_code);

CREATE TABLE IF NOT EXISTS reference_apps (
    app_id          TEXT NOT NULL,
    pool_id         TEXT NOT NULL,
    package_name    TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL,
    store_url       TEXT NOT NULL DEFAULT '',
    region_code     TEXT NOT NULL DEFAULT '',
    rating          REAL,
    installs_label  TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    evidence_json   TEXT NOT NULL DEFAULT '{}',
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    PRIMARY KEY (pool_id, app_id),
    FOREIGN KEY (pool_id) REFERENCES reference_pools (pool_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS reference_snapshots (
    snapshot_id     TEXT PRIMARY KEY,
    pool_id         TEXT NOT NULL,
    category_id     TEXT NOT NULL,
    region_code     TEXT NOT NULL,
    language_code   TEXT NOT NULL,
    snapshot_hash   TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (pool_id) REFERENCES reference_pools (pool_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_reference_snapshots_pool
    ON reference_snapshots (pool_id, created_at DESC);

CREATE TABLE IF NOT EXISTS inspiration_signals (
    signal_id       TEXT PRIMARY KEY,
    snapshot_id     TEXT NOT NULL,
    category_id     TEXT NOT NULL,
    region_code     TEXT NOT NULL,
    language_code   TEXT NOT NULL,
    pillar_id       TEXT NOT NULL,
    angle           TEXT NOT NULL,
    signal_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (snapshot_id) REFERENCES reference_snapshots (snapshot_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_inspiration_signals_snap
    ON inspiration_signals (snapshot_id, pillar_id);

CREATE TABLE IF NOT EXISTS creative_batches (
    batch_id        TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL,
    category_id     TEXT NOT NULL,
    region_code     TEXT NOT NULL,
    language_code   TEXT NOT NULL,
    provider_id     TEXT NOT NULL,
    set_count       INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'planned',
    gate_status     TEXT NOT NULL DEFAULT 'pending',
    plan_json       TEXT NOT NULL DEFAULT '{}',
    gate_json       TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_creative_batches_cat_lang
    ON creative_batches (category_id, language_code, created_at DESC);

CREATE TABLE IF NOT EXISTS creative_intents (
    intent_id       TEXT PRIMARY KEY,
    batch_id        TEXT NOT NULL,
    set_index       INTEGER NOT NULL,
    category_id     TEXT NOT NULL,
    region_code     TEXT NOT NULL,
    language_code   TEXT NOT NULL,
    style_id        TEXT NOT NULL,
    pillar_id       TEXT NOT NULL,
    scene_hash      TEXT NOT NULL,
    fingerprint     TEXT NOT NULL,
    intent_json     TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    FOREIGN KEY (batch_id) REFERENCES creative_batches (batch_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_creative_intents_cooldown
    ON creative_intents (category_id, language_code, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_creative_intents_batch
    ON creative_intents (batch_id, set_index);

CREATE TABLE IF NOT EXISTS dispatch_ledger (
    ledger_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT NOT NULL,
    intent_id           TEXT NOT NULL,
    spec_key            TEXT NOT NULL,
    provider_id         TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL,
    remote_request_id   TEXT NOT NULL DEFAULT '',
    http_status         INTEGER,
    error_message       TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (run_id, intent_id, spec_key),
    FOREIGN KEY (intent_id) REFERENCES creative_intents (intent_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_dispatch_ledger_run_intent
    ON dispatch_ledger (run_id, intent_id);

CREATE TABLE IF NOT EXISTS delivery_assets (
    asset_id          TEXT PRIMARY KEY,
    intent_id         TEXT NOT NULL,
    batch_id          TEXT NOT NULL,
    spec_key          TEXT NOT NULL,
    provider_id       TEXT NOT NULL,
    file_path         TEXT NOT NULL,
    width             INTEGER NOT NULL,
    height            INTEGER NOT NULL,
    file_size_bytes   INTEGER NOT NULL,
    sha256            TEXT NOT NULL,
    observations_json TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL,
    FOREIGN KEY (intent_id) REFERENCES creative_intents (intent_id) ON DELETE CASCADE,
    FOREIGN KEY (batch_id) REFERENCES creative_batches (batch_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_delivery_assets_batch
    ON delivery_assets (batch_id, intent_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT,
    intent_id       TEXT,
    actor           TEXT NOT NULL DEFAULT 'system',
    event_type      TEXT NOT NULL,
    severity        TEXT NOT NULL DEFAULT 'info',
    payload_json    TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_batch_time
    ON audit_logs (batch_id, created_at DESC);
"""


def apply_write_pragmas(conn: sqlite3.Connection) -> None:
    """对写连接启用 WAL、NORMAL 同步、30s 忙等待与外键约束。"""
    for pragma in WRITE_PRAGMAS:
        conn.execute(pragma)


def apply_read_pragmas(conn: sqlite3.Connection) -> None:
    """对只读连接启用 30s 忙等待与外键约束。"""
    for pragma in READ_PRAGMAS:
        conn.execute(pragma)


def init_schema(conn: sqlite3.Connection) -> None:
    """幂等初始化 9 张规范化数据表与索引。"""
    apply_write_pragmas(conn)
    conn.executescript(SCHEMA_DDL)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
    conn.commit()
