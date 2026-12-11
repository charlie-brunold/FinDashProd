# feature 4: check the seller's add-backs to ebitda
# code does every number and every flag; the model only labels each add-back and writes a short note

import re

from app.deals.health_check.rules import TIE_OUT_TOLERANCE, flag, fmt_money, fmt_pct, sync_flags
from app.deals.model_client import NeedsReview, call_json, confidence_of, require, text_of
from app.deals.standardization.mapping import is_active, values_table

SIZE_LIMIT = 0.10
CATEGORIES = ("one_time", "recurring", "owner_related", "unclear")
CATEGORY_NAMES = {
    "one_time": "One-time",
    "recurring": "Recurring",
    "owner_related": "Owner-related",
    "unclear": "Unclear",
}
FILLER = re.compile(r"\b(one ?time|non ?recurring|nonrecurring|fy ?\d{2,4}|\d{4}|costs?|expenses?)\b")


def label_key(label):
    """Labels that differ only by case, punctuation or words like 'one-time' count as the same cost."""
    text = re.sub(r"[^a-z0-9]+", " ", label.casefold())
    return " ".join(FILLER.sub(" ", text).split())


def addback_rows(db, deal_id):
    rows = []
    for mapping in db.execute(
        "SELECT * FROM mappings WHERE deal_id = ? AND standard_line_item = 'addback_items' ORDER BY id", (deal_id,)
    ).fetchall():
        if not is_active(mapping):
            continue
        amounts = {}
        for cell in db.execute(
            "SELECT id, period, value_num FROM cells WHERE file_id = ? AND sheet_name = ? AND row_label = ?"
            " AND period IS NOT NULL AND value_num IS NOT NULL",
            (mapping["file_id"], mapping["sheet_name"], mapping["source_row_label"]),
        ):
            value, ids = amounts.get(cell["period"], (0.0, []))
            amounts[cell["period"]] = (value + cell["value_num"], ids + [cell["id"]])
        rows.append({"mapping": mapping, "label": mapping["source_row_label"], "amounts": amounts})
    return rows


def offline_note(label, facts):
    text = label.casefold()
    if any(word in text for word in ("owner", "personal", "family", "founder", "ceo's", "shareholder")):
        return {"category": "owner_related", "confidence": 0.85,
                "note": "This looks like a cost tied to the owner personally. A buyer may stop paying it, but check that it is not a real business cost."}
    if facts["periods_with_amount"] >= 2:
        return {"category": "recurring", "confidence": 0.9,
                "note": f"The seller calls this one-time, but it appears in {facts['periods_with_amount']} periods. A cost that keeps coming back is part of normal running costs."}
    if any(word in text for word in ("settlement", "lawsuit", "litigation", "relocation", "pre-opening", "pre opening", "restructuring", "severance", "one-time", "one time")):
        return {"category": "one_time", "confidence": 0.8,
                "note": "This reads like a single event. Ask for the invoice or agreement to confirm it will not happen again."}
    return {"category": "unclear", "confidence": 0.5,
            "note": "The label does not say what the cost was. Ask the seller what it covers before accepting it."}


NOTE_PROMPT = (
    "You review one EBITDA add-back claimed by a company's seller. You get the label and facts that code already "
    "computed. Do not compute or restate any new numbers. Return {\"category\": one of one_time, recurring, "
    "owner_related, unclear, \"confidence\": 0 to 1, \"note\": one or two plain-English sentences for a non-finance reader}."
)


def validate_note(reply):
    require(isinstance(reply, dict), "expected an object")
    require(reply.get("category") in CATEGORIES, "unknown category")
    return {"category": reply["category"], "confidence": confidence_of(reply.get("confidence")),
            "note": text_of(reply.get("note"), 400)}


def review_addbacks(db, deal_id):
    values = values_table(db, deal_id)
    reported = {period: entry["value"] for period, entry in values.get("reported_ebitda", {}).items()}
    adjusted = values.get("adjusted_ebitda", {})
    rows = addback_rows(db, deal_id)
    flags = []

    # recurring: the same cost under the same or near-identical label in two or more periods
    groups = {}
    for row in rows:
        for period, (value, ids) in row["amounts"].items():
            if value:
                groups.setdefault(label_key(row["label"]), {}).setdefault(period, []).extend(ids)
    for row in rows:
        periods = groups.get(label_key(row["label"]), {})
        row["periods_with_amount"] = len(periods)
        if len(periods) >= 2:
            flags.append(flag(
                f"addback:recurring:{label_key(row['label'])}", "addback", "high",
                f"Recurring 'one-time' cost: '{row['label']}' is added back in {len(periods)} periods",
                {"label": row["label"], "periods": sorted(periods), "amounts": {p: v for p, (v, _) in row["amounts"].items()}},
                cells=[cell for ids in periods.values() for cell in ids],
            ))

    # size: one add-back above 10% of reported ebitda
    for row in rows:
        large = {
            period: value / reported[period]
            for period, (value, _) in row["amounts"].items()
            if reported.get(period) and value / reported[period] > SIZE_LIMIT
        }
        row["share"] = {
            period: (value / reported[period] if reported.get(period) else None)
            for period, (value, _) in row["amounts"].items()
        }
        if large:
            worst = max(large, key=large.get)
            flags.append(flag(
                f"addback:size:{row['mapping']['id']}", "addback", "medium",
                f"'{row['label']}' is {fmt_pct(large[worst])} of reported EBITDA in {worst}",
                {"label": row["label"], "share_of_reported_ebitda": large, "limit": SIZE_LIMIT},
                cells=[c for period in large for c in row["amounts"][period][1]]
                + [c for period in large for c in values["reported_ebitda"][period]["cells"]],
            ))

    # math: reported ebitda plus every add-back should equal the seller's adjusted ebitda
    for period, entry in sorted(adjusted.items()):
        if period not in reported:
            continue
        added = sum(row["amounts"].get(period, (0, []))[0] for row in rows)
        expected = reported[period] + added
        difference = entry["value"] - expected
        if abs(difference) > TIE_OUT_TOLERANCE * max(abs(expected), 1):
            flags.append(flag(
                f"addback:math:{period}", "addback", "high",
                f"Adjusted EBITDA for {period} is {fmt_money(entry['value'])}, but reported EBITDA plus add-backs is {fmt_money(expected)}",
                {"period": period, "reported_ebitda": reported[period], "addbacks_total": added,
                 "expected_adjusted_ebitda": expected, "seller_adjusted_ebitda": entry["value"], "difference": difference},
                cells=entry["cells"] + values["reported_ebitda"][period]["cells"]
                + [c for row in rows for c in row["amounts"].get(period, (0, []))[1]],
            ))

    sync_flags(db, deal_id, ("addback",), flags)

    # one model note per add-back, written once; the analyst's accept or reject choice is kept
    for row in rows:
        mapping_id = row["mapping"]["id"]
        if db.execute("SELECT 1 FROM addback_reviews WHERE mapping_id = ?", (mapping_id,)).fetchone():
            continue
        facts = {
            "label": row["label"],
            "amounts_by_period": {p: v for p, (v, _) in sorted(row["amounts"].items())},
            "share_of_reported_ebitda": {p: round(s, 4) for p, s in row["share"].items() if s is not None},
            "periods_with_amount": row["periods_with_amount"],
            "appears_in_multiple_periods": row["periods_with_amount"] >= 2,
        }
        try:
            note = call_json(db, deal_id, "addback_note", NOTE_PROMPT, facts, validate_note,
                             lambda: offline_note(row["label"], facts))
        except NeedsReview:
            note = {"category": "unclear", "confidence": 0.0, "note": "Needs review: the model reply failed validation."}
        db.execute(
            "INSERT INTO addback_reviews (mapping_id, deal_id, category, note, confidence) VALUES (?, ?, ?, ?, ?)",
            (mapping_id, deal_id, note["category"], note["note"], note["confidence"]),
        )


def addback_summary(db, deal_id):
    """Everything the Add-backs tab shows, computed by code."""
    values = values_table(db, deal_id)
    reported = values.get("reported_ebitda", {})
    seller = values.get("adjusted_ebitda", {})
    rows = addback_rows(db, deal_id)
    reviews = {
        row["mapping_id"]: row
        for row in db.execute("SELECT * FROM addback_reviews WHERE deal_id = ?", (deal_id,))
    }
    flag_rows = db.execute(
        "SELECT id, rule_key, severity, title, status FROM flags WHERE deal_id = ? AND category = 'addback'", (deal_id,)
    ).fetchall()
    periods = sorted({p for row in rows for p in row["amounts"]} | set(reported) | set(seller))
    for row in rows:
        mapping_id = row["mapping"]["id"]
        row["review"] = reviews.get(mapping_id)
        row["flags"] = [
            f for f in flag_rows
            if f["rule_key"] in (f"addback:recurring:{label_key(row['label'])}", f"addback:size:{mapping_id}")
        ]
        row["share"] = {
            period: (value / reported[period]["value"] if period in reported and reported[period]["value"] else None)
            for period, (value, _) in row["amounts"].items()
        }
    totals = []
    for period in periods:
        base = reported.get(period)
        kept = [
            row["amounts"][period]
            for row in rows
            if period in row["amounts"] and (not row["review"] or row["review"]["decision"] == "accepted")
        ]
        totals.append({
            "period": period,
            "reported": base,
            "seller": seller.get(period),
            "analyst": (base["value"] + sum(value for value, _ in kept)) if base else None,
            "analyst_cells": (base["cells"] + [c for _, ids in kept for c in ids]) if base else [],
        })
    return {"rows": rows, "periods": periods, "totals": totals, "math_flags": [f for f in flag_rows if f["rule_key"].startswith("addback:math:")]}
