# the definition of done: "Load demo deal" surfaces every deliberate issue, every number and flag
# links to a source, and every AI output has an approval control

import json
import re
from io import BytesIO

from app.deals import storage
from app.deals.addbacks.review import addback_summary
from app.deals.pitch_vs_reality.claims import compare_claims
from app.paths import REPO_ROOT


def load_demo(client, path="/deals/demo"):
    response = client.post(path)
    assert response.status_code == 302
    deal_id = int(re.search(r"/deals/(\d+)", response.headers["Location"]).group(1))
    return deal_id, client.get(f"/deals/{deal_id}").data.decode()


def flags(deal_id):
    db = storage.connect()
    rows = db.execute("SELECT * FROM flags WHERE deal_id = ?", (deal_id,)).fetchall()
    db.close()
    return rows


def audit_actions(deal_id):
    db = storage.connect()
    rows = [r["action"] for r in db.execute("SELECT action FROM audit_log WHERE deal_id = ?", (deal_id,))]
    db.close()
    return rows


def test_demo_surfaces_every_deliberate_issue(client):
    deal_id, html = load_demo(client)
    titles = {row["title"] for row in flags(deal_id)}
    assert "Income taxes missing for FY2025" in titles
    assert any(t.startswith("Balance sheet doesn't balance in FY2024") for t in titles)
    assert "Gross margin fell from 42% to 31% in FY2025" in titles
    assert any(t.startswith("Recurring 'one-time' cost: 'One-time legal settlement' is added back in 3 periods") for t in titles)
    assert "CIM says revenue grew 25% in FY2025; the spreadsheet shows 17.0%" in titles
    # the ambiguous label is highlighted for approval
    assert re.search(r'<tr class="needs-approval">\s*<th scope="row">\s*<button[^>]*>Occupancy &amp; other charges</button>\s*<small>P&amp;L Summary</small>', html)
    steps = re.findall(r'<span class="step-label">([^<]+)</span>', html)
    assert steps == ["Upload", "Standardized", "Health Check", "Add-backs", "Pitch vs Reality", "Deal Insights", "Outputs", "Audit"]


def test_every_number_and_flag_links_to_a_source(client):
    deal_id, html = load_demo(client)
    for row in flags(deal_id):
        assert json.loads(row["source_refs"]), row["title"]
    buttons = re.findall(r"<button type=\"button\" class=\"num[^\"]*\" data-cells='([^']*)'", html)
    assert len(buttons) > 50
    assert all(json.loads(b) for b in buttons)


def test_sources_resolve_to_real_cells(client):
    deal_id, _ = load_demo(client)
    db = storage.connect()
    revenue = db.execute(
        "SELECT source_cell_ids FROM standard_values WHERE deal_id = ? AND standard_line_item = 'revenue' AND period = 'FY2025'", (deal_id,)
    ).fetchone()
    cell = db.execute("SELECT * FROM cells WHERE id = ?", (json.loads(revenue["source_cell_ids"])[0],)).fetchone()
    db.close()
    assert (cell["sheet_name"], cell["cell_ref"], cell["row_label"], cell["value_num"]) == ("P&L Summary", "D4", "Net sales", 11_700_000)
    grid = client.get(f"/deals/{deal_id}/sheet", query_string={"file_id": cell["file_id"], "sheet": "P&L Summary"}).json
    assert {"ref": "D4", "row": 4, "col": 4, "value": "11700000"} in grid["cells"]
    page = client.get(f"/deals/{deal_id}/page", query_string={"file_id": cell["file_id"] + 1, "page": 2}).json
    assert "Revenue grew 25%" in " ".join(page["text"].split())


def test_analyst_actions_change_numbers_and_are_logged(client):
    deal_id, _ = load_demo(client)
    db = storage.connect()
    occupancy = db.execute("SELECT id FROM mappings WHERE deal_id = ? AND source_row_label LIKE 'Occupancy%'", (deal_id,)).fetchone()["id"]
    legal = db.execute("SELECT id FROM mappings WHERE deal_id = ? AND source_row_label = 'One-time legal settlement'", (deal_id,)).fetchone()["id"]
    db.close()

    def opex():
        conn = storage.connect()
        value = conn.execute("SELECT value FROM standard_values WHERE deal_id = ? AND standard_line_item = 'operating_expenses' AND period = 'FY2025'", (deal_id,)).fetchone()["value"]
        conn.close()
        return value

    assert opex() == 2_450_000
    client.post(f"/deals/{deal_id}/mappings/{occupancy}", data={"action": "approve"})
    assert opex() == 2_970_000

    client.post(f"/deals/{deal_id}/addbacks/{legal}", data={"decision": "rejected"})
    html = client.get(f"/deals/{deal_id}").data.decode()
    assert "Rejected" in html and "-$95,000" in html  # analyst's FY2025 adjusted EBITDA is $95,000 below the seller's

    balance = next(f for f in flags(deal_id) if f["category"] == "tie_out")
    client.post(f"/deals/{deal_id}/flags/{balance['id']}", data={"status": "dismissed"})
    client.post(f"/deals/{deal_id}/sheet-type", data={"file_id": 1, "sheet_name": "Balance Sheet", "statement_type": "other"})
    assert not any(f["category"] == "tie_out" for f in flags(deal_id))  # balance sheet no longer checked

    client.post(f"/deals/{deal_id}/questions")
    conn = storage.connect()
    question = conn.execute("SELECT id FROM questions WHERE deal_id = ?", (deal_id,)).fetchone()["id"]
    conn.close()
    client.post(f"/deals/{deal_id}/questions/{question}", data={"text": "Edited question?"})
    client.post(f"/deals/{deal_id}/memo")

    actions = audit_actions(deal_id)
    for expected in ("file uploaded", "mapping suggested", "mapping approved", "add-back rejected", "flag dismissed",
                     "sheet type changed", "questions generated", "question edited", "memo generated", "llm call"):
        assert expected in actions, expected


def test_memo_exports(client):
    deal_id, _ = load_demo(client)
    assert client.get(f"/deals/{deal_id}/memo.md").status_code == 404  # nothing generated yet
    client.post(f"/deals/{deal_id}/questions")
    client.post(f"/deals/{deal_id}/memo")
    markdown = client.get(f"/deals/{deal_id}/memo.md").data.decode()
    assert "## Top risks" in markdown and "flag #" in markdown and "Revenue growth FY2025:** 17.0%" in markdown
    pdf = client.get(f"/deals/{deal_id}/memo.pdf")
    assert pdf.data.startswith(b"%PDF") and pdf.mimetype == "application/pdf"


def test_loading_demo_twice_starts_fresh(client):
    load_demo(client)
    deal_id, html = load_demo(client)
    assert deal_id == 2
    assert html.count("needs-approval") >= 1  # the earlier demo's approvals are not learned
    assert client.get("/deals/1").status_code == 404


def test_cairnwell_preset_surfaces_source_conflicts_and_recalculates(client, db, monkeypatch):
    def unexpected_groq_call(*args):
        raise AssertionError("The Cairnwell preset uses built-in rules.")

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr("app.deals.model_client.ask_model", unexpected_groq_call)
    assert b'action="/deals/demo/cairnwell"' in client.get("/deals").data
    deal_id, html = load_demo(client, "/deals/demo/cairnwell")
    path = f"/deals/{deal_id}"
    assert "Cairnwell Microdevices" in html
    assert "Built-in suggestions on" in html
    assert dict(db.execute("SELECT sheet_name, statement_type FROM sheet_types").fetchall()) == {
        "Income Statement": "income_statement",
        "Management P&L": "income_statement",
        "Balance Sheet": "balance_sheet",
        "EBITDA Bridge": "adjustments",
        "Cash Flow": "cash_flow",
        "Fab Metrics": "other",
    }

    issues = {row["rule_key"]: row for row in flags(deal_id)}
    conflict = issues["tie_out:sheets:revenue:FY2025:Management P&L"]
    detail = json.loads(conflict["detail_json"])
    assert (detail["used_value"], detail["other_value"]) == (176_000_000, 188_000_000)
    assert len(json.loads(conflict["source_refs"])) == 2
    assert {"missing:taxes:FY2025", "tie_out:balance:FY2025", "tie_out:gross_profit:FY2024",
            "swing:gross_margin:FY2025", "addback:math:FY2025", "addback:recurring:yield recovery"} <= issues.keys()
    cards = compare_claims(db, deal_id)
    assert [card["status"] for card in cards] == ["match", "mismatch", "mismatch", "mismatch", "unchecked"]
    growth = cards[1]["claim"]
    page = client.get(f"{path}/page", query_string={"file_id": growth["file_id"], "page": 2})
    assert "Revenue grew 24% in FY2025." in page.json["text"]

    mappings = dict(db.execute("SELECT source_row_label, id FROM mappings WHERE deal_id = ?", (deal_id,)).fetchall())
    approval = client.post(f"{path}/mappings/{mappings['Fab overhead and support']}", data={"action": "approve"})
    assert approval.status_code == 302
    opex = db.execute(
        "SELECT value FROM standard_values WHERE deal_id = ? AND standard_line_item = 'operating_expenses' AND period = 'FY2025'",
        (deal_id,),
    ).fetchone()
    assert opex["value"] == 35_600_000
    assert addback_summary(db, deal_id)["totals"][-1]["analyst"] == 24_380_000
    rejection = client.post(f"{path}/addbacks/{mappings['One-time yield recovery costs']}", data={"decision": "rejected"})
    assert rejection.status_code == 302
    assert addback_summary(db, deal_id)["totals"][-1]["analyst"] == 19_180_000
    assert client.post(f"{path}/questions").status_code == 302
    assert client.post(f"{path}/memo").status_code == 302
    assert client.get(f"{path}/memo.pdf").data.startswith(b"%PDF")
    assert "llm call failed" not in audit_actions(deal_id)


def test_cairnwell_reload_preserves_other_deals_and_manual_uploads(client):
    bean_id, _ = load_demo(client)
    first_id, _ = load_demo(client, "/deals/demo/cairnwell")
    demo = REPO_ROOT / "demo"
    response = client.post("/deals", data={
        "company_name": "Cairnwell Microdevices",
        "workbook": (BytesIO((demo / "cairnwell_financials.xlsx").read_bytes()), "financials.xlsx"),
        "cim": (BytesIO((demo / "cairnwell_seller_cim.pdf").read_bytes()), "seller.pdf"),
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    manual_id = int(re.search(r"/deals/(\d+)", response.location).group(1))
    assert {row["title"] for row in flags(manual_id)} == {row["title"] for row in flags(first_id)}

    load_demo(client, "/deals/demo/cairnwell")
    assert client.get(f"/deals/{first_id}").status_code == 404
    assert client.get(f"/deals/{bean_id}").status_code == 200
    assert client.get(f"/deals/{manual_id}").status_code == 200
    assert client.post("/deals/demo/unknown").status_code == 404


def test_upload_validation(client):
    response = client.post("/deals", data={"company_name": "", "workbook": (BytesIO(b"x"), "a.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 400 and b"Enter the company name" in response.data
    response = client.post("/deals", data={"company_name": "A", "workbook": (BytesIO(b"not excel"), "a.xlsx")}, content_type="multipart/form-data")
    assert response.status_code == 400 and b"could not read that Excel" in response.data
    response = client.post("/deals", data={"company_name": "A", "workbook": (BytesIO(b"x"), "a.csv")}, content_type="multipart/form-data")
    assert response.status_code == 400


def test_upload_own_files(client, demo_files):
    (xlsx_name, xlsx), (pdf_name, pdf) = demo_files
    response = client.post(
        "/deals",
        data={"company_name": "Uploaded Co", "workbook": (BytesIO(xlsx), xlsx_name), "cim": (BytesIO(pdf), pdf_name)},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    assert "Uploaded Co" in client.get("/deals").data.decode()


def test_source_attributes_are_valid_json(client):
    # every clickable number, flag and quote carries its sources as json the side panel can read
    from html.parser import HTMLParser

    _, html = load_demo(client)
    client.post("/deals/1/questions")
    client.post("/deals/1/memo")
    html = client.get("/deals/1").data.decode()
    found = []

    class Collect(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for name, value in attrs:
                if name in ("data-refs", "data-cells"):
                    found.append((name, json.loads(value)))

    Collect().feed(html)
    refs = [value for name, value in found if name == "data-refs"]
    assert len(refs) >= 8 and all(isinstance(v, list) and v for v in refs)
    assert any(r["type"] == "page" and "Revenue grew 25%" in r["quote"] for v in refs for r in v)
    assert any(r["type"] == "blank" and r["cell_ref"] == "D12" for v in refs for r in v)  # the empty FY2025 tax cell


def workbook(sheets):
    from openpyxl import Workbook

    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def upload(client, name, content):
    response = client.post("/deals", data={"company_name": name, "workbook": (BytesIO(content), "w.xlsx")},
                           content_type="multipart/form-data")
    assert response.status_code == 302
    deal_id = int(re.search(r"/deals/(\d+)", response.headers["Location"]).group(1))
    return deal_id, client.get(f"/deals/{deal_id}").data.decode()


def test_same_item_on_two_sheets_is_not_double_counted(client):
    deal_id, html = upload(client, "Two sheets", workbook({
        "Income Statement": [[None, "FY2024", "FY2025"], ["Revenue", 100, 120]],
        "Income Summary": [[None, "FY2024", "FY2025"], ["Revenue", 100, 125]],
    }))
    db = storage.connect()
    values = dict(db.execute("SELECT period, value FROM standard_values WHERE deal_id = ? AND standard_line_item = 'revenue'", (deal_id,)).fetchall())
    db.close()
    assert values == {"FY2024": 100, "FY2025": 120}
    titles = [f["title"] for f in flags(deal_id)]
    assert "Revenue for FY2025 is $120 on 'Income Statement' but $125 on 'Income Summary'" in titles
    assert not any("FY2024 is" in t for t in titles)  # sheets that agree raise no flag


def test_uncalculated_formulas_are_reported(client):
    _, html = upload(client, "Formulas", workbook({
        "Income Statement": [[None, "FY2024", "FY2025"], ["Revenue", 100, 120], ["COGS", 60, 70], ["Gross profit", "=B2-B3", "=C2-C3"]],
    }))
    assert "2 formula cells have no saved result" in html and "Income Statement: B4, C4" in html


def test_changes_confirm_with_a_notice_and_can_be_undone(client):
    from urllib.parse import parse_qs, urlparse

    deal_id, _ = load_demo(client)

    def notice_and_undo(response):
        query = parse_qs(urlparse(response.headers["Location"]).query)
        return query["notice"][0], json.loads(query["undo"][0]) if "undo" in query else None

    flag = next(f for f in flags(deal_id) if f["category"] == "missing")
    notice, undo = notice_and_undo(client.post(f"/deals/{deal_id}/flags/{flag['id']}", data={"status": "dismissed"}))
    assert notice == "Flag dismissed." and undo["fields"]["status"] == "open"
    client.post(undo["url"], data=undo["fields"])
    assert next(f for f in flags(deal_id) if f["id"] == flag["id"])["status"] == "open"

    db = storage.connect()
    occupancy = db.execute("SELECT id FROM mappings WHERE deal_id = ? AND source_row_label LIKE 'Occupancy%'", (deal_id,)).fetchone()["id"]
    db.close()
    notice, undo = notice_and_undo(client.post(f"/deals/{deal_id}/mappings/{occupancy}", data={"action": "approve"}))
    assert "Totals updated" in notice
    client.post(undo["url"], data=undo["fields"])
    db = storage.connect()
    row = db.execute("SELECT status, standard_line_item FROM mappings WHERE id = ?", (occupancy,)).fetchone()
    db.close()
    assert (row["status"], row["standard_line_item"]) == ("suggested", "operating_expenses")
    assert "mapping change undone" in audit_actions(deal_id)
