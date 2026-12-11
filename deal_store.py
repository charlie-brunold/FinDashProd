# sqlite storage for the deal workspace
# the quarterly review in main.py stays stateless; only the /deals pages use this database

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(__file__).with_name("instance") / "findash.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,  -- never reuse a deleted deal's id in links
    company_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('xlsx', 'pdf')),
    uploaded_at TEXT NOT NULL
);
-- value_num is a FinDash addition: the parsed number next to the raw cell text
CREATE TABLE IF NOT EXISTS cells (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    cell_ref TEXT NOT NULL,
    row_num INTEGER NOT NULL,
    col_num INTEGER NOT NULL,
    row_label TEXT,
    period TEXT,
    raw_value TEXT NOT NULL,
    value_num REAL
);
CREATE INDEX IF NOT EXISTS cells_sheet ON cells(file_id, sheet_name);
CREATE TABLE IF NOT EXISTS pdf_pages (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    page_number INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sheet_types (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    sheet_name TEXT NOT NULL,
    statement_type TEXT NOT NULL,
    confidence REAL NOT NULL,
    PRIMARY KEY (file_id, sheet_name)
);
CREATE TABLE IF NOT EXISTS mappings (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    source_row_label TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    standard_line_item TEXT,
    confidence REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('suggested', 'approved', 'edited')),
    approved_by TEXT
);
CREATE TABLE IF NOT EXISTS standard_values (
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    standard_line_item TEXT NOT NULL,
    period TEXT NOT NULL,
    value REAL NOT NULL,
    source_cell_ids TEXT NOT NULL,
    sheet_name TEXT,
    alternates TEXT NOT NULL DEFAULT '[]',  -- the same item reported on other sheets, never added in
    PRIMARY KEY (deal_id, standard_line_item, period)
);
-- rule_key keeps a flag's id and status stable when the checks run again
CREATE TABLE IF NOT EXISTS flags (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    rule_key TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('missing', 'tie_out', 'swing', 'addback', 'pitch_mismatch')),
    severity TEXT NOT NULL CHECK (severity IN ('high', 'medium', 'low')),
    title TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    source_refs TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'dismissed', 'resolved')),
    UNIQUE (deal_id, rule_key)
);
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    flag_id INTEGER NOT NULL REFERENCES flags(id) ON DELETE CASCADE,
    text TEXT NOT NULL
);
-- FinDash additions: add-back notes and analyst decisions, CIM claims, and the saved memo
CREATE TABLE IF NOT EXISTS addback_reviews (
    mapping_id INTEGER PRIMARY KEY REFERENCES mappings(id) ON DELETE CASCADE,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    note TEXT NOT NULL,
    confidence REAL NOT NULL,
    decision TEXT NOT NULL DEFAULT 'accepted' CHECK (decision IN ('accepted', 'rejected'))
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    metric TEXT NOT NULL,
    period TEXT,
    claimed_value REAL NOT NULL,
    unit TEXT NOT NULL,
    exact_quote TEXT NOT NULL,
    page_number INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memos (
    deal_id INTEGER PRIMARY KEY REFERENCES deals(id) ON DELETE CASCADE,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY,
    deal_id INTEGER REFERENCES deals(id) ON DELETE CASCADE,
    actor TEXT NOT NULL CHECK (actor IN ('user', 'system', 'llm')),
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    timestamp TEXT NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_path():
    return Path(os.environ.get("FINDASH_DB") or DEFAULT_DB)


def connect(path=None):
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    # databases made before sheet_name and alternates existed get the new columns
    columns = {row["name"] for row in db.execute("PRAGMA table_info(standard_values)")}
    if "alternates" not in columns:
        db.execute("ALTER TABLE standard_values ADD COLUMN sheet_name TEXT")
        db.execute("ALTER TABLE standard_values ADD COLUMN alternates TEXT NOT NULL DEFAULT '[]'")
    return db


def log(db, deal_id, actor, action, payload=None):
    db.execute(
        "INSERT INTO audit_log (deal_id, actor, action, payload_json, timestamp) VALUES (?, ?, ?, ?, ?)",
        (deal_id, actor, action, json.dumps(payload or {}, default=str), now()),
    )


def create_deal(db, company_name):
    cursor = db.execute(
        "INSERT INTO deals (company_name, created_at) VALUES (?, ?)",
        (company_name, now()),
    )
    log(db, cursor.lastrowid, "user", "deal created", {"company_name": company_name})
    return cursor.lastrowid
