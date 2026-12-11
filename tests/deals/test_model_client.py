# model calls: strict schema, one retry, then "needs review"; every call is logged

import json

import pytest

from app.deals import storage
from app.deals import model_client
from app.deals.outputs.documents import memo_validator
from app.deals.pitch_vs_reality.claims import extract_claims
from app.deals.standardization.mapping import mapping_validator


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    replies = []

    def ask(system, payload):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(model_client, "ask_model", ask)
    return replies


def validate(reply):
    model_client.require(reply.get("ok") is True, "bad")
    return reply


def logged(db, action):
    return [json.loads(r["payload_json"]) for r in db.execute("SELECT payload_json FROM audit_log WHERE action = ?", (action,))]


def test_offline_fallback_is_used_and_logged(db):
    deal_id = storage.create_deal(db, "X")
    assert model_client.call_json(db, deal_id, "p", "s", {"a": 1}, validate, lambda: {"offline": True}) == {"offline": True}
    entry = logged(db, "llm call")[0]
    assert entry["model"] == "offline-rules" and entry["prompt"] == "p" and entry["input_hash"]


def test_retry_once_then_succeed(db, fake_model):
    deal_id = storage.create_deal(db, "X")
    fake_model.extend([{"ok": False}, {"ok": True}])
    assert model_client.call_json(db, deal_id, "p", "s", {}, validate, lambda: None) == {"ok": True}
    assert logged(db, "llm call")[0]["attempts"] == 2


def test_two_bad_replies_need_review(db, fake_model):
    deal_id = storage.create_deal(db, "X")
    fake_model.extend([ValueError("not json"), {"ok": False}])
    with pytest.raises(model_client.NeedsReview):
        model_client.call_json(db, deal_id, "p", "s", {}, validate, lambda: None)
    assert logged(db, "llm call failed")[0]["output"] == "needs review"


def test_mapping_validator_rejects_unknown_keys_and_missing_labels():
    validate_map = mapping_validator({"Net sales", "COGS"})
    good = {"mappings": [
        {"source_row_label": "Net sales", "standard_line_item": "revenue", "confidence": 0.9, "reason": "x"},
        {"source_row_label": "COGS", "standard_line_item": "cost_of_goods_sold", "confidence": 0.9, "reason": "x"},
    ]}
    assert validate_map(good)["Net sales"][0] == "revenue"
    bad_key = json.loads(json.dumps(good))
    bad_key["mappings"][0]["standard_line_item"] = "sales_revenue"
    with pytest.raises(ValueError):
        validate_map(bad_key)
    with pytest.raises(ValueError):
        validate_map({"mappings": good["mappings"][:1]})


def test_memo_drops_risks_without_a_real_flag():
    memo = memo_validator({7})({
        "overview": "Fine.",
        "top_risks": [{"text": "Real risk.", "flag_id": 7}, {"text": "Made up.", "flag_id": 99}, {"text": "No id."}],
        "open_questions": ["Why?"],
    })
    assert memo["top_risks"] == [{"text": "Real risk.", "flag_id": 7}]
    assert memo["dropped_risks"] == 2


def test_hallucinated_cim_quote_is_discarded(db, fake_model):
    deal_id = storage.create_deal(db, "X")
    file_id = db.execute("INSERT INTO files (deal_id, filename, type, uploaded_at) VALUES (?, 'c.pdf', 'pdf', 'now')", (deal_id,)).lastrowid
    db.execute("INSERT INTO pdf_pages (file_id, page_number, text) VALUES (?, 1, 'Revenue grew 25% in FY2025.')", (file_id,))
    fake_model.append({"claims": [
        {"metric": "revenue_growth", "period": "FY2025", "claimed_value": 25, "unit": "%", "exact_quote": "Revenue grew 25% in FY2025.", "page_number": 1},
        {"metric": "ebitda_margin", "period": "FY2025", "claimed_value": 30, "unit": "%", "exact_quote": "EBITDA margin reached 30%.", "page_number": 1},
    ]})
    extract_claims(db, deal_id)
    assert [r["metric"] for r in db.execute("SELECT metric FROM claims")] == ["revenue_growth"]
    assert logged(db, "claim discarded")[0]["exact_quote"] == "EBITDA margin reached 30%."
