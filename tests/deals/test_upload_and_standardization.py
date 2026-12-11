from io import BytesIO

import pytest
from openpyxl import Workbook

from app.deals import storage
from app.deals.upload.parsers import add_file, classify_sheets, guess_sheet_type, normalize_period, parse_number, parse_workbook
from app.deals.standardization.mapping import build_standard_values, map_deal, offline_match, values_table


@pytest.mark.parametrize("raw, expected", [
    (2024, "FY2024"), ("2024", "FY2024"), ("FY24", "FY2024"), ("FY 2023", "FY2023"), ("2025A", "FY2025"),
    ("2025-Q2", "2025-Q2"), ("Q3 2024", "2024-Q3"), ("Net sales", None), (12.5, None), (None, None), ("24", None),
])
def test_normalize_period(raw, expected):
    assert normalize_period(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    (1200, 1200.0), ("1,200", 1200.0), ("(350)", -350.0), ("$4,000.50", 4000.5), ("n/a", None), ("Revenue", None),
])
def test_parse_number(raw, expected):
    assert parse_number(raw) == expected


def workbook_bytes(sheets):
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def load(db, sheets, company="Test Co"):
    deal_id = storage.create_deal(db, company)
    file_id = add_file(db, deal_id, "t.xlsx", "xlsx")
    parsed = parse_workbook(db, deal_id, file_id, workbook_bytes(sheets))
    classify_sheets(db, deal_id, file_id, parsed)
    map_deal(db, deal_id)
    build_standard_values(db, deal_id)
    return deal_id, file_id


INCOME = {"Income Statement": [
    ["Acme P&L"],
    [None, "FY2023", "FY2024"],
    ["Net sales", 100, 120],
    ["Cost of sales", 60, 70],
    ["Store opex", 10, 11],
    ["Occupancy & other charges", 5, 6],
]}


def test_cells_keep_sheet_cell_label_and_period(db):
    deal_id, file_id = load(db, INCOME)
    cell = db.execute("SELECT * FROM cells WHERE file_id = ? AND cell_ref = 'C3'", (file_id,)).fetchone()
    assert (cell["sheet_name"], cell["row_label"], cell["period"], cell["value_num"]) == ("Income Statement", "Net sales", "FY2024", 120)
    # text cells are stored too, without a period
    title = db.execute("SELECT * FROM cells WHERE file_id = ? AND cell_ref = 'A1'", (file_id,)).fetchone()
    assert title["raw_value"] == "Acme P&L" and title["period"] is None


def test_sheet_type_guess():
    assert guess_sheet_type("Balance Sheet", ["Cash", "Total assets"])["statement_type"] == "balance_sheet"
    assert guess_sheet_type("EBITDA Bridge", ["Reported EBITDA", "Legal settlement"])["statement_type"] == "adjustments"
    assert guess_sheet_type("Notes", [])["statement_type"] == "other"


def test_offline_match_confidence_levels():
    assert offline_match("Net sales", "income_statement")[:2] == ("revenue", 0.95)
    key, confidence, _ = offline_match("Occupancy & other charges", "income_statement")
    assert key == "operating_expenses" and confidence < 0.8
    assert offline_match("Share capital", "balance_sheet")[0] is None
    # statement scoping: plain "EBITDA" on an adjustments sheet is the seller's reported EBITDA
    assert offline_match("EBITDA", "adjustments")[0] == "reported_ebitda"
    assert offline_match("EBITDA", "income_statement")[0] == "ebitda"


def test_low_confidence_rows_stay_out_until_approved(db):
    deal_id, _ = load(db, INCOME)
    values = values_table(db, deal_id)
    assert values["operating_expenses"]["FY2023"]["value"] == 10  # occupancy row is waiting for approval
    db.execute("UPDATE mappings SET status = 'approved' WHERE source_row_label = 'Occupancy & other charges'")
    build_standard_values(db, deal_id)
    entry = values_table(db, deal_id)["operating_expenses"]["FY2023"]
    assert entry["value"] == 15 and len(entry["cells"]) == 2  # summed, both cells kept as sources


def test_approved_mapping_is_learned_for_the_next_deal(db):
    first, _ = load(db, INCOME, "First")
    db.execute(
        "UPDATE mappings SET status = 'edited', standard_line_item = 'operating_expenses' WHERE deal_id = ? AND source_row_label = 'Occupancy & other charges'",
        (first,),
    )
    second, _ = load(db, {"Income Statement": [[None, "FY2023", "FY2024"], ["OCCUPANCY & OTHER CHARGES", 1, 2]]}, "Second")
    row = db.execute("SELECT * FROM mappings WHERE deal_id = ?", (second,)).fetchone()
    assert row["confidence"] == 1.0 and row["status"] == "approved" and row["approved_by"] == "learned"
    assert row["standard_line_item"] == "operating_expenses"
