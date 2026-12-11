# feature 5: compare the seller's pitch deck (CIM) with the spreadsheet
# the model only finds claims and quotes them; code checks each quote against the page text and redoes the math

import re

from app.deals.upload.parsers import normalize_period
from app.deals.audit.events import log
from app.deals.health_check.rules import flag, fmt_money, gross_margin, ebitda_margin, load_facts, previous_period, sync_flags
from app.deals.model_client import NeedsReview, call_json, require

METRICS = ("revenue", "revenue_growth", "gross_margin", "ebitda", "ebitda_margin", "other")
METRIC_NAMES = {
    "revenue": "Revenue", "revenue_growth": "Revenue growth", "gross_margin": "Gross margin",
    "ebitda": "EBITDA", "ebitda_margin": "EBITDA margin", "other": "Other",
}
PERCENT_GAP = 2.0  # percentage points
DOLLAR_GAP = 0.03  # share of the spreadsheet value
CHUNK = 6000


def squash(text):
    return " ".join(str(text).split()).casefold()


def quote_on_page(quote, page_text):
    return bool(quote.strip()) and squash(quote) in squash(page_text)


# ---- offline claim finder ----

SCALE = {"million": 1e6, "m": 1e6, "mm": 1e6, "billion": 1e9, "bn": 1e9, "thousand": 1e3, "k": 1e3}
PATTERNS = (
    ("revenue_growth", "%", re.compile(r"(?:revenue|sales)\b[^.%]{0,60}?\b(?:grew|growth of|increased|rose|up)\b[^.%\d]{0,15}(\d+(?:\.\d+)?)\s*%", re.I)),
    ("gross_margin", "%", re.compile(r"gross margins?\b[^.%\d]{0,40}(\d+(?:\.\d+)?)\s*%", re.I)),
    ("ebitda_margin", "%", re.compile(r"ebitda margins?\b[^.%\d]{0,40}(\d+(?:\.\d+)?)\s*%", re.I)),
    ("ebitda", "$", re.compile(r"(?<!adjusted )\bebitda\b(?! margin)[^.%$]{0,40}\$\s?(\d+(?:\.\d+)?)\s*(million|mm|m|billion|bn|thousand|k)?\b", re.I)),
    ("revenue", "$", re.compile(r"\b(?:revenue|sales)\b(?! grew)[^.%$]{0,40}\$\s?(\d+(?:\.\d+)?)\s*(million|mm|m|billion|bn|thousand|k)?\b", re.I)),
)


def find_period(sentence):
    match = re.search(r"\b(?:FY|fiscal(?: year)?)\s*'?(\d{4}|\d{2})\b|\b(?:in|for|during)\s+(\d{4})\b", sentence, re.I)
    if not match:
        return None
    return normalize_period("FY" + (match.group(1) or match.group(2)))


def sentences(text):
    """Split page text into sentences; a short line with no end punctuation is a heading, not part of a sentence."""
    blocks, current = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and len(stripped.split()) <= 5 and not stripped.endswith((".", "!", "?", ",", ";", ":")) and not current:
            blocks.append(stripped)
            continue
        current.append(stripped)
        if not stripped or stripped.endswith((".", "!", "?")):
            blocks.append(" ".join(current))
            current = []
    blocks.append(" ".join(current))
    return [s.strip() for block in blocks for s in re.split(r"(?<=[.!?])\s+", block) if s.strip()]


def offline_claims(page_number, text):
    claims = []
    for sentence in sentences(text):
        sentence = sentence.strip()
        for metric, unit, pattern in PATTERNS:
            match = pattern.search(sentence)
            if not match:
                continue
            value = float(match.group(1))
            if unit == "$":
                value *= SCALE.get((match.group(2) or "").casefold(), 1)
            claims.append({
                "metric": metric, "period": find_period(sentence), "claimed_value": value,
                "unit": unit, "exact_quote": sentence, "page_number": page_number,
            })
    return claims


CLAIM_PROMPT = (
    "You read one page of a company's sales document (a CIM) and list its financial claims. "
    "Return {\"claims\": [{\"metric\": one of revenue, revenue_growth, gross_margin, ebitda, ebitda_margin, other, "
    "\"period\": fiscal year like FY2025 or null, \"claimed_value\": the number as stated (percent as 25 for 25%, "
    "dollars as a plain number of dollars), \"unit\": \"%\" or \"$\", \"exact_quote\": the sentence copied exactly "
    "from the page, \"page_number\": the page number given}]}. Only include claims written on the page."
)


def claims_validator(page_number):
    def validate(reply):
        require(isinstance(reply, dict) and isinstance(reply.get("claims"), list), "expected claims list")
        claims = []
        for entry in reply["claims"]:
            require(isinstance(entry, dict), "each claim must be an object")
            require(entry.get("metric") in METRICS, "unknown metric")
            require(entry.get("unit") in ("%", "$"), "unit must be % or $")
            value = entry.get("claimed_value")
            require(isinstance(value, (int, float)) and not isinstance(value, bool), "claimed_value must be a number")
            require(isinstance(entry.get("exact_quote"), str) and entry["exact_quote"].strip(), "exact_quote required")
            require(entry.get("page_number") == page_number, "page_number must match the page")
            period = entry.get("period")
            claims.append({
                "metric": entry["metric"], "period": normalize_period(period) if period else None,
                "claimed_value": float(value), "unit": entry["unit"],
                "exact_quote": entry["exact_quote"].strip(), "page_number": page_number,
            })
        return claims
    return validate


def extract_claims(db, deal_id):
    db.execute("DELETE FROM claims WHERE deal_id = ?", (deal_id,))
    pages = db.execute(
        "SELECT p.file_id, p.page_number, p.text FROM pdf_pages p JOIN files f ON f.id = p.file_id WHERE f.deal_id = ? ORDER BY p.file_id, p.page_number",
        (deal_id,),
    ).fetchall()
    for page in pages:
        text = page["text"]
        for start in range(0, max(len(text), 1), CHUNK):
            chunk = text[start:start + CHUNK]
            if not chunk.strip():
                continue
            try:
                claims = call_json(
                    db, deal_id, "cim_claims", CLAIM_PROMPT,
                    {"page_number": page["page_number"], "text": chunk},
                    claims_validator(page["page_number"]),
                    lambda: offline_claims(page["page_number"], chunk),
                )
            except NeedsReview:
                claims = []
            for claim in claims:
                # anti-hallucination check: the quote must really be on that page
                if not quote_on_page(claim["exact_quote"], text):
                    log(db, deal_id, "system", "claim discarded", {"reason": "quote not found on page", **claim})
                    continue
                db.execute(
                    "INSERT INTO claims (deal_id, file_id, metric, period, claimed_value, unit, exact_quote, page_number)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (deal_id, page["file_id"], claim["metric"], claim["period"], claim["claimed_value"],
                     claim["unit"], claim["exact_quote"], claim["page_number"]),
                )


def actual_value(facts, metric, period):
    """The same metric from the spreadsheet: (value, cell ids, prior period) or (None, [], None)."""
    if not period:
        return None, [], None
    if metric in ("revenue", "ebitda"):
        value = facts.get(metric, period)
        return value, facts.cells((metric, period)), None
    if metric == "revenue_growth":
        prior = previous_period(period, list(facts.values.get("revenue", {})))
        before, after = facts.get("revenue", prior) if prior else None, facts.get("revenue", period)
        if not before or after is None:
            return None, [], None
        return (after / before - 1) * 100, facts.cells(("revenue", prior), ("revenue", period)), prior
    measure = {"gross_margin": gross_margin, "ebitda_margin": ebitda_margin}.get(metric)
    if measure:
        ratio, pairs = measure(facts, period)
        return (ratio * 100 if ratio is not None else None), facts.cells(*pairs), None
    return None, [], None


def compare_claims(db, deal_id, facts=None):
    facts = facts or load_facts(db, deal_id)
    cards = []
    for claim in db.execute("SELECT c.*, f.filename FROM claims c JOIN files f ON f.id = c.file_id WHERE c.deal_id = ? ORDER BY c.page_number, c.id", (deal_id,)):
        actual, cells, prior = actual_value(facts, claim["metric"], claim["period"])
        card = {"claim": claim, "actual": actual, "cells": cells, "prior": prior, "status": "unchecked", "gap": None}
        if actual is not None:
            if claim["unit"] == "%":
                card["gap"] = claim["claimed_value"] - actual
                card["status"] = "mismatch" if abs(card["gap"]) > PERCENT_GAP else "match"
            else:
                card["gap"] = (claim["claimed_value"] - actual) / abs(actual) if actual else None
                card["status"] = "mismatch" if card["gap"] is None or abs(card["gap"]) > DOLLAR_GAP else "match"
        cards.append(card)
    return cards


def describe(metric, unit, value):
    if unit == "$":
        return fmt_money(value)
    return f"{value:.0f}%" if float(value).is_integer() else f"{value:.1f}%"


def check_pitch(db, deal_id):
    flags = []
    for card in compare_claims(db, deal_id):
        if card["status"] != "mismatch":
            continue
        claim = card["claim"]
        name = METRIC_NAMES[claim["metric"]]
        claimed = describe(claim["metric"], claim["unit"], claim["claimed_value"])
        actual = describe(claim["metric"], claim["unit"], card["actual"])
        verb = "grew" if claim["metric"] == "revenue_growth" else "was"
        subject = "revenue" if claim["metric"] == "revenue_growth" else name.lower() if name != "EBITDA" else "EBITDA"
        flags.append(flag(
            f"pitch:{claim['metric']}:{claim['period']}:{claim['page_number']}", "pitch_mismatch",
            "high" if (claim["unit"] == "%" and abs(card["gap"]) > 2 * PERCENT_GAP) or (claim["unit"] == "$" and abs(card["gap"] or 1) > 2 * DOLLAR_GAP) else "medium",
            f"CIM says {subject} {verb} {claimed} in {claim['period']}; the spreadsheet shows {actual}",
            {"metric": claim["metric"], "period": claim["period"], "claimed_value": claim["claimed_value"],
             "actual_value": card["actual"], "unit": claim["unit"],
             "gap": card["gap"] if claim["unit"] == "%" else None,
             "gap_pct": card["gap"] if claim["unit"] == "$" else None,
             "quote": claim["exact_quote"], "page_number": claim["page_number"], "prior_period": card["prior"]},
            cells=card["cells"],
            refs=[{"type": "page", "file_id": claim["file_id"], "page": claim["page_number"], "quote": claim["exact_quote"]}],
        ))
    sync_flags(db, deal_id, ("pitch_mismatch",), flags)
