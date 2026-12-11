# feature 1: read every workbook cell and every pdf page into the deal database

import re
from io import BytesIO

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from app.deals.audit.events import log, now
from app.deals.model_client import NeedsReview, call_json, confidence_of, require

STATEMENT_TYPES = ("income_statement", "balance_sheet", "cash_flow", "adjustments", "other")
STATEMENT_NAMES = {
    "income_statement": "Income statement",
    "balance_sheet": "Balance sheet",
    "cash_flow": "Cash flow",
    "adjustments": "EBITDA adjustments",
    "other": "Other",
}
MAX_CELLS = 50_000


def normalize_period(value):
    """Return FY2024 style or 2024-Q2 style period labels, or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if float(value).is_integer() and 1990 <= value <= 2100:
            return f"FY{int(value)}"
        return None
    text = str(value).strip().upper().replace("’", "'")
    match = re.fullmatch(r"(?:FY|CY)?\s*'?(\d{4}|\d{2})\s*[AEB]?", text)
    if match and (text.startswith(("FY", "CY")) or len(match.group(1)) == 4):
        year = match.group(1)
        year = int(year) + (2000 if len(year) == 2 else 0)
        return f"FY{year}" if 1990 <= year <= 2100 else None
    match = re.fullmatch(r"(\d{4})\s*-?\s*Q([1-4])|Q([1-4])\s*-?\s*(\d{4})", text)
    if match:
        year = match.group(1) or match.group(4)
        quarter = match.group(2) or match.group(3)
        return f"{year}-Q{quarter}"
    return None


def parse_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("$", "").replace(",", "").strip()
    negative = text.startswith("(") and text.endswith(")")
    text = text.strip("()").strip()
    if not re.fullmatch(r"-?\d+(\.\d+)?", text):
        return None
    number = float(text)
    return -number if negative else number


def read_sheet(rows):
    """Find period headers and the label column for one sheet.

    rows: list of (row_number, [values]) with 1-based numbering.
    Returns (period_columns {col_index: period}, label_col, header_row) or ({}, None, None).
    """
    for row_number, values in rows[:15]:
        periods = {
            index: period
            for index, value in enumerate(values)
            if (period := normalize_period(value))
        }
        if len(periods) >= 2:
            first_period_col = min(periods)
            # the label column is the left column with the most text below the header
            counts = {}
            for later_number, later in rows:
                if later_number <= row_number:
                    continue
                for index, value in enumerate(later[:first_period_col]):
                    if isinstance(value, str) and value.strip() and parse_number(value) is None:
                        counts[index] = counts.get(index, 0) + 1
            label_col = max(counts, key=lambda i: (counts[i], -i)) if counts else None
            return periods, label_col, row_number
    return {}, None, None


def parse_workbook(db, deal_id, file_id, content):
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_links=False)
    sheets = []
    stored = 0
    try:
        for worksheet in workbook.worksheets:
            rows = [
                (number, list(values))
                for number, values in enumerate(worksheet.iter_rows(values_only=True), 1)
            ]
            periods, label_col, header_row = read_sheet(rows)
            labels = []
            for row_number, values in rows:
                label = None
                if header_row and row_number > header_row and label_col is not None and label_col < len(values):
                    raw_label = values[label_col]
                    label = str(raw_label).strip() if raw_label not in (None, "") else None
                if label and any(
                    parse_number(values[c]) is not None for c in periods if c < len(values)
                ):
                    labels.append(label)
                for col, value in enumerate(values):
                    if value is None or (isinstance(value, str) and not value.strip()):
                        continue
                    stored += 1
                    if stored > MAX_CELLS:
                        raise ValueError("The workbook has more than 50,000 filled cells.")
                    is_data = label is not None and col in periods
                    db.execute(
                        "INSERT INTO cells (file_id, sheet_name, cell_ref, row_num, col_num, row_label, period, raw_value, value_num)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            file_id, worksheet.title, f"{get_column_letter(col + 1)}{row_number}",
                            row_number, col + 1, label,
                            periods[col] if is_data else None,
                            str(value), parse_number(value) if is_data else None,
                        ),
                    )
            filled = {
                (number, col) for number, values in rows for col, value in enumerate(values, 1)
                if value is not None and not (isinstance(value, str) and not value.strip())
            }
            sheets.append({"name": worksheet.title, "labels": labels, "periods": sorted(set(periods.values())), "filled": filled})
    finally:
        workbook.close()
    uncalculated = uncalculated_formulas(content, sheets)
    log(db, deal_id, "system", "workbook parsed", {
        "file_id": file_id, "cells": stored,
        "sheets": [{"name": s["name"], "rows": len(s["labels"]), "periods": s["periods"]} for s in sheets],
        "uncalculated_formulas": uncalculated,
    })
    return sheets


def uncalculated_formulas(content, sheets):
    """Formulas saved without a result (files written by scripts, not Excel) read as empty cells.

    Return {sheet: [cell refs]} so the Upload tab can say why those numbers are missing."""
    workbook = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
    found = {}
    try:
        for sheet in sheets:
            for number, values in enumerate(workbook[sheet["name"]].iter_rows(values_only=True), 1):
                for col, value in enumerate(values, 1):
                    if isinstance(value, str) and value.startswith("=") and (number, col) not in sheet["filled"]:
                        found.setdefault(sheet["name"], []).append(f"{get_column_letter(col)}{number}")
    finally:
        workbook.close()
    return found


def parse_pdf(db, deal_id, file_id, content):
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(content))
    pages = []
    for number, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        db.execute(
            "INSERT INTO pdf_pages (file_id, page_number, text) VALUES (?, ?, ?)",
            (file_id, number, text),
        )
        pages.append(text)
    log(db, deal_id, "system", "pdf parsed", {"file_id": file_id, "pages": len(pages)})
    return pages


# offline sheet typing: keywords in the sheet name count more than keywords in row labels
TYPE_KEYWORDS = {
    "adjustments": ("adjust", "add back", "addback", "add-back", "normaliz", "normalis", "bridge", "one time", "one-time"),
    "balance_sheet": ("balance", "assets", "liabilities", "equity", "receivable", "payable", "inventory", "retained"),
    "cash_flow": ("cash flow", "operating activities", "investing", "financing activities", "capex", "capital expenditure"),
    "income_statement": ("income", "p&l", "profit", "revenue", "sales", "cost of", "gross", "net income", "opex", "operating"),
}


def guess_sheet_type(name, labels):
    lowered_name = name.casefold()
    text = " ".join(labels).casefold()
    scores = {}
    for kind, words in TYPE_KEYWORDS.items():
        name_hits = sum(word in lowered_name for word in words)
        label_hits = sum(word in text for word in words)
        scores[kind] = 3 * name_hits + label_hits
    best = max(scores, key=scores.get)
    if scores[best] == 0 or not labels:
        return {"statement_type": "other", "confidence": 0.5 if labels else 0.9}
    ranked = sorted(scores.values(), reverse=True)
    margin = (ranked[0] - ranked[1]) / ranked[0]
    return {"statement_type": best, "confidence": round(0.55 + 0.4 * margin, 2)}


SHEET_PROMPT = (
    "You classify spreadsheet tabs from a company's financial statements. "
    "Given a sheet name and its row labels, return {\"statement_type\": one of "
    + ", ".join(STATEMENT_TYPES)
    + ", \"confidence\": number from 0 to 1}. 'adjustments' means an EBITDA add-back or normalization schedule."
)


def validate_sheet_type(reply):
    require(isinstance(reply, dict), "expected an object")
    kind = reply.get("statement_type")
    require(kind in STATEMENT_TYPES, "unknown statement_type")
    return {"statement_type": kind, "confidence": confidence_of(reply.get("confidence"))}


def classify_sheets(db, deal_id, file_id, sheets):
    for sheet in sheets:
        try:
            result = call_json(
                db, deal_id, "sheet_type", SHEET_PROMPT,
                {"sheet_name": sheet["name"], "row_labels": sheet["labels"][:30]},
                validate_sheet_type,
                lambda: guess_sheet_type(sheet["name"], sheet["labels"]),
            )
        except NeedsReview:
            result = {"statement_type": "other", "confidence": 0.0}
        db.execute(
            "INSERT OR REPLACE INTO sheet_types (file_id, sheet_name, statement_type, confidence) VALUES (?, ?, ?, ?)",
            (file_id, sheet["name"], result["statement_type"], result["confidence"]),
        )


def add_file(db, deal_id, filename, kind):
    cursor = db.execute(
        "INSERT INTO files (deal_id, filename, type, uploaded_at) VALUES (?, ?, ?, ?)",
        (deal_id, filename, kind, now()),
    )
    log(db, deal_id, "user", "file uploaded", {"file_id": cursor.lastrowid, "filename": filename, "type": kind})
    return cursor.lastrowid
