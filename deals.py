# routes for the deal workspace at /deals
# the pages follow the existing app: server-rendered jinja, plain forms, and a little javascript

import json
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from flask import Blueprint, Response, abort, g, jsonify, redirect, render_template, request, url_for
from openpyxl.utils.exceptions import InvalidFileException

import deal_store
from addbacks import CATEGORY_NAMES, addback_summary, review_addbacks
from deal_parse import STATEMENT_NAMES, STATEMENT_TYPES, add_file, classify_sheets, parse_pdf, parse_workbook
from deal_store import log
from health import fmt_money, run_health_check
from llm import api_key
from outputs import generate_memo, generate_questions, key_metrics, memo_markdown, memo_pdf
from pitch import METRIC_NAMES, check_pitch, compare_claims, extract_claims
from spreading import (
    APPROVAL_THRESHOLD, MAPPED_STATEMENTS, build_standard_values, deal_periods, is_active, map_deal, map_sheet,
    template, values_table,
)

bp = Blueprint("deals", __name__, url_prefix="/deals")

DEMO_DIR = Path(__file__).with_name("demo")
DEMO_COMPANY = "Bean & Barrel Coffee Co."
DEMO_FILES = ("bean_and_barrel_financials.xlsx", "bean_and_barrel_cim.pdf")
TABS = (
    ("upload", "Upload"),
    ("standardized", "Standardized"),
    ("health", "Health Check"),
    ("addbacks", "Add-backs"),
    ("pitch", "Pitch vs Reality"),
    ("outputs", "Outputs"),
    ("audit", "Audit"),
)
FLAG_GROUPS = (
    ("missing", "Missing fields"),
    ("tie_out", "Tie-outs"),
    ("swing", "Swings"),
    ("addback", "Add-backs"),
    ("pitch_mismatch", "Pitch vs reality"),
)
TERMS = {
    "ebitda": "Earnings before interest, taxes, depreciation and amortization: a rough measure of the cash profit a business makes from running its operations.",
    "addback": "A cost the seller says was one-time and adds back to profit, which makes earnings look higher.",
    "cim": "Confidential Information Memorandum: the seller's sales document, a pitch deck describing the company.",
    "spreading": "Copying a company's numbers into a standard template so every deal reads the same way.",
    "tie_out": "A check that numbers which should agree actually agree, like assets equalling liabilities plus equity.",
    "swing": "A large change in a figure from one year to the next.",
}


@bp.app_template_filter("usd")
def usd(value):
    if value is None:
        return "—"
    return f"-${abs(value):,.0f}" if value < 0 else f"${value:,.0f}"


@bp.app_template_test("startswith")
def starts_with(value, prefix):
    return str(value).startswith(prefix)


@bp.app_template_filter("pct")
def pct(ratio):
    return "—" if ratio is None else f"{ratio * 100:.1f}%"


@bp.app_template_filter("claim")
def claim_value(value, unit):
    if value is None:
        return "—"
    if unit == "$":
        return fmt_money(value)
    text = f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"
    if unit == "pts":
        return f"{text} percentage point{'' if text == '1' else 's'}"
    return f"{text}%"


def db():
    if "deal_db" not in g:
        g.deal_db = deal_store.connect()
    return g.deal_db


@bp.teardown_app_request
def close_db(error):
    connection = g.pop("deal_db", None)
    if connection is not None:
        if error is None:
            connection.commit()
        connection.close()


def get_deal(deal_id):
    deal = db().execute("SELECT * FROM deals WHERE id = ?", (deal_id,)).fetchone()
    if not deal:
        abort(404)
    return deal


def back(deal_id, tab, notice=None, undo=None):
    """Return to the deal page. notice shows as a toast; undo is {"url": ..., "fields": {...}} for its Undo button."""
    args = {}
    if notice:
        args["notice"] = notice[:200]
    if undo:
        args["undo"] = json.dumps(undo)
    return redirect(url_for("deals.deal_page", deal_id=deal_id, **args) + f"#{tab}")


def short(text, limit=48):
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---- pipeline ----

def recompute(connection, deal_id):
    """Everything code derives from mappings: values, health flags, add-backs and pitch checks."""
    build_standard_values(connection, deal_id)
    run_health_check(connection, deal_id)
    review_addbacks(connection, deal_id)
    check_pitch(connection, deal_id)


def process_deal(connection, deal_id, workbook, pdf=None):
    name, content = workbook
    file_id = add_file(connection, deal_id, name, "xlsx")
    sheets = parse_workbook(connection, deal_id, file_id, content)
    classify_sheets(connection, deal_id, file_id, sheets)
    if pdf:
        pdf_id = add_file(connection, deal_id, pdf[0], "pdf")
        parse_pdf(connection, deal_id, pdf_id, pdf[1])
    map_deal(connection, deal_id)
    if pdf:
        extract_claims(connection, deal_id)
    recompute(connection, deal_id)


def create_deal(company, workbook, pdf=None):
    connection = db()
    deal_id = deal_store.create_deal(connection, company)
    try:
        process_deal(connection, deal_id, workbook, pdf)
    except Exception:
        connection.rollback()
        raise
    connection.commit()
    return deal_id


# ---- pages ----

def render_list(error=None, status=200):
    deals = db().execute(
        "SELECT d.*, (SELECT COUNT(*) FROM flags f WHERE f.deal_id = d.id AND f.status = 'open') AS open_flags"
        " FROM deals d ORDER BY d.id DESC"
    ).fetchall()
    return render_template("deals.html", deals=deals, error=error, terms=TERMS), status


@bp.get("")
def deal_list():
    return render_list(request.args.get("error"))


@bp.post("")
def deal_create():
    company = request.form.get("company_name", "").strip()[:120]
    workbook = request.files.get("workbook")
    pdf = request.files.get("cim")
    try:
        if not company:
            raise ValueError("Enter the company name.")
        if not workbook or not workbook.filename:
            raise ValueError("Choose the company's Excel workbook (.xlsx).")
        if not workbook.filename.lower().endswith(".xlsx"):
            raise ValueError("The financials must be an .xlsx workbook.")
        pdf_pair = None
        if pdf and pdf.filename:
            if not pdf.filename.lower().endswith(".pdf"):
                raise ValueError("The pitch deck (CIM) must be a PDF.")
            pdf_pair = (Path(pdf.filename).name, pdf.read())
        deal_id = create_deal(company, (Path(workbook.filename).name, workbook.read()), pdf_pair)
    except (BadZipFile, InvalidFileException, ParseError, KeyError):
        return render_list("FinDash could not read that Excel file.", 400)
    except ValueError as error:
        return render_list(str(error), 400)
    except Exception as error:  # pypdf raises its own error types for broken files
        if type(error).__module__.startswith("pypdf"):
            return render_list("FinDash could not read that PDF.", 400)
        raise
    return back(deal_id, "upload")


@bp.post("/demo")
def load_demo():
    connection = db()
    # remove earlier demo deals so mappings approved while filming are not "learned" by the next run
    for old in connection.execute("SELECT id FROM deals WHERE company_name = ?", (DEMO_COMPANY,)).fetchall():
        connection.execute("DELETE FROM deals WHERE id = ?", (old["id"],))
    workbook, pdf = (DEMO_DIR / name for name in DEMO_FILES)
    if not workbook.exists():
        return redirect(url_for("deals.deal_list", error="Demo files are missing. Run python demo/make_demo.py."))
    deal_id = create_deal(DEMO_COMPANY, (workbook.name, workbook.read_bytes()), (pdf.name, pdf.read_bytes()))
    log(connection, deal_id, "user", "demo deal loaded", {})
    return back(deal_id, "upload", "Demo deal loaded. Follow the steps in the sidebar.")


def cell_index(connection, deal_id):
    """Every number on the page links to one of these cells."""
    return {
        row["id"]: {"file": row["filename"], "file_id": row["file_id"], "sheet": row["sheet_name"], "cell": row["cell_ref"],
                    "label": row["row_label"], "period": row["period"], "value": row["value_num"], "raw": row["raw_value"]}
        for row in connection.execute(
            "SELECT c.*, f.filename FROM cells c JOIN files f ON f.id = c.file_id WHERE f.deal_id = ? AND c.period IS NOT NULL",
            (deal_id,),
        )
    }


@bp.get("/<int:deal_id>")
def deal_page(deal_id):
    connection = db()
    deal = get_deal(deal_id)
    files = connection.execute("SELECT * FROM files WHERE deal_id = ? ORDER BY id", (deal_id,)).fetchall()
    sheets = connection.execute(
        "SELECT st.*, f.filename, (SELECT COUNT(DISTINCT row_label) FROM cells c WHERE c.file_id = st.file_id"
        " AND c.sheet_name = st.sheet_name AND c.value_num IS NOT NULL) AS rows FROM sheet_types st"
        " JOIN files f ON f.id = st.file_id WHERE f.deal_id = ? ORDER BY f.id, st.rowid",
        (deal_id,),
    ).fetchall()
    mappings = connection.execute(
        "SELECT m.*, st.statement_type FROM mappings m JOIN sheet_types st ON st.file_id = m.file_id AND st.sheet_name = m.sheet_name"
        " WHERE m.deal_id = ? ORDER BY m.file_id, m.sheet_name, m.id",
        (deal_id,),
    ).fetchall()
    mapping_cells = {}
    for mapping in mappings:
        mapping_cells[mapping["id"]] = [
            row["id"] for row in connection.execute(
                "SELECT id FROM cells WHERE file_id = ? AND sheet_name = ? AND row_label = ? AND value_num IS NOT NULL",
                (mapping["file_id"], mapping["sheet_name"], mapping["source_row_label"]),
            )
        ]
    pending_by_item = {}
    for mapping in mappings:
        if mapping["standard_line_item"] and not is_active(mapping):
            pending_by_item.setdefault(mapping["standard_line_item"], []).append(mapping["source_row_label"])

    statements = [s for s in MAPPED_STATEMENTS if any(sheet["statement_type"] == s for sheet in sheets)]
    flags = connection.execute(
        "SELECT * FROM flags WHERE deal_id = ? ORDER BY CASE status WHEN 'open' THEN 0 ELSE 1 END,"
        " CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id",
        (deal_id,),
    ).fetchall()
    flag_view = [
        {**dict(item), "detail": json.loads(item["detail_json"]), "refs": json.loads(item["source_refs"])}
        for item in flags
    ]
    counts = {level: sum(1 for f in flags if f["status"] == "open" and f["severity"] == level) for level in ("high", "medium", "low")}
    questions = connection.execute(
        "SELECT q.*, f.title AS flag_title, f.severity, f.status AS flag_status FROM questions q JOIN flags f ON f.id = q.flag_id"
        " WHERE q.deal_id = ? ORDER BY q.id",
        (deal_id,),
    ).fetchall()
    memo_row = connection.execute("SELECT * FROM memos WHERE deal_id = ?", (deal_id,)).fetchone()
    memo = json.loads(memo_row["content_json"]) if memo_row else None
    audit = connection.execute(
        "SELECT * FROM audit_log WHERE deal_id = ? ORDER BY id DESC LIMIT 400", (deal_id,)
    ).fetchall()
    metrics, latest = key_metrics(connection, deal_id)
    uncalculated = {}
    for row in connection.execute("SELECT payload_json FROM audit_log WHERE deal_id = ? AND action = 'workbook parsed'", (deal_id,)):
        uncalculated.update(json.loads(row["payload_json"]).get("uncalculated_formulas", {}))

    return render_template(
        "deal.html",
        deal=deal, files=files, sheets=sheets, statement_types=STATEMENT_TYPES, statement_names=STATEMENT_NAMES,
        mappings=mappings, mapping_cells=mapping_cells, pending_by_item=pending_by_item,
        template=template(), statements=statements, periods=deal_periods(connection, deal_id),
        values=values_table(connection, deal_id), threshold=APPROVAL_THRESHOLD,
        flags=flag_view, flag_groups=FLAG_GROUPS, counts=counts, flag_titles={f["id"]: f["title"] for f in flags},
        addbacks=addback_summary(connection, deal_id), addback_categories=CATEGORY_NAMES,
        cards=compare_claims(connection, deal_id), metric_names=METRIC_NAMES,
        has_pdf=any(f["type"] == "pdf" for f in files),
        questions=questions, memo=memo, memo_row=memo_row, metrics=metrics, latest=latest,
        audit=[{**dict(row), "payload": json.loads(row["payload_json"])} for row in audit],
        uncalculated=uncalculated, cells=cell_index(connection, deal_id), tabs=TABS, terms=TERMS, model_ready=bool(api_key()),
    )


# ---- analyst actions; each one is logged ----

@bp.post("/<int:deal_id>/sheet-type")
def change_sheet_type(deal_id):
    connection = db()
    get_deal(deal_id)
    file_id = request.form.get("file_id", type=int)
    sheet = request.form.get("sheet_name", "")
    kind = request.form.get("statement_type")
    row = connection.execute(
        "SELECT st.* FROM sheet_types st JOIN files f ON f.id = st.file_id WHERE f.deal_id = ? AND st.file_id = ? AND st.sheet_name = ?",
        (deal_id, file_id, sheet),
    ).fetchone()
    if not row or kind not in STATEMENT_TYPES:
        abort(400)
    if kind != row["statement_type"]:
        connection.execute(
            "UPDATE sheet_types SET statement_type = ?, confidence = 1.0 WHERE file_id = ? AND sheet_name = ?",
            (kind, file_id, sheet),
        )
        log(connection, deal_id, "user", "sheet type changed", {"sheet": sheet, "from": row["statement_type"], "to": kind})
        connection.execute("DELETE FROM mappings WHERE deal_id = ? AND file_id = ? AND sheet_name = ?", (deal_id, file_id, sheet))
        if kind in MAPPED_STATEMENTS:
            map_sheet(connection, deal_id, file_id, sheet, kind)
        recompute(connection, deal_id)
        return back(
            deal_id, "upload", f"'{short(sheet)}' is now read as {STATEMENT_NAMES[kind].lower()}.",
            {"url": request.path, "fields": {"file_id": file_id, "sheet_name": sheet, "statement_type": row["statement_type"]}},
        )
    return back(deal_id, "upload")


@bp.post("/<int:deal_id>/mappings/<int:mapping_id>")
def update_mapping(deal_id, mapping_id):
    connection = db()
    mapping = connection.execute("SELECT * FROM mappings WHERE id = ? AND deal_id = ?", (mapping_id, deal_id)).fetchone()
    if not mapping:
        abort(404)
    action = request.form.get("action")
    label = short(mapping["source_row_label"])
    previous = {"action": "restore", "standard_line_item": mapping["standard_line_item"] or "", "status": mapping["status"]}
    undo = {"url": request.path, "fields": previous}

    def name(key):
        return template()[key]["display"].lower() if key else "nothing (left out)"

    if action == "approve":
        connection.execute("UPDATE mappings SET status = 'approved', approved_by = 'analyst' WHERE id = ?", (mapping_id,))
        log(connection, deal_id, "user", "mapping approved", {
            "label": mapping["source_row_label"], "standard_line_item": mapping["standard_line_item"],
            "confidence": mapping["confidence"],
        })
        notice = f"Approved '{label}' as {name(mapping['standard_line_item'])}. Totals updated."
    elif action == "change":
        key = request.form.get("standard_line_item") or None
        if key is not None and key not in template():
            abort(400)
        connection.execute(
            "UPDATE mappings SET standard_line_item = ?, status = 'edited', approved_by = 'analyst' WHERE id = ?",
            (key, mapping_id),
        )
        log(connection, deal_id, "user", "mapping edited", {
            "label": mapping["source_row_label"], "from": mapping["standard_line_item"], "to": key,
        })
        notice = f"'{label}' now maps to {name(key)}. Totals updated."
    elif action == "restore":
        # the Undo button on the toast puts back the mapping and status from before the last change
        key = request.form.get("standard_line_item") or None
        status = request.form.get("status")
        if (key is not None and key not in template()) or status not in ("suggested", "approved", "edited"):
            abort(400)
        connection.execute(
            "UPDATE mappings SET standard_line_item = ?, status = ?, approved_by = ? WHERE id = ?",
            (key, status, None if status == "suggested" else "analyst", mapping_id),
        )
        log(connection, deal_id, "user", "mapping change undone", {"label": mapping["source_row_label"], "to": key, "status": status})
        notice, undo = f"Undone. '{label}' is back to {name(key)}.", None
    else:
        abort(400)
    recompute(connection, deal_id)
    return back(deal_id, "standardized", notice, undo)


@bp.post("/<int:deal_id>/flags/<int:flag_id>")
def update_flag(deal_id, flag_id):
    connection = db()
    item = connection.execute("SELECT * FROM flags WHERE id = ? AND deal_id = ?", (flag_id, deal_id)).fetchone()
    status = request.form.get("status")
    if not item or status not in ("open", "dismissed", "resolved"):
        abort(400)
    connection.execute("UPDATE flags SET status = ? WHERE id = ?", (status, flag_id))
    action = {"open": "flag reopened", "dismissed": "flag dismissed", "resolved": "flag resolved"}[status]
    log(connection, deal_id, "user", action, {"flag_id": flag_id, "title": item["title"]})
    tab = request.form.get("tab", "health")
    if tab not in dict(TABS):
        tab = "health"
    notice = {"open": "Flag reopened.", "dismissed": "Flag dismissed.", "resolved": "Flag marked as resolved."}[status]
    undo = None if status == item["status"] else {"url": request.path, "fields": {"status": item["status"], "tab": tab}}
    return back(deal_id, tab, notice, undo)


@bp.post("/<int:deal_id>/addbacks/<int:mapping_id>")
def update_addback(deal_id, mapping_id):
    connection = db()
    decision = request.form.get("decision")
    review = connection.execute(
        "SELECT r.*, m.source_row_label FROM addback_reviews r JOIN mappings m ON m.id = r.mapping_id WHERE r.mapping_id = ? AND r.deal_id = ?",
        (mapping_id, deal_id),
    ).fetchone()
    if not review or decision not in ("accepted", "rejected"):
        abort(400)
    connection.execute("UPDATE addback_reviews SET decision = ? WHERE mapping_id = ?", (decision, mapping_id))
    log(connection, deal_id, "user", f"add-back {decision}", {"label": review["source_row_label"]})
    verb = "Accepted" if decision == "accepted" else "Rejected"
    return back(
        deal_id, "addbacks", f"{verb} '{short(review['source_row_label'])}'. Your adjusted EBITDA is updated.",
        {"url": request.path, "fields": {"decision": review["decision"]}} if decision != review["decision"] else None,
    )


@bp.post("/<int:deal_id>/questions")
def make_questions(deal_id):
    get_deal(deal_id)
    generate_questions(db(), deal_id)
    return back(deal_id, "outputs", "Questions are ready. Edit any of them before you send.")


@bp.post("/<int:deal_id>/questions/<int:question_id>")
def edit_question(deal_id, question_id):
    connection = db()
    text = request.form.get("text", "").strip()[:1000]
    row = connection.execute("SELECT * FROM questions WHERE id = ? AND deal_id = ?", (question_id, deal_id)).fetchone()
    if not row or not text:
        abort(400)
    if text != row["text"]:
        connection.execute("UPDATE questions SET text = ? WHERE id = ?", (text, question_id))
        log(connection, deal_id, "user", "question edited", {"question_id": question_id, "flag_id": row["flag_id"], "text": text})
        return back(deal_id, "outputs", "Question saved.", {"url": request.path, "fields": {"text": row["text"]}})
    return back(deal_id, "outputs")


@bp.post("/<int:deal_id>/memo")
def make_memo(deal_id):
    get_deal(deal_id)
    generate_memo(db(), deal_id)
    return back(deal_id, "outputs", "Memo is ready. Download it as PDF or Markdown.")


def saved_memo(deal_id):
    connection = db()
    deal = get_deal(deal_id)
    row = connection.execute("SELECT * FROM memos WHERE deal_id = ?", (deal_id,)).fetchone()
    if not row:
        abort(404)
    titles = {f["id"]: f["title"] for f in connection.execute("SELECT id, title FROM flags WHERE deal_id = ?", (deal_id,))}
    return deal, json.loads(row["content_json"]), titles


def slug(name):
    return "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")[:40] or "deal"


@bp.get("/<int:deal_id>/memo.md")
def memo_md(deal_id):
    deal, memo, titles = saved_memo(deal_id)
    log(db(), deal_id, "user", "memo downloaded", {"format": "markdown"})
    return Response(memo_markdown(deal["company_name"], memo, titles), mimetype="text/markdown",
                    headers={"Content-Disposition": f'attachment; filename="{slug(deal["company_name"])}-memo.md"'})


@bp.get("/<int:deal_id>/memo.pdf")
def memo_pdf_download(deal_id):
    deal, memo, titles = saved_memo(deal_id)
    log(db(), deal_id, "user", "memo downloaded", {"format": "pdf"})
    return Response(memo_pdf(deal["company_name"], memo, titles), mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{slug(deal["company_name"])}-memo.pdf"'})


# ---- source viewers for the side panel ----

@bp.get("/<int:deal_id>/sheet")
def sheet_view(deal_id):
    connection = db()
    get_deal(deal_id)
    file_id = request.args.get("file_id", type=int)
    sheet = request.args.get("sheet", "")
    owner = connection.execute("SELECT id FROM files WHERE id = ? AND deal_id = ?", (file_id, deal_id)).fetchone()
    if not owner:
        abort(404)
    rows = connection.execute(
        "SELECT cell_ref, row_num, col_num, raw_value FROM cells WHERE file_id = ? AND sheet_name = ? AND row_num <= 200 AND col_num <= 30",
        (file_id, sheet),
    ).fetchall()
    return jsonify({
        "sheet": sheet,
        "cells": [{"ref": r["cell_ref"], "row": r["row_num"], "col": r["col_num"], "value": r["raw_value"]} for r in rows],
    })


@bp.get("/<int:deal_id>/page")
def page_view(deal_id):
    connection = db()
    get_deal(deal_id)
    row = connection.execute(
        "SELECT p.text, f.filename FROM pdf_pages p JOIN files f ON f.id = p.file_id WHERE f.deal_id = ? AND p.file_id = ? AND p.page_number = ?",
        (deal_id, request.args.get("file_id", type=int), request.args.get("page", type=int)),
    ).fetchone()
    if not row:
        abort(404)
    return jsonify({"file": row["filename"], "text": row["text"]})
