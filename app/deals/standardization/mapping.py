# feature 2: map row labels to the standard template and build standard values in code

import json
import re
from functools import lru_cache
from pathlib import Path

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.deals.audit.events import log
from app.deals.model_client import NeedsReview, call_json, confidence_of, groq_enabled, require

TEMPLATE_PATH = Path(__file__).with_name("standard_template.json")
MAPPED_STATEMENTS = ("income_statement", "balance_sheet", "adjustments")
APPROVAL_THRESHOLD = 0.8


@lru_cache(maxsize=1)
def _template_file():
    return json.loads(TEMPLATE_PATH.read_text())


def template():
    return {item["key"]: item for item in _template_file()["items"]}


def other_rows():
    return [normalize(label) for label in _template_file().get("other_rows", [])]


def normalize(label):
    return re.sub(r"[^a-z0-9&]+", " ", str(label).casefold().replace("'", "")).strip()


def contains_phrase(text, phrase):
    return re.search(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])", text) is not None


@lru_cache(maxsize=8)
def _alias_index(statement):
    aliases = [
        (normalize(alias), key)
        for key, item in template().items()
        if statement is None or item["statement"] == statement
        for alias in item.get("aliases", [])
    ]
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4))
    vectors = vectorizer.fit_transform([alias for alias, _ in aliases])
    return aliases, vectorizer, vectors


def offline_match(label, statement):
    """Deterministic stand-in for the model when no Groq key is set."""
    statement = statement if statement in MAPPED_STATEMENTS else None
    aliases, vectorizer, vectors = _alias_index(statement)
    text = normalize(label)
    for alias, key in aliases:
        if text == alias:
            return key, 0.95, f"Exact match for a known label ('{alias}')."
    contained = [(alias, key) for alias, key in aliases if contains_phrase(text, alias)]
    if contained:
        alias, key = max(contained, key=lambda pair: len(pair[0]))
        return key, 0.85, f"Label contains '{alias}'."
    for key, item in template().items():
        if statement and item["statement"] != statement:
            continue
        for hint in item.get("hints", []):
            if contains_phrase(text, normalize(hint)):
                return key, 0.6, f"Only a loose hint ('{hint}') suggests {item['display'].lower()}."
    for other in other_rows():
        if contains_phrase(text, other):
            return None, 0.9, f"'{other}' rows are not part of the standard template."
    scores = cosine_similarity(vectorizer.transform([text]), vectors)[0]
    best = scores.argmax()
    if scores[best] >= 0.55:
        alias, key = aliases[best]
        return key, round(min(0.75, float(scores[best])), 2), f"Similar wording to '{alias}'."
    if scores[best] >= 0.35:
        return None, 0.5, "Partly resembles a template item; check whether it belongs."
    return None, 0.9, "No template item matches this label."


MAPPING_PROMPT = (
    "You map row labels from a company's financial statements to a standard template. "
    "You see labels only, never numbers. For every label return one entry. "
    "Return {\"mappings\": [{\"source_row_label\": exact label, \"standard_line_item\": a template key or null, "
    "\"confidence\": 0 to 1, \"reason\": one short sentence}]}. "
    "Use null for subtotals or rows that match no template key. Several labels may map to the same key "
    "(their values are summed). Map one-off costs added back to EBITDA to addback_items."
)


def mapping_validator(labels):
    def validate(reply):
        require(isinstance(reply, dict) and isinstance(reply.get("mappings"), list), "expected mappings list")
        result = {}
        for entry in reply["mappings"]:
            require(isinstance(entry, dict), "each mapping must be an object")
            label = entry.get("source_row_label")
            require(label in labels, f"unknown label {label!r}")
            key = entry.get("standard_line_item")
            require(key is None or key in template(), f"unknown template key {key!r}")
            reason = entry.get("reason") or ""
            require(isinstance(reason, str), "reason must be text")
            result[label] = (key, confidence_of(entry.get("confidence")), reason.strip()[:300])
        require(set(result) == set(labels), "every label needs a mapping")
        return result
    return validate


def learned_mappings(db, labels):
    """Labels an analyst already approved on any deal, newest first."""
    learned = {}
    for label in labels:
        row = db.execute(
            "SELECT m.standard_line_item, d.company_name FROM mappings m JOIN deals d ON d.id = m.deal_id"
            " WHERE lower(m.source_row_label) = lower(?) AND m.status IN ('approved', 'edited')"
            " AND (m.approved_by IS NULL OR m.approved_by != 'learned') ORDER BY m.id DESC LIMIT 1",
            (label,),
        ).fetchone()
        if row:
            learned[label] = row
    return learned


def map_sheet(db, deal_id, file_id, sheet_name, statement):
    labels = list(dict.fromkeys(
        row["row_label"]
        for row in db.execute(
            "SELECT row_label FROM cells WHERE file_id = ? AND sheet_name = ? AND value_num IS NOT NULL"
            " AND row_label IS NOT NULL ORDER BY row_num",
            (file_id, sheet_name),
        )
    ))
    if not labels:
        return

    learned = learned_mappings(db, labels)
    for label, row in learned.items():
        db.execute(
            "INSERT INTO mappings (deal_id, file_id, source_row_label, sheet_name, standard_line_item, confidence, reason, status, approved_by)"
            " VALUES (?, ?, ?, ?, ?, 1.0, ?, 'approved', 'learned')",
            (deal_id, file_id, label, sheet_name, row["standard_line_item"],
             f"Approved earlier on {row['company_name']}."),
        )
        log(db, deal_id, "system", "mapping reused", {
            "sheet": sheet_name, "label": label, "standard_line_item": row["standard_line_item"],
        })

    remaining = [label for label in labels if label not in learned]
    if not remaining:
        return
    keys = [
        {"key": key, "name": item["display"], "statement": item["statement"]}
        for key, item in template().items()
    ]
    try:
        suggestions = call_json(
            db, deal_id, "spreading", MAPPING_PROMPT,
            {"sheet_name": sheet_name, "statement_type": statement, "row_labels": remaining, "template": keys},
            mapping_validator(set(remaining)),
            lambda: {label: offline_match(label, statement) for label in remaining},
        )
    except NeedsReview:
        suggestions = {label: (None, 0.0, "The model reply failed validation twice. Needs review.") for label in remaining}

    actor = "llm" if groq_enabled(db, deal_id) else "system"
    for label in remaining:
        key, confidence, reason = suggestions[label]
        db.execute(
            "INSERT INTO mappings (deal_id, file_id, source_row_label, sheet_name, standard_line_item, confidence, reason, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'suggested')",
            (deal_id, file_id, label, sheet_name, key, confidence, reason),
        )
        log(db, deal_id, actor, "mapping suggested", {
            "sheet": sheet_name, "label": label, "standard_line_item": key, "confidence": confidence,
        })


def map_deal(db, deal_id):
    for sheet in db.execute(
        "SELECT st.file_id, st.sheet_name, st.statement_type FROM sheet_types st JOIN files f ON f.id = st.file_id"
        " WHERE f.deal_id = ? ORDER BY f.id, st.rowid",
        (deal_id,),
    ).fetchall():
        if sheet["statement_type"] in MAPPED_STATEMENTS:
            map_sheet(db, deal_id, sheet["file_id"], sheet["sheet_name"], sheet["statement_type"])


def is_active(mapping):
    """A mapping feeds the numbers once approved, or when the suggestion is confident."""
    return mapping["status"] in ("approved", "edited") or mapping["confidence"] >= APPROVAL_THRESHOLD


def build_standard_values(db, deal_id):
    """Sum mapped rows within a sheet. When several sheets report the same item, use the first sheet
    in workbook order and keep the others as alternates, so a summary tab never doubles a total."""
    db.execute("DELETE FROM standard_values WHERE deal_id = ?", (deal_id,))
    order = {
        (row["file_id"], row["sheet_name"]): index
        for index, row in enumerate(db.execute(
            "SELECT st.file_id, st.sheet_name FROM sheet_types st JOIN files f ON f.id = st.file_id"
            " WHERE f.deal_id = ? ORDER BY st.file_id, st.rowid", (deal_id,)
        ))
    }
    totals = {}  # (item, period) -> {(file_id, sheet): (value, ids)}
    for mapping in db.execute(
        "SELECT * FROM mappings WHERE deal_id = ? AND standard_line_item IS NOT NULL", (deal_id,)
    ).fetchall():
        if not is_active(mapping):
            continue
        sheet = (mapping["file_id"], mapping["sheet_name"])
        for cell in db.execute(
            "SELECT id, period, value_num FROM cells WHERE file_id = ? AND sheet_name = ? AND row_label = ?"
            " AND period IS NOT NULL AND value_num IS NOT NULL",
            (mapping["file_id"], mapping["sheet_name"], mapping["source_row_label"]),
        ):
            by_sheet = totals.setdefault((mapping["standard_line_item"], cell["period"]), {})
            value, ids = by_sheet.get(sheet, (0.0, []))
            by_sheet[sheet] = (value + cell["value_num"], ids + [cell["id"]])
    for (item, period), by_sheet in totals.items():
        sheets = sorted(by_sheet, key=lambda key: order.get(key, len(order)))
        value, ids = by_sheet[sheets[0]]
        alternates = [
            {"sheet": sheet_name, "value": round(by_sheet[(file_id, sheet_name)][0], 6), "cells": by_sheet[(file_id, sheet_name)][1]}
            for file_id, sheet_name in sheets[1:]
        ]
        db.execute(
            "INSERT INTO standard_values (deal_id, standard_line_item, period, value, source_cell_ids, sheet_name, alternates)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (deal_id, item, period, round(value, 6), json.dumps(ids), sheets[0][1], json.dumps(alternates)),
        )


def deal_periods(db, deal_id):
    """Periods that appear in any mapped sheet, oldest first."""
    rows = db.execute(
        "SELECT DISTINCT c.period FROM cells c JOIN files f ON f.id = c.file_id"
        " JOIN sheet_types st ON st.file_id = c.file_id AND st.sheet_name = c.sheet_name"
        " WHERE f.deal_id = ? AND c.period IS NOT NULL AND st.statement_type IN ('income_statement', 'balance_sheet', 'adjustments')",
        (deal_id,),
    )
    return sorted(row["period"] for row in rows)


def values_table(db, deal_id):
    """{item: {period: {'value': float, 'cells': [ids]}}}"""
    table = {}
    for row in db.execute("SELECT * FROM standard_values WHERE deal_id = ?", (deal_id,)):
        table.setdefault(row["standard_line_item"], {})[row["period"]] = {
            "value": row["value"], "cells": json.loads(row["source_cell_ids"]),
            "sheet": row["sheet_name"], "alternates": json.loads(row["alternates"] or "[]"),
        }
    return table
