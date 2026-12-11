import json
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(db, deal_id, actor, action, payload=None):
    db.execute(
        "INSERT INTO audit_log (deal_id, actor, action, payload_json, timestamp) VALUES (?, ?, ?, ?, ?)",
        (deal_id, actor, action, json.dumps(payload or {}, default=str), now()),
    )


def list_entries(db, deal_id):
    rows = db.execute(
        "SELECT * FROM audit_log WHERE deal_id = ? ORDER BY id DESC LIMIT 400", (deal_id,)
    ).fetchall()
    return [{**dict(row), "payload": json.loads(row["payload_json"])} for row in rows]
