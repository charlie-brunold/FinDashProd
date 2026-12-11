# the quarterly review must keep working next to the new deal workspace

from collections import Counter
from io import BytesIO

from conftest import ROOT
from app.quarterly_review.audit import audit_uploads

SAMPLE = ROOT / "app" / "quarterly_review" / "samples" / "FinDash Integrated Demo.xlsx"


def test_sample_audit_findings_unchanged():
    audit = audit_uploads([(SAMPLE.name, SAMPLE.read_bytes())])
    assert len(audit.periods) == 28
    assert Counter(issue["Type"] for issue in audit.issues) == {"Conflict": 3, "Missing period": 2, "Missing item": 2}
    missing_items = {(i["Period"], i["Line items"]) for i in audit.issues if i["Type"] == "Missing item"}
    assert missing_items == {("2021-Q4", "Operating Expenses"), ("2025-Q3", "Interest Expense")}


def test_home_page_and_upload(client):
    assert client.get("/").status_code == 200
    response = client.post(
        "/", data={"workbook": (BytesIO(SAMPLE.read_bytes()), SAMPLE.name)}, content_type="multipart/form-data"
    )
    assert response.status_code == 200
    assert b"Financial review" in response.data
    assert b"2025-Q2" in response.data


def test_sample_download(client):
    assert client.get("/sample-workbook").status_code == 200
